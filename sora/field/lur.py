"""Street-level layer: land-use regression on the correction's residuals at unseen stations (spec §15.2, notebook 03).

The corrected forecast is a ~4 km grid. What it can't know about a place is how much heavy traffic surrounds it.
Fit: for each station, the typical log error of the model trained WITHOUT that station (leave-stations-out), against
the main-road features around it (representation/street.py), by ridge regression. Scored leave-one-station-out:
each station's offset is predicted by a fit that never saw it, then applied to its hourly forecasts on the test
months. Applied (only where that helped) to every place and road segment the planner scores, relative to the
average station's surroundings, features clipped to the range the stations cover, factor capped at ½–2×.
"""
import json
import logging
from functools import lru_cache

import numpy as np

from ..representation import street
from . import correction

log = logging.getLogger("sora.lur")
CAP = np.log(2)
GATE = 0.02  # ≥2% lower hourly error at unseen stations on the test months


def fit_ridge(F: np.ndarray, y: np.ndarray, alpha: float) -> tuple[np.ndarray, float]:
    """Ridge on standardised features; returns (coef per standardised feature, intercept)."""
    Z = np.c_[np.ones(len(F)), F]
    P = np.eye(Z.shape[1]) * alpha
    P[0, 0] = 0
    beta = np.linalg.solve(Z.T @ Z + P, Z.T @ y)
    return beta[1:], float(beta[0])


def loo(F, y, alpha) -> np.ndarray:
    """Leave-one-station-out predictions of the offsets (without intercept: what the application uses)."""
    out = np.empty(len(y))
    for i in range(len(y)):
        keep = np.arange(len(y)) != i
        mu, sd = F[keep].mean(0), F[keep].std(0) + 1e-9
        coef, _ = fit_ridge((F[keep] - mu) / sd, y[keep], alpha)
        out[i] = float(np.clip(((np.clip(F[i], F[keep].min(0), F[keep].max(0)) - mu) / sd) @ coef, -CAP, CAP))
    return out


def train(offsets: dict, F: np.ndarray, stations: list, alphas=(0.3, 1, 3, 10, 30), names=street.FEATURES) -> dict:
    """offsets: {station: typical log error at that station when unseen}; F: (n, k) features for `stations`."""
    y = np.array([offsets[s] for s in stations])
    y = y - y.mean()  # the overall level is the model's (and the recent-bias step's) job; LUR is the spatial part
    scores = {a: float(np.mean((loo(F, y, a) - y) ** 2)) for a in alphas}
    alpha = min(scores, key=scores.get)
    pred = loo(F, y, alpha)
    mu, sd = F.mean(0), F.std(0) + 1e-9
    coef, _ = fit_ridge((F - mu) / sd, y, alpha)
    r2 = 1 - np.mean((pred - y) ** 2) / np.mean(y ** 2)
    return {"features": list(names), "alpha": alpha, "mean": mu.round(6).tolist(), "scale": sd.round(6).tolist(),
            "coef": coef.round(6).tolist(), "lo": F.min(0).round(6).tolist(), "hi": F.max(0).round(6).tolist(),
            "cv_r2": round(float(r2), 3), "stations": len(y), "loo_offsets": dict(zip(stations, pred.round(4).tolist()))}


def run(df, city: str, p: str, meta: dict, streets, device: str = "cpu", folds: int = 5, seed: int = 0, extra=None) -> dict:
    """Notebook 03, one pollutant: out-of-fold (by station) model predictions → each station's typical log error →
    ridge on its surroundings → scored on the test months at stations the fit never saw.

    extra: optional DataFrame (index station) of more features (notebook 08's retry: land cover, buildings, R-LINE);
    such entries are reports only: serving reads the road features alone (load() skips the others)."""
    import pandas as pd
    from . import train_correction as tc
    df = df[df[f"cams_{p}"] >= 0].reset_index(drop=True)
    X = correction.features(df)[meta["features"]]
    y = (np.log1p(df[f"obs_{p}"]) - np.log1p(df[f"cams_{p}"])).to_numpy()
    w = tc.weights(df)
    have = np.isfinite(y)
    stations = np.array(sorted(df.station.unique()))
    groups = np.array_split(np.random.default_rng(seed).permutation(stations), folds)
    corr = np.full(len(df), np.nan)
    for held in groups:
        out = df.station.isin(held).to_numpy()
        m = tc._regressor(meta["n_trees"], device, early=False).fit(X[have & ~out], y[have & ~out], sample_weight=w[have & ~out])
        corr[out] = m.predict(X[out])
    pred = np.expm1(np.log1p(df[f"cams_{p}"].to_numpy()) + corr)
    obs = df[f"obs_{p}"].to_numpy()
    resid = pd.Series(np.log1p(obs) - np.log1p(pred)).groupby(df.station.to_numpy()).median().dropna()
    coords = df.groupby("station")[["lat", "lon"]].first().loc[resid.index]
    F = streets.features(coords.lat.to_numpy(), coords.lon.to_numpy())
    names = list(street.FEATURES)
    if extra is not None:
        F = np.c_[F, extra.reindex(coords.index).to_numpy(float)]
        names += list(extra.columns)
    entry = train(resid.to_dict(), F, list(resid.index), names=names)
    test = tc.part(df, "test", tc.splits_for(df)) & np.isfinite(obs) & np.isfinite(pred)
    off = df.station.map(entry["loo_offsets"]).fillna(0).to_numpy()
    none, with_lur = float(np.mean(np.abs(pred[test] - obs[test]))), float(np.mean(np.abs(pred[test] * np.exp(off[test]) - obs[test])))
    gain = 1 - with_lur / none
    entry |= {"test_mae_unseen_stations": {"none": round(none, 3), "lur": round(with_lur, 3)}, "gain": round(gain, 3),
              "use": bool(gain >= GATE and entry["cv_r2"] > 0)}
    return entry


def factor(entry: dict, F: np.ndarray) -> np.ndarray:
    """Multiplier per row of features F (n, 4)."""
    Fc = np.clip(F, entry["lo"], entry["hi"])
    z = (Fc - np.asarray(entry["mean"])) / np.asarray(entry["scale"])
    return np.exp(np.clip(z @ np.asarray(entry["coef"]), -CAP, CAP))


@lru_cache(maxsize=8)
def load(city: str) -> dict:
    """{pollutant: entry} for pollutants whose street layer passed its gate; {} if none."""
    data = street.load_lur(correction.MODELS / city / "lur.json") or {}
    return {p: e for p, e in data.get("pollutants", {}).items() if e.get("use") and e.get("features") == list(street.FEATURES)}


def multipliers(city: str, pollutant: str, lat, lon) -> np.ndarray | None:
    """Street-layer factor at points (None when there's no usable layer for this city and pollutant)."""
    entry = load(city).get(pollutant)
    if not entry:
        return None
    return factor(entry, street.get(city).features(lat, lon))


def save(path, city: str, entries: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"city": city, "pollutants": entries}, indent=1), encoding="utf-8")
