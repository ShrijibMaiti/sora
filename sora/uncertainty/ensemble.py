"""Joint space-time field samples for paired evaluation (spec §19.2, §31.5).

Samples are drawn from each cell's band (p05, median, p95; a split log-normal, since corrected ranges are lopsided):
a city-wide error plus a local error, each AR(1) in time; where a length scale was measured, nearby cells' local
errors are correlated (gp_sampler.py). A corrected field carries the share and the hour-to-hour
correlations measured on station errors (field.meta.error, from notebooks/02); raw CAMS uses the priors below.
shortcut: a parametric sampler, not a model ensemble or generative sampler (§19, T1).
"""
import numpy as np

from .. import config
from ..exposure.microenv import BUILDING, MODES
from ..mobility.travel_time import SPREAD
from . import gp_sampler

RHO_H = 0.95  # hour-to-hour correlation of the city-wide error
RHO_LOCAL = 0.9  # ... and of each place's own error (station errors lose their memory faster than the city's)
SHARE_CITY = 0.7
PARAM_SIGMA = {"mode": 0.15, "building": 0.2}  # log-sd of microenvironment factors (spec §21.4 priors are ranges)

_cache: dict[tuple, dict] = {}


def get(field: dict, n: int = config.N_SAMPLES, seed: int = 0) -> dict:
    """{"C": (S, T, ny, nx) concentration samples, "param": {category: (S,) multiplier}} for one field build.

    Fixed seed: every option in every request is scored on the same samples (common random numbers).
    """
    key = (field["city"], field.get("pollutant", "pm25"), field["meta"]["built_at"], n, seed)
    if key in _cache:
        return _cache[key]
    out = assemble(field, draw(field, n, seed))
    if len(_cache) > 8:
        _cache.clear()
    _cache[key] = out
    return out


def draw(field: dict, n: int, seed: int) -> dict:
    """The independent random parts of a sample set (Sobol analysis swaps them between sets, uncertainty/sobol.py):
    city-wide air error, local air error, travel-mode and building factors, travel-time spread."""
    T, ny, nx = np.shape(field["median"])
    err = field["meta"].get("error") or {}
    rng = np.random.default_rng(seed)
    g = _ar1(rng, (n, T), err.get("rho_h", RHO_H))
    cells = _cells(field)
    if err.get("length_km") and cells is not None:  # nearby places' local errors move together (gp_sampler.py)
        Lc = gp_sampler.factor(*cells, err["length_km"], err.get("nugget", 0.0))
        loc = gp_sampler.local_noise(rng, n, T, Lc, err.get("rho_local", RHO_LOCAL), (ny, nx))
    else:
        loc = _ar1(rng, (n, T, ny, nx), err.get("rho_local", RHO_LOCAL))
    return {"city": g, "local": loc,
            "mode": {k: np.exp(PARAM_SIGMA["mode"] * rng.standard_normal(n)) for k in MODES},
            "building": {k: np.exp(PARAM_SIGMA["building"] * rng.standard_normal(n)) for k in BUILDING},
            # how long today's trips take relative to typical (traffic); longer trips also mean more air breathed
            "tt": {k: np.exp(SPREAD[k] * rng.standard_normal(n)) for k in MODES}}


def assemble(field: dict, parts: dict) -> dict:
    med = np.asarray(field["median"], float)
    ratio = lambda a, b: np.log(np.maximum(np.asarray(a, float), 1e-6) / np.maximum(np.asarray(b, float), 1e-6)) / 1.645
    sig_hi = ratio(field["p95"], med)
    sig_lo = ratio(med, field["p05"]) if "p05" in field else sig_hi
    share = (field["meta"].get("error") or {}).get("share_city", SHARE_CITY)
    z = np.sqrt(share) * parts["city"][:, :, None, None] + np.sqrt(1 - share) * parts["local"]
    tt = parts["tt"]
    param = {k: parts["mode"][k] * tt[k] for k in MODES} | dict(parts["building"])
    return {"C": med[None] * np.exp(np.where(z > 0, sig_hi[None], sig_lo[None]) * z), "param": param, "tt": tt}


def _cells(field: dict):
    """(lat, lon) of every cell, flattened: given for pseudo-fields (calibration study), else the grid's axes."""
    if "cells" in field:
        return field["cells"]
    if "lats" in field and "lons" in field:
        LA, LO = np.meshgrid(np.asarray(field["lats"], float), np.asarray(field["lons"], float), indexing="ij")
        return LA.ravel(), LO.ravel()
    return None


def _ar1(rng, shape, rho) -> np.ndarray:
    """Standard-normal series along axis 1 with hour-to-hour correlation rho."""
    x = rng.standard_normal(shape)
    for t in range(1, shape[1]):
        x[:, t] = rho * x[:, t - 1] + np.sqrt(1 - rho ** 2) * x[:, t]
    return x
