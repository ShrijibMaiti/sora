"""Recent network bias (spec §12, a light first step of assimilation): the forecast's city-wide error at the stations
over the last hours, carried into the next hours.

Every hour the latest station readings (OpenAQ) are compared with what the served base (corrected model, or raw
CAMS when the model is off) said at those stations; an exponentially weighted mean of the city-wide log error is
kept per pollutant and base. The forecast is scaled by exp(b · ρ^lead), fading with lead time. The memory (half-life)
and fade (ρ) were tuned in the backtest (train_correction.bias_backtest) and stored in each model's meta, which also
says whether it helped: on Aug–Nov 2026 it cut Delhi PM2.5 error 5–11% on top of the model and 13–20% on raw CAMS,
and did nothing for NO₂ / O₃ (their errors are local, not city-wide), so it is used only where it passed.
shortcut: one city-wide number; a spatial (station-by-station) analysis is the next step.
"""
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from .. import config
from ..data import openaq, training
from ..fusion import errors, lowcost_calibration
from . import correction

log = logging.getLogger("sora.recent_bias")
FRESH_H = 6           # an estimate older than this is dropped (no adjustment)
CAP = math.log(3)     # never scale by more than 3× either way
MIN_STATIONS = 5      # an hour needs this many stations to count
BASES = ("model", "cams")
SENSOR = "sensor:"    # station ids of screened low-cost / unverified sensors: station layer only, never the network mean


def _path(city):
    return config.CACHE / f"recent_bias_{city}.json"


def state(city: str) -> dict:
    try:
        return json.loads(_path(city).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def params(meta: dict, base: str) -> dict | None:
    """The backtested settings for adjusting `base` ("model" or "cams"), or None if it didn't help."""
    r = (meta.get("recent_bias") or {}).get(base) or {}
    return r if r.get("use") else None


def step(b: float | None, r: float, half_life_h: float, hours: float = 1.0) -> float:
    """One EWMA update with city-wide log error r, `hours` after the previous one."""
    if b is None:
        return r
    a = 1 - 0.5 ** (hours / half_life_h)
    return (1 - a) * b + a * r


def update_from(table: pd.DataFrame, models: dict, old: dict, learned: dict | None = None) -> dict:
    """New state from station × hour rows (obs_*, cams_*, weather, lat, lon, time) and the trained models;
    `learned`: {pollutant: {base: ...}} station error models (fusion/errors.py) whose inputs are kept too."""
    X = correction.features(table) if len(table) else None
    out = {}
    for p, (booster, meta) in models.items():
        if f"obs_{p}" not in table:
            continue
        cams = table[f"cams_{p}"].to_numpy(float)
        base_vals = {"cams": cams, "model": np.expm1(np.log1p(np.clip(cams, 0, None)) + correction.predict(booster, meta, X))}
        out[p] = {}
        for base in BASES:
            prm, prev = params(meta, base), (old.get(p) or {}).get(base) or {}
            if not prm:
                continue
            ref = ~table.station_id.astype(str).str.startswith(SENSOR).to_numpy() if "station_id" in table else np.ones(len(table), bool)
            r = pd.DataFrame({"time": table.time, "r": np.log1p(table[f"obs_{p}"]) - np.log1p(base_vals[base])})[ref].dropna()
            hourly = r.groupby("time").r.agg(["mean", "size"])
            hourly = hourly[hourly["size"] >= MIN_STATIONS]
            last = pd.Timestamp(prev["hour"]) if prev.get("hour") else None
            b = prev.get("b")
            for t, row in hourly.iterrows():
                if last is not None and t <= last:
                    continue
                b = step(b, float(row["mean"]), prm["half_life_h"], 1 if last is None else (t - last) / pd.Timedelta(hours=1))
                last = t
            if b is not None:
                out[p][base] = {"b": round(float(b), 4), "hour": last.isoformat(), "n_stations": int(hourly["size"].iloc[-1]) if len(hourly) else 0}
        for base in BASES:  # each station's own error (the station layer, field/point_layers.py)
            lp = local_params(meta, base)
            if not lp:
                continue
            prev = ((old.get(p) or {}).get(base) or {}).get("stations")
            prev = prev if isinstance(prev, dict) else {}  # older state files kept a count here
            r = pd.DataFrame({"station": table.station_id, "time": table.time, "lat": table.lat, "lon": table.lon,
                              "r": np.log1p(table[f"obs_{p}"]) - np.log1p(base_vals[base])}).dropna().sort_values("time")
            stations = dict(prev)
            for sid, g in r.groupby("station"):
                e, last = (stations.get(sid) or {}).get("e"), (stations.get(sid) or {}).get("hour")
                last = pd.Timestamp(last) if last else None
                for t, v in zip(g.time, g.r):
                    if last is not None and t <= last:
                        continue
                    e = step(e, float(v), lp["half_life_h"], 1 if last is None else (t - last) / pd.Timedelta(hours=1))
                    last = t
                if e is not None:
                    stations[sid] = {"lat": float(g.lat.iloc[0]), "lon": float(g.lon.iloc[0]), "e": round(float(e), 4),
                                     "hour": last.isoformat()}
            out[p].setdefault(base, {})["stations"] = stations
        for base in (learned or {}).get(p, {}):  # the learned station error model's inputs (fusion/errors.py)
            prev = ((old.get(p) or {}).get(base) or {}).get("learned") or {}
            r = pd.DataFrame({"station": table.station_id, "time": table.time, "lat": table.lat, "lon": table.lon,
                              "r": np.log1p(table[f"obs_{p}"]) - np.log1p(base_vals[base])}).dropna()
            r = r[~r.station.astype(str).str.startswith(SENSOR)]  # trained on reference stations only
            hourly = r.groupby("time").r.agg(["mean", "size"])
            net = hourly["mean"][hourly["size"] >= MIN_STATIONS]
            r = r[r.time.isin(net.index)].assign(a=lambda d: d.r - d.time.map(net))
            stations = dict(prev.get("stations") or {})
            for sid, g in r.groupby("station"):
                stations[sid] = {**errors.update_state(stations.get(sid), {t.isoformat(): float(a) for t, a in zip(g.time, g.a)}),
                                 "lat": float(g.lat.iloc[0]), "lon": float(g.lon.iloc[0])}
            out[p].setdefault(base, {})["learned"] = {
                "stations": stations, "net": errors.update_net(prev.get("net"), {t.isoformat(): float(v) for t, v in net.items()})}
    return out


def local_params(meta: dict | None, base: str) -> dict | None:
    """Backtested station-layer settings for `base`, or None if it didn't help."""
    r = ((meta or {}).get("local_bias") or {}).get(base) or {}
    return r if r.get("use") else None


def learned_state(city: str, p: str, base: str, now: float, served_at, met_at) -> dict | None:
    """The learned station error model's forecast table (fusion/errors.py), or None."""
    s = ((state(city).get("pollutants") or {}).get(p) or {}).get(base) or {}
    bad = faulty(city, p)
    if bad and s.get("learned"):
        s = {**s, "learned": {**s["learned"], "stations": {k: v for k, v in s["learned"]["stations"].items() if k not in bad}}}
    return errors.live_table(city, p, base, s, now, FRESH_H, served_at, met_at)


def local_state(city: str, p: str, base: str, meta: dict | None, now: float) -> dict | None:
    """Fresh stations' anomalies (own error minus the network mean) with the kernel settings, for point_layers."""
    lp = local_params(meta, base)
    st = ((((state(city).get("pollutants") or {}).get(p) or {}).get(base) or {}).get("stations")) or {}
    st = st if isinstance(st, dict) else {}
    bad = faulty(city, p)
    st = {k: v for k, v in st.items() if k not in bad}
    rows = [(v["lat"], v["lon"], v["e"], pd.Timestamp(v["hour"]).timestamp(), not str(k).startswith(SENSOR)) for k, v in st.items()
            if now - pd.Timestamp(v["hour"]).timestamp() <= FRESH_H * 3600]
    if not lp or sum(r[4] for r in rows) < MIN_STATIONS:
        return None
    a = np.array(rows, float)
    ref = a[:, 4] > 0
    return {"lat": a[:, 0], "lon": a[:, 1], "anomaly": a[:, 2] - a[ref, 2].mean(), "hour": float(a[ref, 3].max()),
            "length_km": lp["length_km"], "shrink": lp["shrink"], "rho": lp["rho"]}


def update(city: str, now: datetime | None = None) -> dict | None:
    """Fetch the latest readings and advance the estimate (hourly, from the live-check thread)."""
    now = now or datetime.now(timezone.utc)
    learned = errors.load(city)
    models = {p: m for p, m in correction.trained(city).items()
              if any(params(m[1], b) or local_params(m[1], b) for b in BASES) or p in learned}
    if not models or not os.environ.get("OPENAQ_API_KEY"):
        return None
    from .live_check import station_forecasts
    st = training.stations(city)
    obs = openaq.latest(st.openaq_id.tolist(), pd.Timestamp(now) - timedelta(hours=FRESH_H), list(models))
    if obs is None:
        return None
    sensors = lowcost_calibration.live_sensors(city) if "pm25" in models else []
    if sensors:  # screened sensors join the station layer for PM2.5 (fusion/lowcost_calibration.py)
        lc = openaq.latest([x["id"] for x in sensors], pd.Timestamp(now) - timedelta(hours=FRESH_H), ["pm25"])
        extra = pd.DataFrame({"station_id": [SENSOR + str(x["id"]) for x in sensors], "openaq_id": [x["id"] for x in sensors],
                              "lat": [x["lat"] for x in sensors], "lon": [x["lon"] for x in sensors]})
        st = pd.concat([st, extra], ignore_index=True)
        obs = obs if lc is None else pd.concat([obs, lc], ignore_index=True)
    obs = obs.join(st.set_index("openaq_id")[["station_id"]], on="openaq_id")
    wide = obs.pivot_table(index=["station_id", "time"], columns="pollutant", values="value").add_prefix("obs_").reset_index()
    table = wide.merge(station_forecasts(st, 1), on=["station_id", "time"])
    old = state(city).get("pollutants", {})
    new = {**old, **update_from(table, models, old, learned)}
    inn = innovations(table, models, correction.load(city), old)
    _path(city).parent.mkdir(parents=True, exist_ok=True)
    _path(city).write_text(json.dumps({"updated_at": now.isoformat(), "pollutants": new, "innovations": inn}, indent=1),
                           encoding="utf-8")
    return new


def innovations(table: pd.DataFrame, models: dict, served: dict, old: dict | None = None) -> dict:
    """{pollutant: {"times", "episodes", "faults"}}: the reference stations' errors against the forecast as served
    (base × the network bias known before these readings) in units of its spread, the episodes in them and the
    stations in a fault run at the newest hour (events/episodes.py)."""
    from ..events import episodes
    from ..field.train_correction import km_matrix
    ref = table[~table.station_id.astype(str).str.startswith(SENSOR)]
    X = correction.features(ref) if len(ref) else None
    out = {}
    for p, (booster, meta) in models.items():
        if f"obs_{p}" not in ref or X is None:
            continue
        cams = ref[f"cams_{p}"].to_numpy(float)
        base = np.expm1(np.log1p(np.clip(cams, 0, None)) + correction.predict(booster, meta, X)) if p in served else cams
        b = (((old or {}).get(p) or {}).get("model" if p in served else "cams") or {}).get("b") if params(meta, "model" if p in served else "cams") else None
        r = pd.DataFrame({"time": ref.time, "station": ref.station_id, "lat": ref.lat, "lon": ref.lon,
                          "r": np.log1p(ref[f"obs_{p}"]) - np.log1p(base) - (b or 0.0)}).dropna()
        if r.station.nunique() < episodes.MIN_STATIONS:
            continue
        piv = r.pivot_table(index="time", columns="station", values="r").sort_index()
        coords = r.groupby("station")[["lat", "lon"]].first().loc[piv.columns]
        Z = episodes.zscores(piv.to_numpy(), episodes.sigma(meta, pollutant=p, base="model" if p in served else "cams"))
        F = episodes.faults(Z, km_matrix(coords.lat, coords.lon))
        times = [t.isoformat() for t in piv.index]
        eps = [{**e, "start": times[e["start"]], "end": times[e["end"] - 1]} for e in episodes.episodes(Z)]
        out[p] = {"times": times, "episodes": eps, "faults": [str(s) for s in piv.columns[F[-1]]]}
    return out


def faulty(city: str, p: str) -> set:
    """Stations in a fault run at the newest update (kept out of the station layer)."""
    return set(((state(city).get("innovations") or {}).get(p) or {}).get("faults") or [])


def factors(city: str, p: str, base: str, meta: dict, times, now: datetime) -> np.ndarray | None:
    """(T,) multipliers for forecast hours `times`, or None (no fresh estimate, or the adjustment didn't help)."""
    prm = params(meta, base)
    s = ((state(city).get("pollutants") or {}).get(p) or {}).get(base)
    if not prm or not s:
        return None
    last = pd.Timestamp(s["hour"])
    if pd.Timestamp(now) - last > pd.Timedelta(hours=FRESH_H):
        return None
    lead = (pd.DatetimeIndex(times) - last) / pd.Timedelta(hours=1)
    b = float(np.clip(s["b"], -CAP, CAP))
    return np.exp(b * prm["rho"] ** np.clip(lead.to_numpy(float), 0, None))
