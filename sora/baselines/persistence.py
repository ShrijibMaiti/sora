"""B0 baselines (spec §35.1): persistence (the newest reading carries on) and climatology (the station's usual level
for that hour and month). Predictions are (n_issues, len(LEADS), S) in the pollutant's unit."""
import numpy as np
import pandas as pd

from ..eval.panel import LEADS, Panel, hour_of, last_reading


class Persistence:
    name = "persistence"

    def fit(self, panel: Panel, train_times):
        return self

    def predict(self, panel: Panel, issues):
        last = np.expm1(last_reading(panel, issues))
        return np.repeat(last[:, None, :], len(LEADS), 1)


class Climatology:
    name = "climatology"

    def fit(self, panel: Panel, train_times):
        m = np.asarray(train_times)
        lo = panel.log_obs()[m]
        h = hour_of(panel, np.flatnonzero(m)).astype(int)
        mon = panel.times[m].month.to_numpy()
        df = pd.DataFrame(lo).assign(h=h, mon=mon)
        self.table = df.groupby(["mon", "h"]).mean()           # (month, hour) × station mean log reading
        self.fallback = np.nanmean(lo, 0)
        return self

    def predict(self, panel: Panel, issues):
        out = np.empty((len(issues), len(LEADS), panel.S), np.float32)
        for j, L in enumerate(LEADS):
            tgt = np.clip(np.asarray(issues) + L, 0, panel.T - 1)
            key = pd.MultiIndex.from_arrays([panel.times[tgt].month, hour_of(panel, tgt).astype(int)])
            v = self.table.reindex(key).to_numpy(np.float32)
            out[:, j] = np.where(np.isfinite(v), v, self.fallback)
        return np.expm1(out)
