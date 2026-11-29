"""Point-forecast scores shared by every model (spec §37.1). Probabilistic scores live in sora/uncertainty/."""
import numpy as np


def metrics(obs, pred, min_n: int = 50) -> dict:
    """{n, mae, rmse, bias, corr} on pairs where both are finite (just {n} when there are too few)."""
    obs, pred = np.asarray(obs, float).ravel(), np.asarray(pred, float).ravel()
    ok = np.isfinite(obs) & np.isfinite(pred)
    o, p = obs[ok], pred[ok]
    if len(o) < min_n:
        return {"n": int(len(o))}
    return {"n": int(len(o)), "mae": round(float(np.abs(p - o).mean()), 3),
            "rmse": round(float(np.sqrt(((p - o) ** 2).mean())), 3), "bias": round(float((p - o).mean()), 3),
            "corr": round(float(np.corrcoef(o, p)[0, 1]), 3)}


def gain(model: dict, ref: dict) -> float | None:
    """Fractional MAE improvement of `model` over `ref` (positive = better)."""
    return round(1 - model["mae"] / ref["mae"], 3) if "mae" in model and "mae" in ref else None


def skill_table(obs, preds: dict, ref: str) -> dict:
    """{model: metrics + gain vs ref} for one set of targets and several models' predictions."""
    rows = {k: metrics(obs, v) for k, v in preds.items()}
    for k, r in rows.items():
        r["gain_vs_" + ref] = gain(r, rows[ref]) if ref in rows else None
    return rows
