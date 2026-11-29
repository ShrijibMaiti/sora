"""Hourly PM2.5 at reference stations from OpenAQ v3, which mirrors CPCB CAAQMS (spec §11.1).

Needs a free API key in OPENAQ_API_KEY. Without it the pipeline degrades to CAMS only (spec §39, L3).
"""
import logging
import os
import time
from functools import lru_cache
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import httpx
import pandas as pd

log = logging.getLogger("sora.openaq")
BASE = "https://api.openaq.org/v3"
PM25 = 2  # OpenAQ parameter id for pm25
WORKERS = 3


def _get(client, path, params, tries=8):
    """GET with retries: rate limits (waits as long as OpenAQ asks), server errors and timeouts."""
    for attempt in range(tries):
        try:
            r = client.get(BASE + path, params=params)
        except httpx.TransportError:
            if attempt == tries - 1:
                raise
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            wait = r.headers.get("retry-after") or r.headers.get("x-ratelimit-reset")
            time.sleep(min(float(wait) + 1, 120) if wait and wait.replace(".", "").isdigit() else min(2 ** attempt, 60))
            continue
        r.raise_for_status()
        time.sleep(1.05)  # free tier: 60 requests/minute
        return r.json()
    r.raise_for_status()


def stations(bbox, now, api_key=None, max_age_h=3):
    """Reference PM2.5 monitors in bbox as [{name, lat, lon, reporting}], from one /locations call; None without a key.

    `reporting` = a value within the last `max_age_h` hours (OpenAQ `datetimeLast`).
    """
    key = api_key or os.environ.get("OPENAQ_API_KEY")
    if not key:
        return None
    s, w, n, e = bbox
    with httpx.Client(headers={"X-API-Key": key}, timeout=60) as c:
        locs = _get(c, "/locations", {"bbox": f"{w},{s},{e},{n}", "parameters_id": PM25, "limit": 1000})["results"]
    out = []
    for loc in locs:
        if not loc.get("isMonitor"):
            continue
        last = (loc.get("datetimeLast") or {}).get("utc")
        out.append({"name": loc.get("name") or f"Station {loc['id']}",
                    "lat": loc["coordinates"]["latitude"], "lon": loc["coordinates"]["longitude"],
                    "reporting": bool(last) and now - pd.Timestamp(last) <= pd.Timedelta(hours=max_age_h)})
    return out


# OpenAQ names → Sora keys, molar mass for ppb → µg/m³ (25 °C, 1 atm: µg/m³ = ppb × M / 24.45), unit Sora stores
PARAMS = {"pm25": ("pm25", None), "pm10": ("pm10", None), "no2": ("no2", 46.01), "o3": ("o3", 48.00),
          "so2": ("so2", 64.07), "co": ("co", 28.01)}


def _to_sora_units(key: str, units: str, values):
    """OpenAQ value → µg/m³ (CO → mg/m³, as CPCB and the field contract use). None if the unit is unknown."""
    v = pd.to_numeric(pd.Series(values), errors="coerce")
    u = units.replace("Â", "").lower()
    mass = PARAMS[key][1]
    if u in ("µg/m³", "ug/m3", "μg/m³"):
        out = v
    elif u == "ppb" and mass:
        out = v * mass / 24.45
    elif u == "ppm" and mass:
        out = v * 1000 * mass / 24.45
    else:
        return None
    return out / 1000 if key == "co" else out


UNITS_TABLE = Path(__file__).with_name("openaq_units.csv")


@lru_cache(maxsize=1)
def unit_factors() -> dict:
    """{(openaq_id, pollutant, unit label) or (pollutant, unit label): factor} measured against CPCB files (scripts/openaq_units.py): OpenAQ's unit labels
    are unreliable for Indian gases (CPCB CO in mg/m³ labelled µg/m³; µg/m³ values labelled ppb)."""
    if not UNITS_TABLE.exists():
        return {}
    t = pd.read_csv(UNITS_TABLE).dropna(subset=["factor"])
    out = {(int(r.openaq_id), r.pollutant, r.units_label): float(r.factor) for r in t.itertuples()}
    # stations without overlapping CPCB data: the factor most stations with the same pollutant and label showed
    for (p, label), g in t.groupby(["pollutant", "units_label"]):
        out[(p, label)] = float(g.factor.mode().iloc[0])
    return out


def fetch_hours(location_ids, start, end, pollutants=tuple(PARAMS), api_key=None):
    """Hourly values at the given OpenAQ locations: DataFrame [openaq_id, time (UTC hour start), pollutant, value,
    raw, units]. `value` is in Sora units: raw × the measured factor (unit_factors) where there is one, else the
    conversion the unit label implies. One sensor per location and pollutant, preferring µg/m³. None without a key."""
    key = api_key or os.environ.get("OPENAQ_API_KEY")
    if not key:
        return None
    def one(c, loc_id):
        rows = []
        try:
            loc = _get(c, f"/locations/{int(loc_id)}", {})["results"][0]
        except httpx.HTTPError as e:
            log.warning("OpenAQ location %s skipped: %s", loc_id, e)
            return rows
        for p in pollutants:
            sensors = [s for s in loc["sensors"] if s["parameter"]["name"] == PARAMS[p][0]]
            if not sensors:
                continue
            page, got = 1, []
            try:
                # several sensors for one gas: some are stale feeds with other units; use the one with the most data
                first = [(s, _get(c, f"/sensors/{s['id']}/hours", {"datetime_from": start.isoformat(),
                                                                   "datetime_to": end.isoformat(), "limit": 1000, "page": 1})["results"])
                         for s in sensors]
                s, res = max(first, key=lambda sr: len(sr[1]))
                while True:
                    if page > 1:
                        res = _get(c, f"/sensors/{s['id']}/hours", {"datetime_from": start.isoformat(),
                                                                     "datetime_to": end.isoformat(), "limit": 1000, "page": page})["results"]
                    units, raw = s["parameter"]["units"], [h["value"] for h in res]
                    f = unit_factors().get((int(loc_id), p, units)) or unit_factors().get((p, units))
                    vals = pd.Series(raw, dtype=float) * f if f else _to_sora_units(p, units, raw)
                    if vals is not None:
                        got += [(int(loc_id), h["period"]["datetimeFrom"]["utc"], p, v, r, units)
                                for h, v, r in zip(res, vals, raw)]
                    if len(res) < 1000:
                        break
                    page += 1
            except httpx.HTTPError as e:  # one broken sensor must not lose the rest of the download
                log.warning("OpenAQ %s at location %s skipped: %s", p, loc_id, e)
                continue
            rows += got
        return rows

    # OpenAQ answers in ~3 s, so a few stations at once stay under the free tier's 60 requests a minute
    with httpx.Client(headers={"X-API-Key": key}, timeout=60) as c, ThreadPoolExecutor(WORKERS) as pool:
        rows = [r for part in pool.map(lambda i: one(c, i), location_ids) for r in part]
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["openaq_id", "time", "pollutant", "value", "raw", "units"])
    df["time"] = pd.to_datetime(df["time"], utc=True).dt.floor("h")
    return df


_sensors: dict[int, tuple[float, dict]] = {}  # location → (fetched at, {sensor id: (pollutant, units)})


def latest(location_ids, since, pollutants=tuple(PARAMS), api_key=None):
    """Newest reading per sensor at each location, if newer than `since`: DataFrame [openaq_id, time (UTC hour),
    pollutant, value] in Sora units. One /latest call per location (sensor lists cached for a day). None without a key."""
    key = api_key or os.environ.get("OPENAQ_API_KEY")
    if not key:
        return None
    names = {PARAMS[p][0]: p for p in pollutants}

    def one(c, loc_id):
        loc_id = int(loc_id)
        try:
            if loc_id not in _sensors or time.time() - _sensors[loc_id][0] > 86400:
                loc = _get(c, f"/locations/{loc_id}", {})["results"][0]
                _sensors[loc_id] = (time.time(), {s["id"]: (s["parameter"]["name"], s["parameter"]["units"]) for s in loc["sensors"]})
            res = _get(c, f"/locations/{loc_id}/latest", {})["results"]
        except httpx.HTTPError as e:
            log.warning("OpenAQ latest for location %s skipped: %s", loc_id, e)
            return []
        rows, sensors = [], _sensors[loc_id][1]
        for r in res:
            name, units = sensors.get(r["sensorsId"], (None, ""))
            t = pd.Timestamp(r["datetime"]["utc"])
            if name not in names or t < since:  # other parameters, or a sensor that stopped reporting long ago
                continue
            p = names[name]
            f = unit_factors().get((loc_id, p, units)) or unit_factors().get((p, units))
            v = r["value"] * f if f else _to_sora_units(p, units, [r["value"]])
            v = v if f else (None if v is None else float(v.iloc[0]))
            if v is not None:
                rows.append((loc_id, t.floor("h"), p, v))
        return rows

    with httpx.Client(headers={"X-API-Key": key}, timeout=60) as c, ThreadPoolExecutor(WORKERS) as pool:
        rows = [r for part in pool.map(lambda i: one(c, i), location_ids) for r in part]
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["openaq_id", "time", "pollutant", "value"])
    return df.groupby(["openaq_id", "time", "pollutant"], as_index=False).value.mean()  # two sensors → one value


def fetch_pm25(bbox, start, end, api_key=None):
    """DataFrame [station, lat, lon, time (UTC hour), value µg/m³], or None without a key/data."""
    key = api_key or os.environ.get("OPENAQ_API_KEY")
    if not key:
        return None
    s, w, n, e = bbox
    rows = []
    with httpx.Client(headers={"X-API-Key": key}, timeout=60) as c:
        locs = _get(c, "/locations", {"bbox": f"{w},{s},{e},{n}", "parameters_id": PM25, "limit": 1000})["results"]
        for loc in locs:
            # shortcut: reference monitors only; low-cost sensors need RH calibration first (spec §12.4, T1)
            if not loc.get("isMonitor"):
                continue
            lat, lon = loc["coordinates"]["latitude"], loc["coordinates"]["longitude"]
            for sensor in loc["sensors"]:
                if sensor["parameter"]["name"] != "pm25":
                    continue
                page = 1
                while True:
                    res = _get(c, f"/sensors/{sensor['id']}/hours", {
                        "datetime_from": start.isoformat(), "datetime_to": end.isoformat(),
                        "limit": 1000, "page": page})["results"]
                    rows += [(loc["id"], lat, lon, h["period"]["datetimeTo"]["utc"], h["value"]) for h in res]
                    if len(res) < 1000:
                        break
                    page += 1
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["station", "lat", "lon", "time", "value"])
    df["time"] = pd.to_datetime(df["time"], utc=True).dt.floor("h")
    return df
