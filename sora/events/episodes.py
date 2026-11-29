"""Abnormal episodes and sensor faults from the stations' innovations (spec §30.3; Wave 3).

An innovation is how far a station's reading is from the served forecast there, in units of the forecast's own
spread (log error / σ, σ from the model's calibrated 90% range). Then:

- an **episode**: for MIN_HOURS hours in a row the network's median innovation is beyond ±Z_EPISODE and the
  stations agree (≥ COHERENT share on that side of zero): the whole city is off the forecast (smoke arriving, fireworks,
  an inversion the forecast missed, or rain it didn't see). It becomes an alert, and the forecast ranges are known
  to be too narrow for now.
- a **sensor fault**: one station far from the network (|z − median| > Z_FAULT) for MIN_HOURS hours while its
  neighbours within NEIGHBOR_KM are not: an isolated reading the city doesn't share. It is kept out of the station
  layer (field/recent_bias.py) until it rejoins the others.
"""
import numpy as np

Z_EPISODE = 1.5      # the network's median error beyond this many spreads: ~1% of hours (notebook 10)
COHERENT = 0.75      # ... with this share of stations on the same side
MIN_HOURS = 3
Z_FAULT = 3.0
NEIGHBOR_KM = 5.0
MIN_STATIONS = 5


def sigma(meta: dict | None, default: float = 0.5, pollutant: str | None = None, base: str = "model") -> float:
    """Log-space spread of the served forecast at the stations: measured on the cal months when the meta has it
    (innovation_sigma, per base), else the corrected model's calibrated 90% range, or raw CAMS's prior spread."""
    measured = ((meta or {}).get("innovation_sigma") or {}).get(base)
    if measured:  # the served forecast's real spread at the stations (notebook 10, cal months)
        return float(measured)
    if base == "cams" and pollutant:
        from ..field.forecast import POLLUTANTS
        return float(POLLUTANTS[pollutant][3]) if pollutant in POLLUTANTS else default
    q = (meta or {}).get("conformal") or {}
    return (q["q95"] - q["q05"]) / (2 * 1.645) if "q95" in q and "q05" in q else default


def zscores(log_err: np.ndarray, sig: float) -> np.ndarray:
    return np.asarray(log_err, float) / sig


def _runs(mask: np.ndarray, n: int):
    out, start = [], None
    for i, m in enumerate(np.r_[mask, False]):
        if m and start is None:
            start = i
        elif not m and start is not None:
            if i - start >= n:
                out.append((start, i))
            start = None
    return out


def episodes(Z: np.ndarray) -> list[dict]:
    """Episodes in a (T, S) innovation matrix: [{start, end (exclusive), sign, median_z, share}]."""
    n = np.isfinite(Z).sum(1)
    with np.errstate(invalid="ignore"):
        med = np.nanmedian(np.where(n[:, None] >= MIN_STATIONS, Z, np.nan), 1)
        hi = (Z > 0).sum(1) / np.maximum(n, 1)        # among the stations reporting that hour
        lo = (Z < 0).sum(1) / np.maximum(n, 1)
    out = []
    for sign, mask in ((1, (med > Z_EPISODE) & (hi >= COHERENT)), (-1, (med < -Z_EPISODE) & (lo >= COHERENT))):
        for a, b in _runs(np.nan_to_num(mask, nan=0).astype(bool), MIN_HOURS):
            out.append({"start": a, "end": b, "sign": sign, "median_z": round(float(np.nanmean(med[a:b])), 2),
                        "share": round(float(np.mean((hi if sign > 0 else lo)[a:b])), 2)})
    return sorted(out, key=lambda e: e["start"])


def faults(Z: np.ndarray, D: np.ndarray) -> np.ndarray:
    """(T, S) True where a station is in a fault run: far from the network median for MIN_HOURS hours while its
    neighbours (within NEIGHBOR_KM) stay near it. D: (S, S) km between stations."""
    with np.errstate(invalid="ignore"):
        dev = Z - np.nanmedian(Z, 1, keepdims=True)
    far = np.abs(dev) > Z_FAULT
    near = (D <= NEIGHBOR_KM) & ~np.eye(len(D), dtype=bool)
    out = np.zeros(Z.shape, bool)
    for s in range(Z.shape[1]):
        nb = np.flatnonzero(near[s])
        shared = np.zeros(len(Z), bool)
        if len(nb):  # a neighbour off the same way: a real local event, not this sensor
            shared = np.any((np.abs(dev[:, nb]) > Z_FAULT / 2) & (np.sign(dev[:, nb]) == np.sign(dev[:, [s]])), 1)
        for a, b in _runs(far[:, s] & ~shared, MIN_HOURS):
            out[a:b, s] = True
    return out


def as_events(eps: list[dict], times, pollutant: str = "PM2.5") -> list[dict]:
    """Contract ApiEvent items for live episodes (times: ISO strings of the matrix rows)."""
    out = []
    for e in eps:
        up = e["sign"] > 0
        out.append({"kind": "episode", "title": f"{pollutant} {'well above' if up else 'well below'} the forecast",
                    "body": (f"For {e['end'] - e['start']} hours most stations ({round(100 * e['share'])}%) have read "
                             f"{'higher' if up else 'lower'} than the forecast's range: "
                             f"{'something the forecast missed (smoke, burning, an inversion) is adding pollution; treat today’s ranges as too low.' if up else 'the air is cleaner than forecast (rain or wind the forecast missed).'}"),
                    "start": times[e["start"]], "end": None if e["end"] >= len(times) else times[e["end"]],
                    "severity": "warning" if up else "success", "probability": 0.9})
    return out


def measured_sigma(log_err) -> float:
    """σ from the 90% range of errors (robust to the heavy tails a standard deviation would chase)."""
    q05, q95 = np.nanquantile(np.asarray(log_err, float), [0.05, 0.95])
    return float((q95 - q05) / (2 * 1.645))
