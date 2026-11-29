"""B2, standard ML with weather (spec §35.1): one gradient-boosted model per pollutant for every lead and station,
from the station's recent readings, the CAMS forecast for the target hour, the target weather and the lead.
Unlike Sora's correction it uses the station's own history, so it only works where there is a station."""
import numpy as np

from ..eval.panel import LEADS, Panel, obs_lags, target_covariates, targets


def _rows(panel, issues, lead):
    lags = obs_lags(panel, issues)
    cov = target_covariates(panel, issues, lead)
    n, S = lags.shape[:2]
    loc = np.stack([np.broadcast_to(panel.lat, (n, S)), np.broadcast_to(panel.lon, (n, S))], -1)
    return np.concatenate([lags, cov, loc], -1).reshape(n * S, -1)


class TreeForecaster:
    name = "XGBoost with station history (B2)"

    def __init__(self, every: int = 6, device: str = "cpu", trees: int = 1500):
        self.every, self.device, self.trees = every, device, trees

    def fit(self, panel: Panel, train_times, es_times=None):
        import xgboost as xgb
        def stack(times):
            issues = np.flatnonzero(np.asarray(times))[:: self.every]
            issues = issues[(issues > 40) & (issues < panel.T - max(LEADS) - 1)]
            X = np.concatenate([_rows(panel, issues, L) for L in LEADS])
            y = np.concatenate([np.log1p(np.clip(targets(panel, issues, L), 0, None)).ravel() for L in LEADS])
            ok = np.isfinite(y)
            return X[ok], y[ok]
        X, y = stack(train_times)
        self.model = xgb.XGBRegressor(n_estimators=self.trees, learning_rate=0.05, max_depth=8, min_child_weight=50,
                                      subsample=0.8, colsample_bytree=0.8, tree_method="hist", device=self.device,
                                      early_stopping_rounds=100 if es_times is not None else None)
        if es_times is not None:
            Xe, ye = stack(es_times)
            self.model.fit(X, y, eval_set=[(Xe, ye)], verbose=False)
        else:
            self.model.fit(X, y, verbose=False)
        return self

    def predict(self, panel: Panel, issues):
        out = np.empty((len(issues), len(LEADS), panel.S), np.float32)
        for j, L in enumerate(LEADS):
            out[:, j] = self.model.predict(_rows(panel, issues, L)).reshape(len(issues), panel.S)
        return np.expm1(out)
