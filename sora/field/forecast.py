"""Hourly 0–72 h fields for six pollutants served by /api/field (spec §18, docs/api_contract.md).

CAMS background, corrected where a station-trained model passed its quality gate (field/correction.py: ranges
calibrated on held-out station-hours); otherwise raw CAMS with a fixed log-normal error prior.
shortcut: no live assimilation and no LUR street layer yet (spec §43), so the field is labelled L3 (§39 fallback).
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np

from .. import config
from ..data import fires, openaq, openmeteo
from ..physics import constraints
from . import correction, recent_bias

HORIZON_H = config.FORECAST_DAYS * 24
STALE_OK = timedelta(hours=3)  # an older field still beats no field (spec §39)
RETRY = timedelta(minutes=5)   # after a failed build, serve the old field instead of retrying on every request
SIGMA_PER_H = 0.003  # log-space spread of CAMS error widens with lead time
# contract key: (Open-Meteo CAMS variable, unit, scale from µg/m³, log-sd of CAMS error at lead 0).
# shortcut: fixed priors, wider for gases CAMS resolves poorly at city scale (NO₂, SO₂ are near-source); a model
# ensemble or station-based calibration replaces them (spec §19).
POLLUTANTS = {
    "pm25": ("pm2_5", "µg/m³", 1, 0.35), "pm10": ("pm10", "µg/m³", 1, 0.40),
    "no2": ("nitrogen_dioxide", "µg/m³", 1, 0.50), "o3": ("ozone", "µg/m³", 1, 0.35),
    "so2": ("sulphur_dioxide", "µg/m³", 1, 0.60), "co": ("carbon_monoxide", "mg/m³", 1e-3, 0.45),
}
UPSTREAM_ERRORS = (httpx.HTTPError, ValueError, KeyError)

log = logging.getLogger("sora.field")
asked: dict[str, datetime] = {}  # when each city's forecast was last requested (pipeline.py)
_cache: dict[str, tuple[datetime, dict]] = {}
_failed: dict[str, datetime] = {}
_lock = threading.Lock()


def _optional(what, fn, *args):
    """Stations and fires add context but never block the field."""
    try:
        return fn(*args)
    except UPSTREAM_ERRORS as e:
        log.warning("%s unavailable: %s", what, e)
        return None


def iso(t) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ffill(a):
    """Fill gaps along time (axis 0) from the previous hour, then the next; CAMS ends sometimes have nulls."""
    for _ in range(2):
        for i in range(1, len(a)):
            gap = np.isnan(a[i])
            a[i, gap] = a[i - 1, gap]
        a = a[::-1]
    return a


def fetch_grid(lats, lons, past_days, forecast_days, n=None):
    """Open-Meteo on a coarse n × n grid over the same box, bilinearly interpolated to lats × lons: (times,
    {variable: (T, len(lats) · len(lons))}) in the same layout as fetching every point."""
    n = n or config.FETCH_N
    if n >= len(lats):
        LA, LO = np.meshgrid(lats, lons, indexing="ij")
        return openmeteo.fetch_points(LA.ravel(), LO.ravel(), past_days=past_days, forecast_days=forecast_days)
    cl, co = np.linspace(lats[0], lats[-1], n), np.linspace(lons[0], lons[-1], n)
    CA, CO = np.meshgrid(cl, co, indexing="ij")
    times, coarse = openmeteo.fetch_points(CA.ravel(), CO.ravel(), past_days=past_days, forecast_days=forecast_days)
    fy, fx = np.interp(lats, cl, np.arange(n)), np.interp(lons, co, np.arange(n))
    iy, ix = np.minimum(fy.astype(int), n - 2), np.minimum(fx.astype(int), n - 2)
    wy, wx = (fy - iy)[:, None], (fx - ix)[None, :]
    out = {}
    for k, a in coarse.items():
        g = np.asarray(a, float).reshape(len(a), n, n)
        if k == "wind_direction_10m":  # interpolate the wind as a vector, not the angle
            th = np.radians(g)
            parts = [np.sin(th), np.cos(th)]
            sm = [(p[:, iy][:, :, ix] * (1 - wy) * (1 - wx) + p[:, iy + 1][:, :, ix] * wy * (1 - wx)
                   + p[:, iy][:, :, ix + 1] * (1 - wy) * wx + p[:, iy + 1][:, :, ix + 1] * wy * wx) for p in parts]
            out[k] = ((np.degrees(np.arctan2(sm[0], sm[1])) + 360) % 360).reshape(len(a), -1)
            continue
        v = (g[:, iy][:, :, ix] * (1 - wy) * (1 - wx) + g[:, iy + 1][:, :, ix] * wy * (1 - wx)
             + g[:, iy][:, :, ix + 1] * (1 - wy) * wx + g[:, iy + 1][:, :, ix + 1] * wy * wx)
        out[k] = v.reshape(len(a), -1)
    return times, out


def build(key: str, now: datetime) -> dict:
    """{"field": contract Field, "met": city-mean hourly met for event detection}."""
    city = config.CITIES[key]
    t0 = now.replace(minute=0, second=0, microsecond=0)
    s, w, n, e = city.bbox
    lats, lons = np.linspace(s, n, config.GRID_N), np.linspace(w, e, config.GRID_N)
    # past_days=0 starts at 00 UTC today, so one extra day keeps t0 + 72 h inside the window at any hour
    times, data = fetch_grid(lats, lons, past_days=0, forecast_days=config.FORECAST_DAYS + 1)
    i0 = int(times.searchsorted(t0))
    T = HORIZON_H + 1
    if i0 >= len(times) or times[i0] != t0 or i0 + T > len(times):
        raise ValueError(f"forecast does not cover {iso(t0)} + {HORIZON_H} h")
    sl = slice(i0, i0 + T)

    grids = {}
    for key_p, (var, unit, scale, s0) in POLLUTANTS.items():
        a = _ffill(data[var][sl].copy()) if var in data else None
        if a is None or np.isnan(a).any():
            if key_p == "pm25":
                raise ValueError("CAMS PM2.5 has missing values")
            log.warning("%s: no usable CAMS %s; served as unavailable", key, var)
            continue
        if (a < 0).any():  # CAMS chemistry dips below zero now and then (O₃ ~0.07% of hours): that's zero, not no data
            log.info("%s: %d negative CAMS %s values set to 0", key, int((a < 0).sum()), var)
            a = np.clip(a, 0, None)
        grids[key_p] = (a.reshape(T, config.GRID_N, config.GRID_N) * scale, unit, (s0 + SIGMA_PER_H * np.arange(T))[:, None, None])

    # Open-Meteo gives the direction wind blows FROM; the contract wants where it blows TO
    spd, frm = data["wind_speed_10m"][sl], np.radians(data["wind_direction_10m"][sl])
    u, v = np.nanmean(-spd * np.sin(frm), 1), np.nanmean(-spd * np.cos(frm), 1)
    to_deg = np.degrees(np.arctan2(u, v)) % 360

    r = lambda a, d=1: np.round(a, d).tolist()
    tt = [iso(t) for t in times[sl]]
    # shown on the map, not assimilated: the field stays CAMS-only (coverage 0, degradation L3) until the T0 model
    stations = _optional("OpenAQ stations", openaq.stations, city.bbox, now) or []
    fire_pts = _optional("FIRMS fires", fires.fetch, fires.region(city.bbox)) or []
    shared = {
        "city": key, "times": tt, "lats": np.round(lats, 4).tolist(), "lons": np.round(lons, 4).tolist(),
        "coverage": np.zeros((config.GRID_N, config.GRID_N)).tolist(),
        "stations": stations, "fires": fire_pts,
        "wind": {"dir_deg": r(to_deg), "speed_ms": np.round(np.nanmean(spd, 1), 2).tolist()},
        "meta": {
            "analysis_time": tt[0], "next_update": iso(t0 + timedelta(hours=1)), "built_at": iso(now),
            "degradation": "L3", "n_stations": len(stations), "n_reporting": sum(s["reporting"] for s in stations),
            "background": "CAMS global forecast",
        },
    }
    fixed = _corrected(key, times[sl], lats, lons, grids, data, sl)
    fields = {}
    for p, (median, unit, sigma) in grids.items():
        d = 3 if unit == "mg/m³" else 1  # CO is ~0.5–3 mg/m³
        meta = shared["meta"]
        if p in fixed:  # station-trained correction: calibrated log-range, widening past the 24 h it was checked on
            median, q05, q95, m = fixed[p]
            grow = (1.645 * SIGMA_PER_H * np.maximum(0, np.arange(T) - 24))[:, None, None]
            lo = np.expm1(np.log1p(median) + q05 - grow).clip(0, None)  # residuals were measured on log1p
            hi = np.expm1(np.log1p(median) + q95 + grow)
            meta = {**meta, "background": f"CAMS global forecast, corrected with {m['trained_on']['stations']} "
                                          f"CPCB stations (model {m['version']})", "error": m["error_structure"]}
        else:
            lo, hi = median * np.exp(-1.645 * sigma), median * np.exp(1.645 * sigma)
        trained = fixed[p][3] if p in fixed else (correction.trained(key).get(p) or (None, None))[1]
        f = recent_bias.factors(key, p, "model" if p in fixed else "cams", trained, times[sl], now) if trained else None
        if f is not None:  # the network's error over the last hours, fading with lead (field/recent_bias.py)
            median, lo, hi = (a * f[:, None, None] for a in (median, lo, hi))
            meta = {**meta, "background": meta["background"] + "; adjusted to the last hours' station readings"}
        fields[p] = {**shared, "meta": meta, "pollutant": p, "unit": unit, "median": median, "p05": lo, "p95": hi, "_d": d}
    if "pm25" in fields and "pm10" in fields:  # PM2.5 is part of PM10 (physics/constraints.py)
        fixed25, share = constraints.consistent_pm(fields["pm25"], fields["pm10"])
        if share > 0:
            fixed25["meta"] = {**fixed25["meta"], "capped_at_pm10_pct": round(100 * share, 2)}
        fields["pm25"] = fixed25
    for p, f in fields.items():
        d = f.pop("_d")
        fields[p] = {**f, "median": r(f["median"], d), "p05": r(f["p05"], d), "p95": r(f["p95"], d)}
    met = {k: np.nanmean(data[k][sl], 1) for k in ("boundary_layer_height", "wind_speed_10m", "precipitation")}
    met["wind_from_deg"] = (to_deg + 180) % 360
    met["times"] = tt
    return {"field": fields["pm25"], "fields": fields, "met": met}


def _corrected(key, times, lats, lons, grids, data, sl) -> dict:
    """Station-trained correction for the pollutants that have a usable model; never blocks the field."""
    try:
        cams = {p: g[0] for p, g in grids.items()}
        met = {k: data[k][sl] for k in correction.MET if k in data}
        return correction.apply(key, times, lats, lons, cams, met)
    except Exception:  # a bad model file must not take the forecast down: serve raw CAMS
        log.exception("CAMS correction failed for %s; serving raw CAMS", key)
        return {}


def get(key: str, now: datetime | None = None) -> dict:
    """Cached build for the current UTC hour. If the upstream fails, serve the last good build for up to STALE_OK,
    and don't try again for RETRY, so requests don't each wait out the upstream's timeouts."""
    now = now or datetime.now(timezone.utc)
    hour = now.replace(minute=0, second=0, microsecond=0)
    asked[key] = now
    with _lock:  # one upstream fetch per city-hour even when the app fires several requests at once
        hit = _cache.get(key)
        if hit and hit[0] == hour:
            return hit[1]
        usable = hit is not None and now - hit[0] <= STALE_OK
        if key in _failed and now - _failed[key] < RETRY:
            if usable:
                return hit[1]
            raise ValueError(f"{key}: forecast upstream failed at {iso(_failed[key])}; retrying after {RETRY}")
        t = time.monotonic()
        try:
            out = build(key, now)
        except UPSTREAM_ERRORS:
            _failed[key] = now
            log.exception("field build failed for %s; %s", key, "serving the last build" if usable else "no fallback")
            if usable:
                return hit[1]
            raise
        _failed.pop(key, None)
        m = out["field"]["meta"]
        log.info("field %s built in %.1fs: %d/%d stations reporting, %d fires",
                 key, time.monotonic() - t, m["n_reporting"], m["n_stations"], len(out["field"]["fires"]))
        _cache[key] = (hour, out)
        return out


def is_fresh(key: str, now: datetime | None = None) -> bool:
    """Whether the cached field is for the current UTC hour."""
    now = now or datetime.now(timezone.utc)
    hit = _cache.get(key)
    return bool(hit) and hit[0] == now.replace(minute=0, second=0, microsecond=0)
