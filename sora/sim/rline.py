"""Near-road dispersion from line sources, after US EPA R-LINE (Snyder et al. 2013) (spec §11.8, §15.3; Wave 2).

Each road is a line of emitting points (spacing ≤ 15 m). A point's contribution at a receptor is a Gaussian plume
(Briggs urban dispersion curves by stability class, plus the initial spread of vehicle wakes), blended with
R-LINE's meander term, which spreads the plume around the source in light winds:

    C = f_r · C_plume + (1 − f_r) · C_meander,   f_r = U² / (U² + 2σ_v²),   U_e = √(U² + 2σ_v²)

Emissions are relative (road class × lanes as a traffic proxy × an hourly traffic profile): there is no traffic
count for Delhi, so a scale is fitted against stations where this is used (sora/sim/ensemble.py, notebook 08).
shortcut: flat terrain, no street canyons or barriers, Briggs curves instead of R-LINE's Monin–Obukhov similarity.
"""
import json

import numpy as np
from scipy.spatial import cKDTree

KM_PER_DEG = 111.32
SPACING_M = 15.0
RADIUS_M = 1500.0
SIGMA_V = 0.3            # m/s, lateral turbulence floor (R-LINE's default)
SY0, SZ0 = 2.0, 1.5      # m, initial spread in a vehicle wake
H_SRC, Z_REC = 1.3, 2.0  # m, source and receptor heights
CLASS_W = {"motorway": 1.0, "trunk": 0.9, "primary": 0.6, "secondary": 0.35, "tertiary": 0.2}  # relative traffic
# relative traffic by IST hour (weekday), two peaks; a common shape for Indian cities (no Delhi counts to fit)
TRAFFIC = np.array([0.25, 0.18, 0.15, 0.15, 0.2, 0.35, 0.6, 0.9, 1.0, 1.0, 0.95, 0.9,
                    0.88, 0.88, 0.9, 0.95, 1.0, 1.0, 1.0, 0.95, 0.85, 0.7, 0.5, 0.35])
# Briggs (1973) urban curves: σy = a·x·(1 + 0.0004x)^−½ ; σz by class (x in m)
_SY = {"B": 0.32, "C": 0.22, "D": 0.16, "E": 0.11, "F": 0.11}


def sigma_z(x, cls):
    if cls == "B":
        return 0.24 * x * np.sqrt(1 + 0.001 * x)
    if cls == "C":
        return 0.20 * x
    if cls == "D":
        return 0.14 * x / np.sqrt(1 + 0.0003 * x)
    return 0.08 * x / np.sqrt(1 + 0.0015 * x)


def stability(wind_ms: float, ist_hour: float, blh_m: float | None = None) -> str:
    """Pasquill–Gifford class from wind, day/night and mixing height (urban: no class A, low winds not below F)."""
    day = 7 <= ist_hour < 18
    if day:
        return "B" if wind_ms < 2 else "C" if wind_ms < 5 else "D"
    if blh_m is not None and blh_m > 600:
        return "D"
    return "F" if wind_ms < 2 else "E" if wind_ms < 3 else "D"


class Roads:
    """Road segments as emitting points in a local km frame around the city."""

    def __init__(self, lat0, lon0, x0, y0, x1, y1, weight):
        self.lat0, self.lon0 = lat0, lon0
        L = np.hypot(x1 - x0, y1 - y0) * 1000
        n = np.maximum(1, np.ceil(L / SPACING_M)).astype(int)
        seg = np.repeat(np.arange(len(L)), n)
        frac = (np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n) + 0.5) / np.repeat(n, n)
        self.px = (x0[seg] + frac * (x1 - x0)[seg]) * 1000
        self.py = (y0[seg] + frac * (y1 - y0)[seg]) * 1000
        self.q = weight[seg] * (L / n)[seg]          # relative emission per point (per metre × metres)
        self.seg = seg
        self.mid = np.c_[(x0 + x1) / 2, (y0 + y1) / 2] * 1000
        self.weight, self.length = weight, L
        self.tree = cKDTree(np.c_[self.px, self.py])

    @classmethod
    def from_osm(cls, path, lat0, lon0):
        """From an Overpass `out geom` dump of main roads (data/osm.fetch_major)."""
        x0, y0, x1, y1, w = [], [], [], [], []
        cos = np.cos(np.radians(lat0))
        for way in json.loads(open(path, encoding="utf-8").read())["elements"]:
            hw = way["tags"]["highway"].removesuffix("_link")
            if hw not in CLASS_W:
                continue
            try:
                lanes = float(str(way["tags"].get("lanes", "")).split(";")[0])
            except ValueError:
                lanes = np.nan
            wt = CLASS_W[hw] * (lanes / 2 if np.isfinite(lanes) and lanes > 0 else 1.0) * (0.5 if "_link" in way["tags"]["highway"] else 1)
            g = way.get("geometry", [])
            for a, b in zip(g, g[1:]):
                x0.append((a["lon"] - lon0) * KM_PER_DEG * cos), y0.append((a["lat"] - lat0) * KM_PER_DEG)
                x1.append((b["lon"] - lon0) * KM_PER_DEG * cos), y1.append((b["lat"] - lat0) * KM_PER_DEG)
                w.append(wt)
        return cls(lat0, lon0, *(np.asarray(v, float) for v in (x0, y0, x1, y1, w)))

    def xy(self, lat, lon) -> np.ndarray:
        """Points (lat, lon) → local metres."""
        cos = np.cos(np.radians(self.lat0))
        return np.c_[(np.asarray(lon, float) - self.lon0) * KM_PER_DEG * cos, (np.asarray(lat, float) - self.lat0) * KM_PER_DEG] * 1000

    def neighbours(self, rec_xy: np.ndarray, radius_m: float = RADIUS_M) -> list[np.ndarray]:
        return [np.asarray(i, int) for i in self.tree.query_ball_point(rec_xy, radius_m)]


def concentrations(roads: Roads, rec_xy: np.ndarray, wind_to_deg: float, wind_ms: float, cls: str,
                   near: list | None = None) -> np.ndarray:
    """(R,) relative concentration at receptors (metres in the roads' frame) for one weather state."""
    near = near if near is not None else roads.neighbours(rec_xy)
    th = np.radians(wind_to_deg)
    ux, uy = np.sin(th), np.cos(th)                      # unit vector the wind blows TO (east, north)
    U = max(wind_ms, 0.2)
    Ue = np.sqrt(U ** 2 + 2 * SIGMA_V ** 2)
    fr = U ** 2 / Ue ** 2
    vert = lambda sz: (np.exp(-(Z_REC - H_SRC) ** 2 / (2 * sz ** 2)) + np.exp(-(Z_REC + H_SRC) ** 2 / (2 * sz ** 2))) / (np.sqrt(2 * np.pi) * sz)
    out = np.zeros(len(rec_xy))
    for r, idx in enumerate(near):
        if not len(idx):
            continue
        dx, dy = rec_xy[r, 0] - roads.px[idx], rec_xy[r, 1] - roads.py[idx]
        x = dx * ux + dy * uy                             # downwind distance
        y = -dx * uy + dy * ux                            # crosswind
        q = roads.q[idx]
        dist = np.maximum(np.hypot(dx, dy), 1.0)
        szm = np.sqrt(SZ0 ** 2 + sigma_z(dist, cls) ** 2)
        meander = q / (2 * np.pi * dist * Ue) * vert(szm)
        down = x > 0
        xd = np.maximum(x, 1.0)
        sy = np.sqrt(SY0 ** 2 + (_SY[cls] * xd / np.sqrt(1 + 0.0004 * xd)) ** 2)
        sz = np.sqrt(SZ0 ** 2 + sigma_z(xd, cls) ** 2)
        plume = np.where(down, q / (np.sqrt(2 * np.pi) * sy * Ue) * np.exp(-y ** 2 / (2 * sy ** 2)) * vert(sz), 0.0)
        out[r] = float(np.sum(fr * plume + (1 - fr) * meander))
    return out
