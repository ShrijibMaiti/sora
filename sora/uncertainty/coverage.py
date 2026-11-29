"""Does a range hold? Coverage, width and CRPS (spec §19.6, §37.2)."""
import numpy as np


def coverage(obs, lo, hi) -> dict:
    """{n, coverage, median relative width} of the ranges [lo, hi] on finite pairs."""
    obs, lo, hi = (np.asarray(x, float).ravel() for x in (obs, lo, hi))
    ok = np.isfinite(obs) & np.isfinite(lo) & np.isfinite(hi)
    if not ok.any():
        return {"n": 0}
    o, a, b = obs[ok], lo[ok], hi[ok]
    mid = np.maximum((a + b) / 2, 1e-9)
    return {"n": int(ok.sum()), "coverage": round(float(np.mean((o >= a) & (o <= b))), 3),
            "rel_width": round(float(np.median((b - a) / mid)), 3)}


def crps_samples(obs, samples) -> float:
    """Mean CRPS of ensembles (n, m) against observations (n,): E|X − y| − ½E|X − X'| (lower is better)."""
    obs, X = np.asarray(obs, float), np.asarray(samples, float)
    ok = np.isfinite(obs) & np.isfinite(X).all(1)
    obs, X = obs[ok], X[ok]
    a = np.abs(X - obs[:, None]).mean(1)
    Xs = np.sort(X, 1)
    m = X.shape[1]
    w = (2 * np.arange(1, m + 1) - m - 1) / (m * m)   # ½E|X − X'| from sorted samples
    return float(np.mean(a - (Xs * w).sum(1)))
