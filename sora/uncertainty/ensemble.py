"""Joint space-time field samples for paired evaluation (spec §19.2, §31.5).

Samples are drawn from each cell's band (p05, median, p95; a split log-normal, since corrected ranges are lopsided):
a city-wide error plus a local error, each AR(1) in time. A corrected field carries the share and the hour-to-hour
correlations measured on station errors (field.meta.error, from notebooks/02); raw CAMS uses the priors below.
shortcut: a parametric sampler, not a model ensemble or generative sampler (§19, T1).
"""
import numpy as np

from .. import config
from ..exposure.microenv import BUILDING, MODES
from ..mobility.travel_time import SPREAD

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
    med = np.asarray(field["median"], float)
    ratio = lambda a, b: np.log(np.maximum(np.asarray(a, float), 1e-6) / np.maximum(np.asarray(b, float), 1e-6)) / 1.645
    sig_hi = ratio(field["p95"], med)
    sig_lo = ratio(med, field["p05"]) if "p05" in field else sig_hi
    S, (T, ny, nx) = n, med.shape
    err = field["meta"].get("error") or {}
    rho, share = err.get("rho_h", RHO_H), err.get("share_city", SHARE_CITY)
    rng = np.random.default_rng(seed)
    g = _ar1(rng, (S, T), rho)
    loc = _ar1(rng, (S, T, ny, nx), err.get("rho_local", RHO_LOCAL))
    z = np.sqrt(share) * g[:, :, None, None] + np.sqrt(1 - share) * loc
    param = {k: np.exp(PARAM_SIGMA["mode"] * rng.standard_normal(S)) for k in MODES}
    param |= {k: np.exp(PARAM_SIGMA["building"] * rng.standard_normal(S)) for k in BUILDING}
    # how long today's trips take relative to typical (traffic); a longer trip also means more air breathed on the way
    tt = {k: np.exp(SPREAD[k] * rng.standard_normal(S)) for k in MODES}
    for k in MODES:
        param[k] = param[k] * tt[k]
    out = {"C": med[None] * np.exp(np.where(z > 0, sig_hi[None], sig_lo[None]) * z), "param": param, "tt": tt}
    if len(_cache) > 8:
        _cache.clear()
    _cache[key] = out
    return out


def _ar1(rng, shape, rho) -> np.ndarray:
    """Standard-normal series along axis 1 with hour-to-hour correlation rho."""
    x = rng.standard_normal(shape)
    for t in range(1, shape[1]):
        x[:, t] = rho * x[:, t - 1] + np.sqrt(1 - rho ** 2) * x[:, t]
    return x
