"""Station forecast benchmark (spec §35.1, §36): every baseline and Sora as served, one task, one table.

Sora is rebuilt at the stations exactly as the live app layers it: the correction model (trained only on data before
the calibration months, so the test months are out of sample) × the network bias × the station layer, both from
readings LAG_H old and fading with lead time, with the settings saved in the model's meta. Its variants with layers
switched off are the field-layer ablations.
"""
import numpy as np
import pandas as pd

from ..field import correction
from ..field import train_correction as tc
from .metrics import metrics
from .panel import LAG_H, LEADS, Panel, issue_positions, targets
from .splits import in_split, splits_for

STALE_H = 24


def _ewm(M: np.ndarray, half_life: float) -> np.ndarray:
    return pd.DataFrame(M).ewm(alpha=1 - 0.5 ** (1 / half_life), ignore_na=True).mean().to_numpy()


def city_term(R: np.ndarray, half_life: float) -> np.ndarray:
    """(T, S) EWMA of the network's mean log error at the OTHER stations (what a place without a station learns)."""
    S_, N = np.nansum(R, 1, keepdims=True), np.isfinite(R).sum(1, keepdims=True)
    with np.errstate(invalid="ignore", divide="ignore"):
        others = np.where(np.isfinite(R), (S_ - np.nan_to_num(R)) / (N - 1), S_ / N)
    return _ewm(np.where(np.isfinite(others), others, np.nan), half_life)


def local_term(R: np.ndarray, lat, lon, prm: dict) -> np.ndarray:
    """(T, S) each station's own recent error beyond the network's, spread with the kernel (own station included:
    these are the values at the stations themselves)."""
    E = _ewm(R, prm["half_life_h"])
    seen = pd.DataFrame(np.isfinite(R).astype(float)).replace(0, np.nan).ffill(limit=STALE_H).notna().to_numpy()
    E = np.where(seen, E, np.nan)
    A = E - np.nanmean(E, 1, keepdims=True)
    D = tc.km_matrix(lat, lon)
    W = np.exp(-(D ** 2) / (2 * prm["length_km"] ** 2))
    M = np.isfinite(A).astype(float)
    return (np.nan_to_num(A) @ W.T) / (M @ W.T + prm["shrink"])


def correction_matrix(df: pd.DataFrame, panel: Panel, sp: dict, device: str = "cpu") -> np.ndarray:
    """(T, S) the correction model's predictions, from a model trained on train (early-stopped on es) only."""
    p = panel.pollutant
    d = df[df[f"cams_{p}"] >= 0].reset_index(drop=True)
    X = correction.features(d)
    y = (np.log1p(d[f"obs_{p}"]) - np.log1p(d[f"cams_{p}"])).to_numpy()
    have = np.isfinite(y)
    tr, es = tc.part(d, "train", sp) & have, tc.part(d, "es", sp) & have
    m = tc._regressor(tc.MAX_TREES, device).fit(X[tr], y[tr], sample_weight=tc.weights(d)[tr], eval_set=[(X[es], y[es])], verbose=False)
    pred = np.expm1(np.log1p(d[f"cams_{p}"].to_numpy()) + m.predict(X))
    s = pd.Series(pred, index=pd.MultiIndex.from_arrays([d.time, d.station]))
    s = s[~s.index.duplicated(keep="last")]
    return s.unstack().reindex(index=panel.times, columns=panel.stations).to_numpy(np.float32)


class Layered:
    """Predictions from a base matrix with optional network-bias and station-layer terms, as served."""

    def __init__(self, name, panel: Panel, base: np.ndarray, city: dict | None, local: dict | None):
        self.name, self.base = name, base
        R = panel.log_obs() - np.log1p(np.clip(base, 0, None))
        self.C = city_term(R, city["half_life_h"]) if city else None
        self.cr = city["rho"] if city else None
        self.A = local_term(R, panel.lat, panel.lon, local) if local else None
        self.lr = local["rho"] if local else None

    def predict_lead(self, panel: Panel, issues, L: int) -> np.ndarray:
        """(n, S) prediction for target hour issue + L (any lead)."""
        issues = np.asarray(issues)
        known, tgt = np.clip(issues - LAG_H, 0, None), np.clip(issues + L, 0, panel.T - 1)
        z = np.zeros((len(issues), panel.S))
        if self.C is not None:
            z += np.nan_to_num(self.C[known]) * self.cr ** (L + LAG_H)
        if self.A is not None:
            z += np.nan_to_num(self.A[known]) * self.lr ** (L + LAG_H)
        return np.expm1(np.log1p(np.clip(self.base[tgt], 0, None)) + z).astype(np.float32)

    def predict(self, panel: Panel, issues):
        return np.stack([self.predict_lead(panel, issues, L) for L in LEADS], 1)


def sora_variants(df, panel: Panel, meta: dict, sp: dict, device="cpu") -> list:
    """The served product and its ablations at the stations."""
    rb, lb = meta.get("recent_bias") or {}, meta.get("local_bias") or {}
    use = lambda d, k: d.get(k) if (d.get(k) or {}).get("use") else None
    cams = np.where(np.isfinite(panel.cams), panel.cams, np.nan)
    corr = correction_matrix(df, panel, sp, device)
    return [
        Layered("raw CAMS (B6)", panel, cams, None, None),
        Layered("CAMS + network bias + station layer", panel, cams, use(rb, "cams"), use(lb, "cams")),
        Layered("Sora: correction only", panel, corr, None, None),
        Layered("Sora: correction + network bias", panel, corr, use(rb, "model"), None),
        Layered("Sora as served (correction + network bias + station layer)", panel, corr, use(rb, "model"), use(lb, "model")),
    ]


def lead_matrix(model, panel: Panel, L: int = 1) -> np.ndarray:
    """(T, S) the model's forecast for every hour, issued L hours before it (NaN for the first L hours)."""
    out = np.full((panel.T, panel.S), np.nan, np.float32)
    out[L:] = model.predict_lead(panel, np.arange(panel.T - L), L)
    return out


def score(models, panel: Panel, test_times) -> dict:
    """{lead: {model: metrics}} on test issues (all hours whose targets exist), plus the issue count."""
    issues = issue_positions(panel, test_times)
    truth = np.stack([targets(panel, issues, L) for L in LEADS], 1)
    table = {}
    for m in models:
        pred = m.predict(panel, issues)
        for j, L in enumerate(LEADS):
            ok = np.isfinite(truth[:, j]) & np.isfinite(pred[:, j])
            table.setdefault(f"{L}h", {})[m.name] = metrics(truth[:, j][ok], pred[:, j][ok])
    return table


def split_times(panel: Panel, df) -> tuple[dict, dict]:
    sp = splits_for(df)
    return sp, {k: in_split(panel.times, k, sp) for k in ("train", "es", "cal", "test")}
