"""Where a dose's uncertainty comes from (spec §19.5): Sobol variance decomposition over the sampler's independent
parts (uncertainty/ensemble.py draw): the air forecast's city-wide error, its local error, the travel-mode
factors, the building factors and the travel-time spread.

Estimators: Saltelli (2010) first-order and Jansen total-effect indices from two independent sample sets A, B and,
per source, A with that source taken from B. Shares are the total effects normalised to sum to one: "how much of
the spread would go if we knew this source exactly", the value-of-information reading of §31.6.
"""
import numpy as np

from . import ensemble

SOURCES = {"air forecast, city-wide": "city", "air forecast, local": "local", "travel-mode factors": "mode",
           "buildings": "building", "travel time": "tt"}
N = 512


def indices(field: dict, f, n: int = N, seed: int = 101) -> dict:
    """{source: {"first", "total", "share"}} for f(samples) → (n,) dose; samples as ensemble.get returns them."""
    A, B = ensemble.draw(field, n, seed), ensemble.draw(field, n, seed + 1)
    fA, fB = f(ensemble.assemble(field, A)), f(ensemble.assemble(field, B))
    var = float(np.var(np.r_[fA, fB]))
    out = {}
    for name, key in SOURCES.items():
        fAB = f(ensemble.assemble(field, {**A, key: B[key]}))
        first = float(np.mean(fB * (fAB - fA)) / var) if var > 0 else 0.0
        total = float(np.mean((fA - fAB) ** 2) / (2 * var)) if var > 0 else 0.0
        out[name] = {"first": round(first, 3), "total": round(total, 3)}
    s = sum(max(v["total"], 0) for v in out.values()) or 1.0
    for v in out.values():
        v["share"] = round(max(v["total"], 0) / s, 3)
    return out


def shares(field: dict, f, n: int = N, seed: int = 101) -> list[dict]:
    """[{"source", "share"}] largest first (what the plan response carries)."""
    ix = indices(field, f, n, seed)
    return sorted(({"source": k, "share": v["share"]} for k, v in ix.items()), key=lambda r: -r["share"])
