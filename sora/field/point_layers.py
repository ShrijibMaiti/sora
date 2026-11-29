"""Point-level layers for the planner's doses (not the ~4 km map grid, which would blur them):

- street layer (field/lur.py): how much heavy traffic surrounds the exact place or road segment;
- station layer (field/recent_bias.py, local part): each nearby station's own recent error beyond the network's,
  spread over a short distance and fading with lead time. Backtested on Aug–Nov 2026: at stations it cut NO₂ error
  ~24% one hour ahead; between stations it adds nothing, so it is tuned to act within ~1–2 km of a station.

Both multiply the outdoor concentration at the point; each is used only where its backtest passed.
"""
import numpy as np
import pandas as pd

from . import lur, recent_bias

KM_PER_DEG = 111.32


class PointLayer:
    def __init__(self, city: str, pollutant: str, base: str, meta: dict | None, t0: float, now: float):
        self.city, self.pollutant, self.t0 = city, pollutant, t0
        self.lur = lur.load(city).get(pollutant)
        self.local = recent_bias.local_state(city, pollutant, base, meta, now)
        self._lur_cache: dict = {}

    def __bool__(self):
        return bool(self.lur) or self.local is not None

    def _street(self, lat, lon):
        keys = list(zip(np.round(lat, 4).tolist(), np.round(lon, 4).tolist()))
        todo = sorted({k for k in keys if k not in self._lur_cache})
        if todo:
            a = np.array(todo)
            vals = lur.multipliers(self.city, self.pollutant, a[:, 0], a[:, 1])
            self._lur_cache.update(zip(todo, vals.tolist()))
        return np.array([self._lur_cache[k] for k in keys])

    def _stations(self, h, lat, lon):
        s = self.local
        cos = np.cos(np.radians(np.mean(s["lat"])))
        dx = (lon[:, None] - s["lon"][None, :]) * KM_PER_DEG * cos
        dy = (lat[:, None] - s["lat"][None, :]) * KM_PER_DEG
        W = np.exp(-(dx ** 2 + dy ** 2) / (2 * s["length_km"] ** 2))
        est = (W @ s["anomaly"]) / (W.sum(1) + s["shrink"])
        lead = np.clip((self.t0 + h * 3600 - s["hour"]) / 3600, 0, None)
        return np.exp(np.clip(est * s["rho"] ** lead, -recent_bias.CAP, recent_bias.CAP))

    def __call__(self, h, lat, lon) -> np.ndarray:
        h, lat, lon = (np.atleast_1d(np.asarray(x, float)) for x in (h, lat, lon))
        h, lat, lon = np.broadcast_arrays(h, lat, lon)
        f = np.ones(lat.shape)
        if self.lur:
            f = f * self._street(lat.ravel(), lon.ravel()).reshape(lat.shape)
        if self.local is not None:
            f = f * self._stations(h.ravel(), lat.ravel(), lon.ravel()).reshape(lat.shape)
        return f


def for_ctx(city, pollutant, served: dict, trained: dict, t0: float) -> PointLayer | None:
    """The layer for a planning context: base = the corrected model if it is being served, else raw CAMS."""
    base = "model" if pollutant in served else "cams"
    meta = (trained.get(pollutant) or (None, None))[1]
    layer = PointLayer(city, pollutant, base, meta, t0, pd.Timestamp.now(tz="UTC").timestamp())
    return layer if layer else None
