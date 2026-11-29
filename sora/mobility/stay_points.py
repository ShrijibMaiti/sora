"""Stay points (spec §20.4, §27.2; Li et al. 2008): the same rule the phone uses (web/src/lib/track.ts segment), so
the personal twin evaluated here on GeoLife is the one that runs on the device.

A stay: consecutive fixes within STAY_M of the first for at least STAY_MS, with no gap over GAP_MS. Its place is the
mean position of its fixes.
"""
import io
import zipfile
from pathlib import PurePosixPath

import numpy as np
import pandas as pd

STAY_M, STAY_S, GAP_S = 150.0, 600.0, 1200.0   # as track.ts STAY_M, STAY_MS, GAP_MS
MAX_ACC_M = 100.0


def metres(lat1, lon1, lat2, lon2):
    """Equirectangular distance, as track.ts metres()."""
    x = np.radians(np.asarray(lon2) - np.asarray(lon1)) * np.cos(np.radians((np.asarray(lat1) + np.asarray(lat2)) / 2))
    y = np.radians(np.asarray(lat2) - np.asarray(lat1))
    return 6371000.0 * np.hypot(x, y)


def stays(t, lat, lon) -> list[dict]:
    """[{start, end (unix s), lat, lon}] for one person's time-ordered fixes."""
    t, lat, lon = (np.asarray(a, float) for a in (t, lat, lon))
    out, i, n = [], 0, len(t)
    while i < n:
        j = i
        while j + 1 < n and metres(lat[i], lon[i], lat[j + 1], lon[j + 1]) <= STAY_M and t[j + 1] - t[j] <= GAP_S:
            j += 1
        if t[j] - t[i] >= STAY_S:
            out.append({"start": float(t[i]), "end": float(t[j]), "lat": float(lat[i:j + 1].mean()), "lon": float(lon[i:j + 1].mean())})
            i = j + 1
        else:
            i += 1
    return out


def geolife_stays(zip_path, min_points: int = 2000, thin_s: float = 30.0, log=None) -> pd.DataFrame:
    """Stays of every GeoLife user (all trajectories, labelled or not): user, start, end, lat, lon. Fixes are thinned
    to one per `thin_s` seconds first (phone-like; GeoLife logs every 1–5 s)."""
    out = []
    with zipfile.ZipFile(zip_path) as z:
        names = [n for n in z.namelist() if n.endswith(".plt")]
        by_user: dict[str, list[str]] = {}
        for n in names:
            by_user.setdefault(PurePosixPath(n).parts[-3], []).append(n)
        for k, (user, files) in enumerate(sorted(by_user.items())):
            parts = [pd.read_csv(io.BytesIO(z.read(f)), skiprows=6, header=None, usecols=[0, 1, 4]) for f in files]
            p = pd.concat(parts, ignore_index=True)
            if len(p) < min_points:
                continue
            p.columns = ["lat", "lon", "days"]
            p["t"] = ((p.days - 25569.0) * 86400.0).round()   # GeoLife's day count since 1899-12-30 → unix seconds
            p = p.drop_duplicates("t").sort_values("t")
            p = p[(p.t // thin_s).diff().fillna(1) != 0]
            s = stays(p.t, p.lat, p.lon)
            if s:
                out.append(pd.DataFrame(s).assign(user=user))
            if log and k % 20 == 0:
                log(f"{k} users read")
    return pd.concat(out, ignore_index=True)[["user", "start", "end", "lat", "lon"]]
