"""Regional grid history for the neural operator (notebook 05): CAMS PM2.5 and weather on a lat/lon grid, hourly.

No keys: Open-Meteo serves the CAMS global forecast (air-quality API, from Aug 2022) and ERA5 (archive API) at any
point. The box around Delhi (~350 km) covers the upwind north-west (Haryana / southern Punjab) and the plain to the
east. Open-Meteo's free tier counts a request as (points × fortnights) calls, ~10,000 a day, so the fetch goes in
cached fortnight blocks, paced, resumable across days (a 90-point grid × 23 months ≈ 9,000 calls).
"""
import time
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

AQ_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
ERA5_URL = "https://archive-api.open-meteo.com/v1/archive"
DELHI_BOX = (27.4, 75.4, 30.6, 79.0)  # s, w, n, e: a 9 × 10 grid at 0.4°
RES = 0.4                             # CAMS global's own grid spacing
MET = ("wind_speed_10m", "wind_direction_10m", "boundary_layer_height", "precipitation")
POINTS = 100                          # per request
CHUNK_DAYS = 14                       # one "call unit" of Open-Meteo's quota per point
CALLS_PER_MIN = 400                   # stay under the free tier's 600 a minute


def grid(box=DELHI_BOX, res=RES):
    s, w, n, e = box
    return np.round(np.arange(s, n + 1e-9, res), 4), np.round(np.arange(w, e + 1e-9, res), 4)


def _get(url, params, tries=12):
    """GET with patience: Open-Meteo answers 429 when a minute's or an hour's quota is used up."""
    for i in range(tries):
        try:
            r = httpx.get(url, params=params, timeout=300)
        except httpx.TransportError:
            time.sleep(10 * (i + 1))
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(min(900, 60 * (i + 1)))  # minute limits clear in 60 s, hourly ones within the hour
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"{url}: {r.status_code} {r.text[:200]}")
        js = r.json()
        return js if isinstance(js, list) else [js]
    raise RuntimeError(f"{url}: still rate-limited after {tries} tries (daily quota?) - rerun later, cached blocks are kept")


def _block(url, la, lo, variables, a, b):
    """(T, n_points) per variable for one chunk of points and dates."""
    js = _get(url, {"latitude": ",".join(f"{x:.4f}" for x in la), "longitude": ",".join(f"{x:.4f}" for x in lo),
                    "hourly": ",".join(variables), "start_date": a, "end_date": b, "timezone": "GMT", "wind_speed_unit": "ms"})
    times = pd.to_datetime(js[0]["hourly"]["time"], utc=True)
    return times, {v: np.array([p["hourly"][v] for p in js], float).T for v in variables}


def fetch(start: str, end: str, cache: Path, box=DELHI_BOX, res=RES) -> Path:
    """Hourly arrays on the grid, saved as .npz: times (unix s), lats, lons, pm25, u, v, blh, rain [T, ny, nx]."""
    lats, lons = grid(box, res)
    LA, LO = np.meshgrid(lats, lons, indexing="ij")
    la, lo = LA.ravel(), LO.ravel()
    out = Path(cache) / f"grid_{start}_{end}_{res}.npz"
    if out.exists():
        return out
    days = pd.date_range(start, end, freq=f"{CHUNK_DAYS}D").append(pd.DatetimeIndex([pd.Timestamp(end) + pd.Timedelta(days=1)]))
    blocks = Path(cache) / "grid_blocks"
    blocks.mkdir(parents=True, exist_ok=True)
    parts = []
    for a, b in zip(days[:-1], days[1:]):
        a_s, b_s = f"{a:%Y-%m-%d}", f"{b - pd.Timedelta(days=1):%Y-%m-%d}"
        cols = {"pm2_5": [], **{v: [] for v in MET}}
        for i in range(0, len(la), POINTS):
            f = blocks / f"{box}_{res}_{i}_{a_s}_{b_s}.npz".replace(" ", "")
            if not f.exists():
                t0 = time.time()
                t, aq = _block(AQ_URL, la[i:i + POINTS], lo[i:i + POINTS], ["pm2_5"], a_s, b_s)
                _, met = _block(ERA5_URL, la[i:i + POINTS], lo[i:i + POINTS], list(MET), a_s, b_s)
                np.savez_compressed(f, times=t.as_unit("s").asi8, **{k: v for k, v in {**aq, **met}.items()})  # unit-safe
                calls = 2 * len(la[i:i + POINTS]) * max(1, (b - a).days / 14)
                time.sleep(max(0.0, calls / CALLS_PER_MIN * 60 - (time.time() - t0)))  # pace under the per-minute quota
            with np.load(f) as z:  # closes the file (Windows keeps an open .npz locked)
                t = pd.to_datetime(z["times"], unit="s", utc=True)
                for k in cols:
                    cols[k].append(z[k])
        parts.append((t, {k: np.concatenate(v, 1) for k, v in cols.items()}))
    times = np.concatenate([p[0].as_unit("s").asi8 for p in parts])
    cat = lambda k: np.concatenate([p[1][k] for p in parts]).reshape(len(times), len(lats), len(lons))
    spd, frm = cat("wind_speed_10m"), np.radians(cat("wind_direction_10m"))
    Path(cache).mkdir(parents=True, exist_ok=True)
    np.savez_compressed(out, times=times, lats=lats, lons=lons, pm25=cat("pm2_5").astype(np.float32),
                        u=(-spd * np.sin(frm)).astype(np.float32), v=(-spd * np.cos(frm)).astype(np.float32),
                        blh=cat("boundary_layer_height").astype(np.float32), rain=cat("precipitation").astype(np.float32))
    return out
