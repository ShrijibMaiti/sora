"""B1, classical time series per station (spec §35.1): a seasonal autoregression on log readings, fitted directly
for each lead (one linear model per station and lead: the newest readings at several lags plus the target's hour
of day). shortcut: direct AR rather than a full ARIMA state-space fit, which would need refitting at every hourly
issue; for these horizons the direct form is the standard, comparable choice."""
import numpy as np

from ..eval.panel import LEADS, Panel, hour_of, last_reading, obs_lags, targets


def _design(panel, issues, lead, lags):
    h = hour_of(panel, np.clip(np.asarray(issues) + lead, 0, panel.T - 1))
    n, S, K = lags.shape
    hs, hc = np.sin(2 * np.pi * h / 24), np.cos(2 * np.pi * h / 24)
    return np.concatenate([np.ones((n, S, 1)), lags, np.repeat(hs[:, None, None], S, 1), np.repeat(hc[:, None, None], S, 1)], -1)


class SeasonalAR:
    name = "seasonal AR (B1)"

    def __init__(self, every: int = 3, ridge: float = 1.0):
        self.every, self.ridge = every, ridge

    def fit(self, panel: Panel, train_times):
        issues = np.flatnonzero(np.asarray(train_times))[:: self.every]
        issues = issues[(issues > 40) & (issues < panel.T - max(LEADS) - 1)]
        lags = obs_lags(panel, issues)
        self.coef = np.zeros((len(LEADS), panel.S, lags.shape[-1] + 3))
        self.mean = np.nanmean(panel.log_obs()[np.asarray(train_times)], 0)
        for j, L in enumerate(LEADS):
            X = _design(panel, issues, L, lags)
            y = np.log1p(np.clip(targets(panel, issues, L), 0, None))
            for s in range(panel.S):
                ok = np.isfinite(X[:, s]).all(1) & np.isfinite(y[:, s])
                if ok.sum() < 50:
                    self.coef[j, s, 0] = self.mean[s] if np.isfinite(self.mean[s]) else 0
                    continue
                A, b = X[ok, s], y[ok, s]
                P = self.ridge * np.eye(A.shape[1])
                P[0, 0] = 0
                self.coef[j, s] = np.linalg.solve(A.T @ A + P, A.T @ b)
        return self

    def predict(self, panel: Panel, issues):
        lags = obs_lags(panel, issues)
        last = last_reading(panel, issues)
        fill = np.where(np.isfinite(last), last, self.mean[None, :])  # a missing lag takes the newest reading
        lags = np.where(np.isfinite(lags), lags, fill[..., None])
        out = np.empty((len(issues), len(LEADS), panel.S), np.float32)
        for j, L in enumerate(LEADS):
            X = np.nan_to_num(_design(panel, issues, L, lags))
            out[:, j] = (X * self.coef[j][None]).sum(-1)
        return np.expm1(out)
