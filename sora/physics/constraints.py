"""Hard physical constraints on served fields (spec §16.2).

- Non-negativity: every served concentration is ≥ 0 (corrections work on log1p, ranges are clipped).
- Species consistency: PM2.5 is part of PM10, so PM2.5 ≤ PM10 everywhere. The two corrections are trained apart
  and can cross where PM10 is mostly fine particles (smoke, winter haze): the PM2.5 median and range are capped
  at the PM10 ones, cell by cell and hour by hour. The PM10 field is left alone (its coarse part is real).
"""
import numpy as np


def consistent_pm(pm25: dict, pm10: dict) -> tuple[dict, float]:
    """(pm25 with median / p05 / p95 capped at pm10's, share of cell-hours whose median was capped)."""
    out = dict(pm25)
    capped = 0.0
    for k in ("median", "p05", "p95"):
        a, b = np.asarray(pm25[k], float), np.asarray(pm10[k], float)
        if k == "median":
            capped = float(np.mean(a > b))
        out[k] = np.minimum(a, b)
    return out, capped
