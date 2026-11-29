"""Station-trained correction of the CAMS forecast (spec §43, the T0 field model's "station ML" step).

XGBoost learns how far CPCB stations are from CAMS given all six CAMS pollutants, the weather, the time and the place
(notebooks/02_field_correction, sora/field/train_correction.py). The target is log1p(station) − log1p(CAMS), so the
model scales CAMS up or down. The live forecast applies it to every grid cell and hour, with error ranges calibrated
on held-out stations-hours (split conformal) and the error correlations measured there.

shortcut: no live station assimilation and no LUR street layer yet (§43), so the field is still labelled L3.
"""
import json
import logging
import os
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from .. import config

log = logging.getLogger("sora.correction")
MODELS = Path(os.environ.get("SORA_MODELS", config.ROOT / "models"))
POLLUTANTS = ("pm25", "pm10", "no2", "o3", "so2", "co")
MET = ("wind_speed_10m", "wind_direction_10m", "boundary_layer_height", "temperature_2m", "relative_humidity_2m",
       "precipitation")
# fireworks smoke: 18:00 IST on Diwali night for 18 h (the festival calendar in events/calendar.py lists coming ones)
DIWALI = ("2022-10-24", "2023-11-12", "2024-10-31", "2025-10-20", "2026-11-08", "2027-10-29", "2028-10-17")
_DIWALI = pd.to_datetime([f"{d} 18:00" for d in DIWALI]).tz_localize("Asia/Kolkata").tz_convert("UTC")


def features(df: pd.DataFrame) -> pd.DataFrame:
    """Model inputs from columns time (UTC), lat, lon, cams_<pollutant> (contract units: CO in mg/m³) and MET.
    The one definition used by both training and the live forecast. No day-of-year input: with three or four years
    it memorises each past season (and CAMS's behaviour in it) instead of learning from the weather; dropping it
    cut the Aug–Nov 2026 PM2.5 error from 39 to 36 µg/m³."""
    t = pd.DatetimeIndex(pd.to_datetime(df["time"], utc=True))
    ist = t.tz_convert("Asia/Kolkata")
    col = lambda c: (pd.to_numeric(df[c], errors="coerce") if c in df else pd.Series(np.nan, index=df.index)).to_numpy(float)
    X = {f"cams_{p}": np.log1p(np.clip(col(f"cams_{p}"), 0, None)) for p in POLLUTANTS}
    spd, frm = col("wind_speed_10m"), np.radians(col("wind_direction_10m"))
    hour = ist.hour + ist.minute / 60
    since = (t.as_unit("ns").asi8[:, None] - _DIWALI.as_unit("ns").asi8[None, :]) / 3.6e12  # hours since each Diwali evening
    X |= {
        "wind_u": -spd * np.sin(frm), "wind_v": -spd * np.cos(frm), "wind_speed": spd,
        "log_blh": np.log(np.clip(col("boundary_layer_height"), 10, None)),
        "temperature": col("temperature_2m"), "humidity": col("relative_humidity_2m"), "rain": col("precipitation"),
        "hour_sin": np.sin(2 * np.pi * hour / 24), "hour_cos": np.cos(2 * np.pi * hour / 24),
        "weekday": ist.weekday.to_numpy(float),
        "diwali": ((since >= 0) & (since < 18)).any(1).astype(float),
        "lat": col("lat"), "lon": col("lon"),
    }
    return pd.DataFrame(X, index=df.index)


def verdict(city: str) -> dict:
    """The latest live check (field/live_check.py): {pollutant: {"ok": bool, ...}}; {} when none has run."""
    path = config.CACHE / f"live_check_{city}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("pollutants", {})
    except (OSError, ValueError):
        return {}


@lru_cache(maxsize=8)
def load(city: str) -> dict:
    """{pollutant: (Booster, meta)} the forecast should apply: passed the offline gate AND beat raw CAMS at the
    stations in the latest live check (field/live_check.py). Both are required: in Nov 2026 the PM2.5 model passed
    the Aug–Nov test yet lost to CAMS live for days. No live check (no OPENAQ_API_KEY) → raw CAMS."""
    live = verdict(city)
    return {p: m for p, m in trained(city).items() if live.get(p, {}).get("ok") is True}


@lru_cache(maxsize=8)
def trained(city: str) -> dict:
    """{pollutant: (Booster, meta)} for the models in models/<city>/ that passed their offline quality gate."""
    folder = MODELS / city
    if not folder.is_dir():
        return {}
    try:
        import xgboost as xgb
    except ImportError:
        log.warning("xgboost not installed: serving raw CAMS for %s", city)
        return {}
    out = {}
    for p in POLLUTANTS:
        meta_path, model_path = folder / f"{p}_correction.meta.json", folder / f"{p}_correction.ubj"
        if not (meta_path.exists() and model_path.exists()):
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not meta.get("use"):
            continue
        booster = xgb.Booster()
        try:
            booster.load_model(str(model_path))
        except xgb.core.XGBoostError as e:  # a broken file must not take the forecast down
            log.error("model %s unreadable, serving raw CAMS for %s: %s", model_path.name, p, e)
            continue
        out[p] = (booster, meta)
    if out:
        log.info("CAMS correction for %s: %s", city, ", ".join(out))
    return out


def reload():
    """Forget loaded models and verdicts (after new model files or a live check)."""
    trained.cache_clear()
    load.cache_clear()
    from ..fusion import errors
    errors._loaded.clear()


def predict(booster, meta: dict, X: pd.DataFrame) -> np.ndarray:
    """Log correction log1p(station) − log1p(CAMS) for each row of features(...)."""
    import xgboost as xgb
    return booster.predict(xgb.DMatrix(X[meta["features"]], feature_names=meta["features"]))


def apply(city: str, times, lats, lons, cams: dict, met: dict) -> dict:
    """Corrected median and calibrated log-ranges on the grid.

    cams: {pollutant: (T, ny, nx) CAMS in contract units}; met: {MET variable: (T, ny*nx)}.
    Returns {pollutant: (median (T, ny, nx), q05, q95, meta)} for the pollutants with a usable model; q05/q95 are
    log1p-space residual quantiles: p05 = expm1(log1p(median) + q05), likewise p95.
    """
    models = load(city)
    todo = [p for p in models if p in cams]
    if not todo:
        return {}
    T, ny, nx = next(iter(cams.values())).shape
    LA, LO = np.meshgrid(lats, lons, indexing="ij")
    df = pd.DataFrame({"time": np.repeat(pd.DatetimeIndex(times), ny * nx), "lat": np.tile(LA.ravel(), T),
                       "lon": np.tile(LO.ravel(), T),
                       **{f"cams_{p}": a.reshape(-1) for p, a in cams.items()},
                       **{k: np.asarray(v, float).reshape(-1) for k, v in met.items()}})
    X = features(df)
    out = {}
    for p in todo:
        booster, meta = models[p]
        corr = predict(booster, meta, X).reshape(T, ny, nx)
        median = np.expm1(np.log1p(cams[p]) + corr).clip(0, None)
        q = meta["conformal"]
        out[p] = (median, q["q05"], q["q95"], meta)
    return out
