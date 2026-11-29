"""Daily live check of the CAMS correction (spec §19.6: calibration checked at every level, in operation too).

Over the last WINDOW_H hours, does the corrected forecast beat raw CAMS at the city's stations? A pollutant whose
correction is losing goes back to raw CAMS until a later check finds it winning again, so a stale model (CAMS's
own accuracy drifts week to week) can't make the map worse than CAMS. Needs OPENAQ_API_KEY; without it no
correction is applied at all (correction.load requires a passing verdict).
"""
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from .. import config
from ..data import openaq, openmeteo, training
from . import correction

log = logging.getLogger("sora.live_check")
WINDOW_H = 72      # three days of station-hours (~40 stations × 72 h per pollutant in Delhi)
MIN_HOURS = 200    # fewer matched station-hours than this: no verdict, keep the previous one
EVERY = timedelta(hours=24)
AQ = {"pm25": "pm2_5", "pm10": "pm10", "no2": "nitrogen_dioxide", "o3": "ozone", "so2": "sulphur_dioxide",
      "co": "carbon_monoxide"}


def _path(city):
    return config.CACHE / f"live_check_{city}.json"


def due(city: str, now: datetime) -> bool:
    try:
        last = json.loads(_path(city).read_text(encoding="utf-8"))["checked_at"]
        return now - datetime.fromisoformat(last) >= EVERY
    except (OSError, ValueError, KeyError):
        return True


def score(table: pd.DataFrame, models: dict) -> dict:
    """{pollutant: {n, model_mae, cams_mae, ok}} on station × hour rows with obs_*, cams_*, MET, lat, lon, time."""
    X = correction.features(table)
    out = {}
    for p, (booster, meta) in models.items():
        rows = table[f"obs_{p}"].notna() & table[f"cams_{p}"].notna() & (table[f"cams_{p}"] >= 0)
        if rows.sum() < MIN_HOURS:
            out[p] = {"n": int(rows.sum())}
            continue
        cams, obs = table.loc[rows, f"cams_{p}"].to_numpy(), table.loc[rows, f"obs_{p}"].to_numpy()
        fixed = np.expm1(np.log1p(cams) + correction.predict(booster, meta, X[rows]))
        m, c = float(np.abs(fixed - obs).mean()), float(np.abs(cams - obs).mean())
        out[p] = {"n": int(rows.sum()), "model_mae": round(m, 3), "cams_mae": round(c, 3), "ok": m <= c,
                  "means": {"measured": round(float(obs.mean()), 3), "cams": round(float(cams.mean()), 3),
                            "corrected": round(float(fixed.mean()), 3)}}
    return out


def recent_table(city: str, now: datetime, pollutants) -> pd.DataFrame | None:
    """Last WINDOW_H hours at the city's stations: OpenAQ readings + the CAMS forecast and weather that were issued."""
    st = training.stations(city)
    obs = openaq.fetch_hours(st.openaq_id.tolist(), now - timedelta(hours=WINDOW_H), now, pollutants)
    if obs is None:
        return None
    obs = obs[obs.value > 0].join(st.set_index("openaq_id")[["station_id"]], on="openaq_id")
    wide = obs.pivot_table(index=["station_id", "time"], columns="pollutant", values="value").add_prefix("obs_").reset_index()
    return wide.merge(station_forecasts(st, WINDOW_H // 24 + 1), on=["station_id", "time"])


def station_forecasts(st: pd.DataFrame, past_days: int) -> pd.DataFrame:
    """CAMS and weather as issued, at each station, hourly from `past_days` ago to tomorrow (one Open-Meteo call)."""
    times, data = openmeteo.fetch_points(st.lat.to_numpy(), st.lon.to_numpy(), past_days=past_days, forecast_days=1)
    n, T = len(st), len(times)
    return pd.DataFrame({"station_id": np.tile(st.station_id.to_numpy(), T), "time": np.repeat(times, n),
                         "lat": np.tile(st.lat.to_numpy(), T), "lon": np.tile(st.lon.to_numpy(), T),
                         **{f"cams_{p}": data[v].reshape(-1) * (1e-3 if p == "co" else 1) for p, v in AQ.items() if v in data},
                         **{k: data[k].reshape(-1) for k in correction.MET if k in data}})


def run(city: str, now: datetime | None = None) -> dict | None:
    """Check every trained model for `city`; write the verdict the forecast reads (correction.load)."""
    now = (now or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)
    models = correction.trained(city)
    if not models or not os.environ.get("OPENAQ_API_KEY"):
        return None
    table = recent_table(city, now, list(models))
    if table is None:
        return None
    result = score(table, models)
    old = correction.verdict(city)
    for p, r in result.items():  # too little data: keep the last verdict
        if "ok" not in r and "ok" in old.get(p, {}):
            r["ok"] = old[p]["ok"]
    _path(city).parent.mkdir(parents=True, exist_ok=True)
    _path(city).write_text(json.dumps({"checked_at": now.isoformat(), "window_h": WINDOW_H, "pollutants": result},
                                      indent=1), encoding="utf-8")
    correction.reload()
    off = [p for p, r in result.items() if r.get("ok") is False]
    log.info("live check %s: %s", city, f"raw CAMS for {', '.join(off)}" if off else "corrections beat CAMS")
    return result


def loop(stop: threading.Event):
    """Hourly: advance the recent-bias estimate (field/recent_bias.py); daily: the live check. First run a minute
    after start."""
    from . import recent_bias
    while not stop.wait(60):
        now = datetime.now(timezone.utc)
        for key, city in config.CITIES.items():
            if not (city.built and correction.trained(key)):
                continue
            for name, job, when in (("recent bias", recent_bias.update, True), ("live check", run, due(key, now))):
                if when:
                    try:
                        job(key, now)
                    except Exception:  # never takes anything down; the forecast simply doesn't adjust
                        log.exception("%s failed for %s", name, key)
        if stop.wait(3600 - 60):
            return
