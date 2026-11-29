"""Split-conformal ranges (spec §19.6): quantiles of held-out log errors become the forecast's 90% range."""
import numpy as np

LEVELS = (0.05, 0.95)


def quantiles(log_resid, levels=LEVELS) -> tuple[float, float]:
    """(q05, q95) of held-out log errors log1p(obs) − log1p(pred); the range is pred·e^q05 … pred·e^q95."""
    r = np.asarray(log_resid, float)
    r = r[np.isfinite(r)]
    return tuple(float(np.quantile(r, q)) for q in levels) if len(r) else (np.nan, np.nan)


def by_group(log_resid, groups, levels=LEVELS) -> dict:
    """Mondrian conformal: one (q05, q95) per group (e.g. per lead)."""
    log_resid, groups = np.asarray(log_resid, float), np.asarray(groups)
    return {g: quantiles(log_resid[groups == g], levels) for g in np.unique(groups)}


def band(pred, q) -> tuple[np.ndarray, np.ndarray]:
    """Lower and upper ends of the range around predictions (concentration units)."""
    lp = np.log1p(np.clip(pred, 0, None))
    return np.expm1(lp + q[0]), np.expm1(lp + q[1])
