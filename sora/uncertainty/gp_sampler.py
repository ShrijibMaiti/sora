"""Spatially correlated local errors (spec §19.3, the Gaussian-process residual model; Wave 2).

The first sampler gave every map cell its own independent local error, so two places 1 km apart were as unrelated
as two places 20 km apart. Station errors say otherwise: beyond the city-wide part, nearby stations' errors still
move together, fading with distance. This fits that fade as an exponential correlation (a Matérn field with
smoothness ½, the SPDE-GP baseline of §19.3) with a nugget for what no neighbour shares, and draws local error
fields with it (AR(1) in time as before).

shortcut: one length scale for the whole city and every hour; a generative sampler (§19.3, ADR-009) is Wave 3.
"""
import warnings

import numpy as np

KM_PER_DEG = 111.32
BINS_KM = (0, 2, 4, 6, 9, 12, 16, 22, 30, 45)


def km(lat, lon) -> np.ndarray:
    lat, lon = np.asarray(lat, float), np.asarray(lon, float)
    cos = np.cos(np.radians(lat.mean()))
    dy = (lat[:, None] - lat[None, :]) * KM_PER_DEG
    dx = (lon[:, None] - lon[None, :]) * KM_PER_DEG * cos
    return np.hypot(dx, dy)


def correlogram(A: np.ndarray, D: np.ndarray, min_pairs: int = 500) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(distance, correlation, n) for station pairs: correlation of their local errors (A: time × station)."""
    S = A.shape[1]
    d, r, n = [], [], []
    for i in range(S):
        for j in range(i + 1, S):
            ok = np.isfinite(A[:, i]) & np.isfinite(A[:, j])
            if ok.sum() >= min_pairs and D[i, j] > 0.1:  # same-site instruments say nothing about distance
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    c = np.corrcoef(A[ok, i], A[ok, j])[0, 1]
                if np.isfinite(c):
                    d.append(D[i, j]), r.append(c), n.append(ok.sum())
    return np.array(d), np.array(r), np.array(n)


def fit(d: np.ndarray, r: np.ndarray, w: np.ndarray | None = None) -> dict:
    """Weighted least squares of r ≈ (1 − nugget) · exp(−d / length) on a grid; local errors' own correlation.

    Anomalies are measured against the network mean, which makes far pairs slightly negative; the fit floors the
    curve at the far-pair mean (`floor`) so that bias doesn't shrink the length."""
    w = np.ones_like(r) if w is None else np.asarray(w, float)
    floor = float(np.average(r[d >= np.quantile(d, 0.75)], weights=w[d >= np.quantile(d, 0.75)])) if len(d) >= 8 else 0.0
    best = None
    for L in np.geomspace(0.3, 40, 60):
        for nug in np.linspace(0, 0.95, 39):
            pred = floor + (1 - nug - floor) * np.exp(-d / L)
            sse = float(np.sum(w * (r - pred) ** 2))
            if best is None or sse < best[0]:
                best = (sse, L, nug)
    return {"length_km": round(float(best[1]), 2), "nugget": round(float(best[2]), 3), "floor": round(floor, 3)}


def binned(d, r, n) -> list[dict]:
    out = []
    for a, b in zip(BINS_KM[:-1], BINS_KM[1:]):
        m = (d >= a) & (d < b)
        if m.any():
            out.append({"km": f"{a}–{b}", "pairs": int(m.sum()), "corr": round(float(np.average(r[m], weights=n[m])), 3)})
    return out


def factor(lat_cells, lon_cells, length_km: float, nugget: float) -> np.ndarray:
    """Lower Cholesky factor of the cells' local-error correlation (cells flattened)."""
    D = km(lat_cells, lon_cells)
    K = (1 - nugget) * np.exp(-D / length_km) + nugget * np.eye(len(D))
    return np.linalg.cholesky(K + 1e-9 * np.eye(len(D)))


def local_noise(rng, S: int, T: int, Lc: np.ndarray, rho: float, shape) -> np.ndarray:
    """(S, T, *shape) standard-normal local errors, correlated in space by Lc and AR(1) in time."""
    x = rng.standard_normal((S, T, Lc.shape[0])) @ Lc.T
    for t in range(1, T):
        x[:, t] = rho * x[:, t - 1] + np.sqrt(1 - rho ** 2) * x[:, t]
    return x.reshape(S, T, *shape)
