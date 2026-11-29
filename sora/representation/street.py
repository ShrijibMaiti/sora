"""Land-use features around any point, from the city's main roads (spec §15.2 LUR, the street-level layer).

Neighbourhood scale (300 m – 1 km): how much heavy traffic surrounds a place, which the ~4 km forecast grid can't
see. The plume right beside a road (metres) is the near-road prior's job (exposure/microenv.py), not this.
"""
import json
import threading

import numpy as np
from scipy.spatial import cKDTree

from .. import config
from ..data import osm

FEATURES = ("major_300m", "major_1km", "minor_300m", "log_dist_major")
KM_PER_DEG = 111.32


class Streets:
    def __init__(self, seg: dict, lat0: float):
        self.lat0 = lat0
        self.length = np.asarray(seg["length"], float)
        self.major = np.asarray(seg["major"], bool)
        self.xy = self._xy(np.asarray(seg["mid_lat"]), np.asarray(seg["mid_lon"]))
        self.tree_all = cKDTree(self.xy)
        self.tree_major = cKDTree(self.xy[self.major]) if self.major.any() else None

    def _xy(self, lat, lon):
        return np.c_[np.asarray(lon, float) * KM_PER_DEG * np.cos(np.radians(self.lat0)), np.asarray(lat, float) * KM_PER_DEG]

    def features(self, lat, lon) -> np.ndarray:
        """(n, 4): km of major road within 300 m and 1 km, km of secondary/tertiary within 300 m, log10 metres to the
        nearest major road (capped at 3 km)."""
        p = self._xy(np.atleast_1d(lat), np.atleast_1d(lon))
        out = np.zeros((len(p), 4))
        for col, r_km, want_major in ((0, 0.3, True), (1, 1.0, True), (2, 0.3, False)):
            for i, idx in enumerate(self.tree_all.query_ball_point(p, r_km)):
                idx = np.asarray(idx, int)
                sel = idx[self.major[idx] == want_major]
                out[i, col] = self.length[sel].sum() / 1000
        if self.tree_major is not None:
            d, _ = self.tree_major.query(p)
            out[:, 3] = np.log10(np.clip(d * 1000, 10, 3000))
        else:
            out[:, 3] = np.log10(3000)
        return out


_cache: dict[str, Streets] = {}
_lock = threading.Lock()


def get(key: str) -> Streets:
    """Main-road layer for a city (Overpass once, cached on disk)."""
    with _lock:
        if key not in _cache:
            path = config.CACHE / f"major_roads_{key}.json"
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                osm.fetch_major(config.CITIES[key].bbox, path)
            s, w, n, e = config.CITIES[key].bbox
            _cache[key] = Streets(osm.load_segments(path), (s + n) / 2)
        return _cache[key]


def load_lur(path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
