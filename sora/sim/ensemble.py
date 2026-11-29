"""R-LINE scenario ensemble (spec §11.8, §17.4; Wave 2): near-road concentrations for every combination of wind
direction, wind speed and day/night stability, at any receptors. Used for

- hourly road contributions at stations (look up the hour's weather in the table, × the traffic profile), the
  street layer's test against measurements (notebook 08), and
- training data for the street-network GNN (gnn/street_gnn.py), which learns to reproduce these fields.
"""
import numpy as np

from . import rline

DIRS = np.arange(0, 360, 15.0)
SPEEDS = np.array([0.5, 1.0, 2.0, 4.0, 7.0])
PERIODS = {"day": 12.0, "night": 23.0}  # an IST hour standing for each


def scenarios():
    """[(dir_to_deg, speed, period, class)] for the whole table."""
    return [(d, u, per, rline.stability(u, h)) for d in DIRS for u in SPEEDS for per, h in PERIODS.items()]


def table(roads: rline.Roads, rec_xy: np.ndarray, log=None) -> np.ndarray:
    """(len(DIRS), len(SPEEDS), 2, R) relative concentration at receptors, traffic profile = 1."""
    near = roads.neighbours(rec_xy)
    out = np.zeros((len(DIRS), len(SPEEDS), 2, len(rec_xy)))
    for i, d in enumerate(DIRS):
        for j, u in enumerate(SPEEDS):
            for k, h in enumerate(PERIODS.values()):
                out[i, j, k] = rline.concentrations(roads, rec_xy, d, u, rline.stability(u, h), near)
        if log:
            log(f"direction {d:.0f}° done")
    return out


def hourly(tab: np.ndarray, wind_to_deg, wind_ms, ist_hour) -> np.ndarray:
    """(T, R) road contribution for each hour's weather: direction interpolated around the circle, speed on a log
    scale (clamped to the table), day or night stability, × the traffic profile."""
    wd, ws, hr = (np.asarray(x, float) for x in (wind_to_deg, wind_ms, ist_hour))
    valid = np.isfinite(wd) & np.isfinite(ws)
    wd, ws = np.where(valid, wd, 0.0), np.where(valid, ws, 1.0)  # placeholders; those hours come out NaN
    step = DIRS[1] - DIRS[0]
    f = (wd % 360) / step
    i0 = np.floor(f).astype(int) % len(DIRS)
    i1, a = (i0 + 1) % len(DIRS), f - np.floor(f)
    ls = np.log(np.clip(ws, SPEEDS[0], SPEEDS[-1]))
    g = np.interp(ls, np.log(SPEEDS), np.arange(len(SPEEDS)))
    j0 = np.minimum(np.floor(g).astype(int), len(SPEEDS) - 2)
    b = g - j0
    k = np.where((hr >= 7) & (hr < 18), 0, 1)
    v = lambda i, j: tab[i, j, k]
    out = ((1 - a) * (1 - b))[:, None] * v(i0, j0) + ((1 - a) * b)[:, None] * v(i0, j0 + 1) \
        + (a * (1 - b))[:, None] * v(i1, j0) + (a * b)[:, None] * v(i1, j0 + 1)
    out = np.where(valid[:, None], out, np.nan)
    return out * rline.TRAFFIC[np.clip(hr.astype(int), 0, 23)][:, None]


def station_test(obs: np.ndarray, served: np.ndarray, road: np.ndarray, fit_mask, test_mask, folds: int = 5, seed: int = 0) -> dict:
    """Does adding β × (road contribution − the network's mean road contribution that hour) to the served forecast
    help at stations the fit never saw? obs, served, road: (T, S); β ≥ 0 by least squares on the fit hours of the
    other stations; scored on the test hours. The network-mean is removed because the city-scale correction already
    carries the average station's road share."""
    S = obs.shape[1]
    dev = road - np.nanmean(road, 1, keepdims=True)
    resid = obs - served
    groups = np.array_split(np.random.default_rng(seed).permutation(S), folds)
    pred = np.full_like(served, np.nan)
    betas = []
    for held in groups:
        tr = np.setdiff1d(np.arange(S), held)
        x, y = dev[fit_mask][:, tr].ravel(), resid[fit_mask][:, tr].ravel()
        ok = np.isfinite(x) & np.isfinite(y)
        beta = max(0.0, float(np.sum(x[ok] * y[ok]) / max(np.sum(x[ok] ** 2), 1e-12)))
        betas.append(beta)
        pred[:, held] = served[:, held] + beta * np.nan_to_num(dev[:, held])
    t = test_mask[:, None] & np.isfinite(obs) & np.isfinite(served)
    none = float(np.mean(np.abs(served[t] - obs[t])))
    withr = float(np.mean(np.abs(np.clip(pred[t], 0, None) - obs[t])))
    x, y = dev[fit_mask].ravel(), resid[fit_mask].ravel()
    ok = np.isfinite(x) & np.isfinite(y)
    return {"beta_by_fold": [round(b, 4) for b in betas], "corr_fit_hours": round(float(np.corrcoef(x[ok], y[ok])[0, 1]), 4),
            "test_mae_unseen": {"none": round(none, 3), "rline": round(withr, 3)}, "gain": round(1 - withr / none, 4)}
