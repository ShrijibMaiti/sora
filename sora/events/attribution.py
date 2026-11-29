"""What drives the coming days' PM2.5 (spec §30.4, source attribution; Wave 3).

The emission inversion (physics/inversion.py, notebook 09) left a mixed-layer transport model and emissions scaled
to Delhi's stations by sector and season. Run forward with the forecast weather over the regional grid (Open-Meteo,
3 days of spin-up so yesterday's pollution is still in the air), it splits each forecast day's PM2.5 at the
stations into

- local sources (road transport, residential burning, power and industry, the rest of EDGAR),
- crop burning upwind (EDGAR's agricultural fires, scaled by season),
- air from beyond the region (the inversion's seasonal background),

and says how much the weather is to blame: the same local emissions run with a typical mixing height for the season
and hour (climatology from the 2025–26 grid, notebook 10) give the "shallow layer factor".

shortcut: annual EDGAR maps with seasonal scalings, not today's fires (FIRMS detections show on the map but don't
yet drive the crop-burning term), and a 44 km grid: shares, not street-level source apportionment.
"""
import json
import logging
import threading
import time

import numpy as np
import pandas as pd

from ..physics import inversion

log = logging.getLogger("sora.attribution")
SPINUP_DAYS = 3
FORECAST_DAYS = 3
LOCAL = ("road transport", "residential", "power and industry", "other")
_cache: dict = {}
_lock = threading.Lock()


def load(city: str) -> dict | None:
    """Posterior emissions and the mixing-height climatology for a city, or None if either is missing."""
    from ..field import correction
    try:
        post = json.loads((correction.MODELS / city / "emissions_posterior.json").read_text(encoding="utf-8"))
        clim = json.loads((correction.MODELS / city / "met_climatology.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {"post": post, "clim": clim["typical_blh_m"]}


def emissions(post: dict, season: str) -> dict:
    """{sector: (ny, nx) flux} = posterior scaling for the season × EDGAR prior map."""
    return {k: np.asarray(v, float) * post["alpha"][k][season]["scale"] for k, v in post["prior_flux_ug_m2_h"].items()}


def climatology(grid: dict, plat, plon) -> dict:
    """{season: 24 hourly (IST) mean mixing heights at the stations, m} from a regional grid history."""
    blh = inversion.at_points(grid["blh"], grid["lats"], grid["lons"], plat, plon).mean(1)
    t = pd.to_datetime(np.asarray(grid["times"]), unit="s", utc=True).tz_convert("Asia/Kolkata")
    df = pd.DataFrame({"blh": blh, "season": inversion.season_of(t.month), "hour": t.hour})
    return {s: [round(float(x), 1) for x in g.groupby("hour").blh.mean().reindex(range(24)).interpolate().to_numpy()]
            for s, g in df.groupby("season")}


def run(grid: dict, post: dict, clim: dict, plat, plon, days_from=None) -> list[dict]:
    """Per IST day (from `days_from` on): shares of local / crop burning / background and the shallow-layer factor.
    The season of each hour picks its emissions and background; the forward model runs once per season used."""
    t = pd.to_datetime(np.asarray(grid["times"]), unit="s", utc=True)
    ist = t.tz_convert("Asia/Kolkata")
    seasons = inversion.season_of(ist.month)
    hours = ist.hour.to_numpy()
    contrib = {k: np.zeros(len(t)) for k in (*LOCAL, "crop burning")}
    typical_local = np.zeros(len(t))
    typical_grid = {**grid, "blh": np.broadcast_to(
        np.array([clim[s][h] for s, h in zip(seasons, hours)], np.float32)[:, None, None], grid["blh"].shape)}
    for s in sorted(set(seasons)):
        em = emissions(post, s)
        m = seasons == s
        for k, S in em.items():
            x = inversion.at_points(inversion.forward(grid, S, inversion.PROFILES[k]), grid["lats"], grid["lons"], plat, plon).mean(1)
            contrib[k][m] = x[m]
            if k in LOCAL:
                typical_local[m] += inversion.at_points(inversion.forward(typical_grid, S, inversion.PROFILES[k]),
                                                        grid["lats"], grid["lons"], plat, plon).mean(1)[m]
    bg = np.array([post["background_ug_m3"][s] for s in seasons])
    df = pd.DataFrame({"local": sum(contrib[k] for k in LOCAL), "crop": contrib["crop burning"], "bg": bg,
                       "typical_local": typical_local, "day": ist.normalize().tz_localize(None)})
    if days_from is not None:
        df = df[df.day >= pd.Timestamp(days_from)]
    out = []
    for d, g in df.groupby("day"):
        if len(g) < 16:
            continue
        tot = g[["local", "crop", "bg"]].mean()
        total = float(tot.sum())
        out.append({"date": d.strftime("%Y-%m-%d"), "pm25_modelled": round(total, 1),
                    "shares": {"local sources": round(float(tot["local"] / total), 3),
                               "crop burning upwind": round(float(tot["crop"] / total), 3),
                               "air from beyond the region": round(float(tot["bg"] / total), 3)},
                    "shallow_layer_factor": round(float(g.local.mean() / max(g.typical_local.mean(), 1e-6)), 2)})
    return out


def live_grid(now: pd.Timestamp) -> dict:
    """The regional grid's weather from SPINUP_DAYS ago to FORECAST_DAYS ahead (one Open-Meteo call per 50 points)."""
    from ..data import openmeteo
    from ..operator.data import grid as op_grid
    lats, lons = op_grid()
    LA, LO = np.meshgrid(lats, lons, indexing="ij")
    vars_ = ["wind_speed_10m", "wind_direction_10m", "boundary_layer_height", "precipitation"]
    js = openmeteo._fetch(openmeteo.MET_URL, LA.ravel(), LO.ravel(), vars_, SPINUP_DAYS, FORECAST_DAYS)
    times = pd.to_datetime(js[0]["hourly"]["time"], utc=True)
    arr = lambda v: np.array([p["hourly"][v] for p in js], float).T.reshape(len(times), len(lats), len(lons))
    spd, frm = arr("wind_speed_10m"), np.radians(arr("wind_direction_10m"))
    fill = lambda a, d: np.where(np.isfinite(a), a, d).astype(np.float32)
    return {"times": times.as_unit("s").asi8, "lats": lats, "lons": lons,
            "u": fill(-spd * np.sin(frm), 0.0), "v": fill(-spd * np.cos(frm), 0.0),
            "blh": fill(arr("boundary_layer_height"), 500.0), "rain": fill(arr("precipitation"), 0.0)}


def for_city(city: str, now=None) -> list[dict]:
    """Forecast days' drivers for a city (cached for an hour; [] without the model files or when the fetch fails)."""
    from ..data import training
    m = load(city)
    if m is None:
        return []
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC")).floor("h")
    with _lock:
        hit = _cache.get(city)
        if hit and time.time() - hit[0] < 3 * 3600:  # 90 points of weather: keep the Open-Meteo quota for the forecast
            return hit[1]
    try:
        st = training.stations(city)
        days = run(live_grid(now), m["post"], m["clim"], st.lat.to_numpy(), st.lon.to_numpy(),
                   days_from=now.tz_convert("Asia/Kolkata").normalize().tz_localize(None))
    except Exception:  # never blocks the events list; tried again on the next request
        log.exception("attribution for %s unavailable", city)
        return []
    with _lock:
        _cache[city] = (time.time(), days)
    return days


def as_events(days: list[dict]) -> list[dict]:
    """Contract ApiEvent items ("drivers"): one per forecast day, start at IST midnight."""
    out = []
    for d in days:
        sh = d["shares"]
        f = d["shallow_layer_factor"]
        weather = (f"A shallow mixing layer keeps local pollution about {f:.1f}× a typical day for the season." if f >= 1.2 else
                   f"Deep mixing and wind dilute local pollution to about {f:.1f}× a typical day." if f <= 0.8 else
                   "Mixing is about typical for the season.")
        start = pd.Timestamp(d["date"]).tz_localize("Asia/Kolkata").tz_convert("UTC")
        out.append({"kind": "drivers", "title": f"What drives PM2.5 on {start.tz_convert('Asia/Kolkata'):%a %d %b}",
                    "body": (f"Local sources about {round(100 * sh['local sources'])}%, crop burning upwind about "
                             f"{round(100 * sh['crop burning upwind'])}%, air from beyond the region about "
                             f"{round(100 * sh['air from beyond the region'])}%. {weather}"),
                    "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": (start + pd.Timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "severity": "info", "probability": 0.6, "attribution": {**sh, "shallow_layer_factor": f}})
    return out


if __name__ == "__main__":  # python -m sora.events.attribution data_cache/training/grid_*.npz → models/delhi/met_climatology.json
    import sys
    from pathlib import Path
    from ..data import training
    from ..field import correction
    with np.load(sys.argv[1]) as z:
        g = {k: z[k] for k in z.files}
    st = training.stations("delhi")
    out = correction.MODELS / "delhi" / "met_climatology.json"
    out.write_text(json.dumps({"typical_blh_m": climatology(g, st.lat.to_numpy(), st.lon.to_numpy()),
                               "source": f"ERA5 via Open-Meteo, {Path(sys.argv[1]).name}, IST hourly means at the stations"}, indent=1),
                   encoding="utf-8")
    print("wrote", out)
