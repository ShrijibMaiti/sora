"""Training table for the field-correction models (notebooks/01_data_prep, spec §43 T0).

One row per CPCB station × UTC hour: what the station measured, what CAMS forecast at that station (Open-Meteo, the
same source the live server reads) and the ERA5 weather there. Missing values stay missing, never imputed (§12.4).
CO is in mg/m³ throughout (CPCB's unit; CAMS converted).

shortcut: Open-Meteo's CAMS history is the short-range forecast stitched hour by hour, so the correction learns the
0–24 h error only; longer leads lean on the conformal ranges until archived multi-lead forecasts (ADS) are used.
"""
import logging
import time
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from . import qc
from .openmeteo import MET_VARS

log = logging.getLogger("sora.training")
RELEASE = "https://github.com/Vonter/india-cpcb-aqi/releases/download/{y}/cpcb-air-quality-{y}.parquet"
STATIONS = Path(__file__).with_name("cpcb_stations.csv")
OBS = {"pm25": "PM2.5 (µg/m³)", "pm10": "PM10 (µg/m³)", "no2": "NO2 (µg/m³)", "o3": "Ozone (µg/m³)",
       "so2": "SO2 (µg/m³)", "co": "CO (mg/m³)"}
CAMS = {"pm25": "pm2_5", "pm10": "pm10", "no2": "nitrogen_dioxide", "o3": "ozone", "so2": "sulphur_dioxide",
        "co": "carbon_monoxide"}
AQ_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
ERA5_URL = "https://archive-api.open-meteo.com/v1/archive"
POINTS = 10  # stations per Open-Meteo request: keeps each answer a few MB
IST = "Asia/Kolkata"


def stations(city: str) -> pd.DataFrame:
    """station_id, name, lat, lon for one city (from scripts/cpcb_stations.py)."""
    return pd.read_csv(STATIONS).query("city == @city").reset_index(drop=True)


def download(year: int, cache: Path) -> Path:
    """The CPCB year file (all India, ~750 MB), downloaded once into `cache`."""
    path = cache / f"cpcb-{year}.parquet"
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        with httpx.stream("GET", RELEASE.format(y=year), follow_redirects=True, timeout=600) as r:
            r.raise_for_status()
            with tmp.open("wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
        tmp.replace(path)  # never leave half a file that looks complete
    return path


def hourly_obs(raw: pd.DataFrame, st: pd.DataFrame) -> pd.DataFrame:
    """15-min CPCB rows (Station ID, Timestamp, OBS columns) → station × hour with obs_<pollutant>, after QC."""
    raw = raw.rename(columns={"Station ID": "station", **{v: k for k, v in OBS.items()}})
    # CPCB clocks are IST although the files label them UTC: station ozone peaks at "14:00" (19:30 IST if it were
    # UTC) while CAMS peaks at 08:00 UTC; shifting 5.5 h raises the station–CAMS correlation for O₃ from 0.09 to 0.5.
    local = pd.to_datetime(raw["Timestamp"], utc=True).dt.tz_localize(None)
    raw["time"] = local.dt.tz_localize(IST).dt.tz_convert("UTC").dt.floor("h")
    coords = st.set_index("station_id")[["lat", "lon"]]
    out = None
    for p in OBS:
        if p not in raw:
            continue
        one = raw[["station", "time", p]].dropna().rename(columns={p: "value"})
        one = one.join(coords, on="station")
        one = qc.clean(one)[["station", "time", "value"]].rename(columns={"value": f"obs_{p}"})
        out = one if out is None else out.merge(one, on=["station", "time"], how="outer")
    return out.sort_values(["station", "time"]).reset_index(drop=True)


def observations(city: str, years, cache: Path) -> pd.DataFrame:
    st = stations(city)
    cols = ["Station ID", "Timestamp", *OBS.values()]
    frames = []
    for y in years:
        df = pd.read_parquet(download(y, cache), columns=cols, filters=[("Station ID", "in", list(st.station_id))])
        log.info("cpcb %s %s: %d rows", city, y, len(df))
        frames.append(df)
    return hourly_obs(pd.concat(frames, ignore_index=True), st)


def _get(url: str, params: dict, tries: int = 5) -> list:
    for i in range(tries):
        r = httpx.get(url, params=params, timeout=300)
        if r.status_code == 429 or r.status_code >= 500:  # rate limit or busy: wait and retry
            time.sleep(min(60, 5 * 2 ** i))
            continue
        r.raise_for_status()
        js = r.json()
        return js if isinstance(js, list) else [js]
    r.raise_for_status()
    raise RuntimeError(f"{url}: still {r.status_code} after {tries} tries")


def _points(url: str, st: pd.DataFrame, variables: list, start: str, end: str, cache: Path, tag: str) -> pd.DataFrame:
    """Open-Meteo hourly `variables` at each station, one request per POINTS stations × year, cached as parquet."""
    frames = []
    years = range(pd.Timestamp(start).year, pd.Timestamp(end).year + 1)
    for i in range(0, len(st), POINTS):
        part = st.iloc[i:i + POINTS]
        for y in years:
            a, b = max(pd.Timestamp(start), pd.Timestamp(f"{y}-01-01")), min(pd.Timestamp(end), pd.Timestamp(f"{y}-12-31"))
            path = cache / f"{tag}_{part.station_id.iloc[0]}_{len(part)}_{a:%Y%m%d}_{b:%Y%m%d}.parquet"
            if not path.exists():
                js = _get(url, {"latitude": ",".join(f"{x:.4f}" for x in part.lat),
                                "longitude": ",".join(f"{x:.4f}" for x in part.lon),
                                "hourly": ",".join(variables), "start_date": f"{a:%Y-%m-%d}", "end_date": f"{b:%Y-%m-%d}",
                                "timezone": "GMT", "wind_speed_unit": "ms"})
                rows = [pd.DataFrame({"station": sid, "time": pd.to_datetime(p["hourly"]["time"], utc=True),
                                      **{v: np.asarray(p["hourly"][v], float) for v in variables}})
                        for sid, p in zip(part.station_id, js)]
                cache.mkdir(parents=True, exist_ok=True)
                pd.concat(rows, ignore_index=True).to_parquet(path)
            frames.append(pd.read_parquet(path))
    return pd.concat(frames, ignore_index=True)


def cams(st, start, end, cache) -> pd.DataFrame:
    df = _points(AQ_URL, st, list(CAMS.values()), start, end, cache, "cams")
    df = df.rename(columns={v: f"cams_{k}" for k, v in CAMS.items()})
    df["cams_co"] = df["cams_co"] / 1000  # µg/m³ → mg/m³, CPCB's unit
    return df


def era5(st, start, end, cache) -> pd.DataFrame:
    return _points(ERA5_URL, st, MET_VARS, start, end, cache, "era5")


def recent_obs(city: str, start: str, end: str, cache: Path) -> pd.DataFrame:
    """Station × hour obs_* from OpenAQ for months the CPCB yearly files don't cover yet (same stations, same QC).
    Needs OPENAQ_API_KEY. OpenAQ's own clock is UTC (no IST shift)."""
    from . import openaq
    st = stations(city)
    path = cache / f"openaq_{city}_{start}_{end}.parquet"
    if path.exists():
        raw = pd.read_parquet(path)
    else:
        raw = openaq.fetch_hours(st.openaq_id.tolist(), pd.Timestamp(start, tz="UTC"),
                                 pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1))
        if raw is None:
            raise RuntimeError("no OpenAQ data (is OPENAQ_API_KEY set?)")
        cache.mkdir(parents=True, exist_ok=True)
        raw.to_parquet(path)
    ids = st.set_index("openaq_id")
    raw = raw.join(ids[["station_id", "lat", "lon"]], on="openaq_id").rename(columns={"station_id": "station"})
    out = None
    for p in OBS:
        one = raw[raw.pollutant == p][["station", "time", "lat", "lon", "value"]].dropna()
        if one.empty:
            continue
        one = qc.clean(one)[["station", "time", "value"]].rename(columns={"value": f"obs_{p}"})
        out = one if out is None else out.merge(one, on=["station", "time"], how="outer")
    return out.sort_values(["station", "time"]).reset_index(drop=True)


def build_recent(city: str, start: str, end: str, cache: Path = Path("cache")) -> pd.DataFrame:
    """Like build(), from OpenAQ: the newest months, appended to the CPCB table before retraining."""
    st = stations(city)
    obs = recent_obs(city, start, end, cache)
    df = (obs.merge(cams(st, start, end, cache), on=["station", "time"], how="left")
             .merge(era5(st, start, end, cache), on=["station", "time"], how="left")
             .merge(st[["station_id", "lat", "lon"]].rename(columns={"station_id": "station"}), on="station"))
    return df.sort_values(["station", "time"]).reset_index(drop=True)


def build(city: str, start: str = "2022-08-01", end: str = "2025-12-31", cache: Path = Path("cache")) -> pd.DataFrame:
    """The training table for one city: station, time, lat, lon, obs_*, cams_*, weather."""
    st = stations(city)
    years = range(pd.Timestamp(start).year, pd.Timestamp(end).year + 1)
    obs = observations(city, years, cache)
    obs = obs[(obs.time >= pd.Timestamp(start, tz="UTC")) & (obs.time < pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1))]
    df = (obs.merge(cams(st, start, end, cache), on=["station", "time"], how="left")
             .merge(era5(st, start, end, cache), on=["station", "time"], how="left")
             .merge(st[["station_id", "lat", "lon"]].rename(columns={"station_id": "station"}), on="station"))
    return df.sort_values(["station", "time"]).reset_index(drop=True)
