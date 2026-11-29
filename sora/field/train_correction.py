"""Training and evaluation of the CAMS correction (notebooks/02_field_correction; runs on Colab, needs xgboost).

Time split, never shuffled (spec §34.6), counted back from the newest data so every retrain is judged on the most
recent behaviour of CAMS (which changes: its Delhi PM2.5 bias shrank sharply from 2025 to 2026):
  test   the last TEST_DAYS          reported metrics and the quality gate
  cal    the CAL_DAYS before that    conformal ranges and error correlations
  es     the ES_DAYS before that     early stopping
  train  everything earlier          fit
The shipped model is refit on all of it with the chosen number of trees; its ranges come from the split model's
out-of-sample residuals (cal + test), which is conservative.

Baselines on the test months (spec §35.1): raw CAMS (B6), CAMS with a linear log-space recalibration, climatology
(station × IST hour × month, B0) and yesterday's reading at the station (persistence, B0). ARIMA / LSTM per station
(B1, B3) need live station data, which grid cells don't have; they belong to the assimilation step, not run here.
Leave-stations-out: the correction is applied where there is no station, so it is also scored on stations it never saw.
"""
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

from .correction import features

TEST_DAYS, CAL_DAYS, ES_DAYS = 91, 122, 91
PARAMS = dict(learning_rate=0.05, max_depth=7, min_child_weight=50, subsample=0.8, colsample_bytree=0.8,
              reg_lambda=1.0, tree_method="hist", max_bin=256)
MAX_TREES, EARLY_STOP = 1500, 100
HALF_LIFE_DAYS = 365  # a row's training weight halves per year of age: CAMS's errors drift (its Delhi summer bias
                      # jumped in March 2025), so recent behaviour counts most; ×3 recent weight cut 2026 error 36 → 35
GATE = {"test_mae_gain": 0.10, "lso_mae_gain": 0.05}  # use the model only if it beats raw CAMS by this much
LSO_FOLDS = 4


def splits_for(df: pd.DataFrame) -> dict:
    """{name: (from, to)} as ISO dates, counted back from the newest row."""
    end = df.time.max().normalize() + pd.Timedelta(days=1)
    t = end - pd.Timedelta(days=TEST_DAYS)
    c = t - pd.Timedelta(days=CAL_DAYS)
    e = c - pd.Timedelta(days=ES_DAYS)
    d = lambda x: f"{x:%Y-%m-%d}"
    return {"train": (None, d(e)), "es": (d(e), d(c)), "cal": (d(c), d(t)), "test": (d(t), None)}


def part(df: pd.DataFrame, name: str, splits: dict) -> np.ndarray:
    lo, hi = splits[name]
    m = np.ones(len(df), bool)
    if lo:
        m &= (df.time >= pd.Timestamp(lo, tz="UTC")).to_numpy()
    if hi:
        m &= (df.time < pd.Timestamp(hi, tz="UTC")).to_numpy()
    return m


def metrics(obs, pred) -> dict:
    obs, pred = np.asarray(obs, float), np.asarray(pred, float)
    ok = np.isfinite(obs) & np.isfinite(pred)
    o, p = obs[ok], pred[ok]
    if len(o) < 50:
        return {"n": int(len(o))}
    return {"n": int(len(o)), "mae": round(float(np.abs(p - o).mean()), 3),
            "rmse": round(float(np.sqrt(((p - o) ** 2).mean())), 3), "bias": round(float((p - o).mean()), 3),
            "corr": round(float(np.corrcoef(o, p)[0, 1]), 3)}


def gain(model: dict, ref: dict) -> float | None:
    return round(1 - model["mae"] / ref["mae"], 3) if "mae" in model and "mae" in ref else None


def weights(df: pd.DataFrame) -> np.ndarray:
    age = (df.time.max() - df.time).dt.total_seconds().to_numpy() / 86400
    return 0.5 ** (age / HALF_LIFE_DAYS)


def _regressor(n_trees, device, early=True):
    import xgboost as xgb
    return xgb.XGBRegressor(n_estimators=n_trees, device=device, early_stopping_rounds=EARLY_STOP if early else None,
                            objective="reg:squarederror", **PARAMS)


def baselines(df: pd.DataFrame, p: str, sp: dict) -> dict:
    """Predictions on every row for the comparison models (only test rows are scored)."""
    obs, cams = df[f"obs_{p}"], df[f"cams_{p}"]
    hist = ~part(df, "test", sp)
    lo, lc = np.log1p(obs), np.log1p(cams)
    fit = hist & np.isfinite(lo) & np.isfinite(lc) & (part(df, "train", sp) | part(df, "es", sp))
    b, a = np.polyfit(lc[fit], lo[fit], 1)
    ist = df.time.dt.tz_convert("Asia/Kolkata")
    key = [df.station, ist.dt.hour, ist.dt.month]
    clim = lo.where(hist).groupby(key).transform("mean")
    yesterday = (df.set_index(["station", "time"])[f"obs_{p}"].rename("y")
                   .reset_index().assign(time=lambda d: d.time + pd.Timedelta(hours=24)))
    pers = df[["station", "time"]].merge(yesterday, on=["station", "time"], how="left")["y"].to_numpy()
    return {"cams": cams.to_numpy(), "cams_linear": np.expm1(a + b * lc).to_numpy(),
            "climatology": np.expm1(clim).to_numpy(), "persistence_24h": pers}


def error_structure(df: pd.DataFrame, resid: np.ndarray) -> dict:
    """How the log errors hang together, for the ensemble sampler (uncertainty/ensemble.py): the share of error
    variance common to all stations at an hour, and the hour-to-hour correlation of that city-wide part."""
    piv = pd.DataFrame({"time": df.time.to_numpy(), "station": df.station.to_numpy(), "r": resid}).dropna() \
            .pivot_table(index="time", columns="station", values="r")
    C = piv.corr(min_periods=500).to_numpy()
    share = float(np.nanmean(C[np.triu_indices_from(C, 1)]))
    city = piv[piv.notna().sum(axis=1) >= min(10, piv.shape[1])].mean(axis=1)
    rho = np.nan
    for k in (1, 2, 3, 6):  # finest spacing with enough pairs, converted to a per-hour correlation
        pair = pd.concat([city, city.shift(freq=pd.Timedelta(hours=k))], axis=1, sort=True).dropna()
        if len(pair) >= 100:
            rho = max(float(pair.corr().iloc[0, 1]), 0.0) ** (1 / k)
            break
    share = 0.7 if not np.isfinite(share) else share  # the sampler's prior when it can't be measured
    rho = 0.95 if not np.isfinite(rho) else rho
    return {"share_city": round(min(max(share, 0.05), 0.95), 3), "rho_h": round(min(max(rho, 0.0), 0.99), 3)}


def leave_stations_out(df, X, y, p, n_trees, device, sp, seed=0) -> dict:
    """Train on the train months at 3/4 of the stations, score the test months at the other quarter."""
    stations = np.array(sorted(df.station.unique()))
    rng = np.random.default_rng(seed)
    folds = np.array_split(rng.permutation(stations), LSO_FOLDS)
    pred = np.full(len(df), np.nan)
    tr, te = part(df, "train", sp) | part(df, "es", sp), part(df, "test", sp)
    w = weights(df)
    for held in folds:
        out = df.station.isin(held).to_numpy()
        fit = tr & ~out & np.isfinite(y)
        m = _regressor(n_trees, device, early=False).fit(X[fit], y[fit], sample_weight=w[fit])
        score = te & out
        pred[score] = np.expm1(np.log1p(df[f"cams_{p}"].to_numpy()[score]) + m.predict(X[score]))
    rows = te & np.isfinite(pred)
    model = metrics(df[f"obs_{p}"][rows], pred[rows])
    raw = metrics(df[f"obs_{p}"][rows], df[f"cams_{p}"][rows])
    return {"model": model, "cams": raw, "mae_gain": gain(model, raw)}


def run(df: pd.DataFrame, city: str, p: str, out_dir: Path, device: str = "cpu") -> dict:
    """Train, evaluate, calibrate and save one pollutant's correction; returns its report."""
    t0 = time.time()
    df = df[df[f"cams_{p}"] >= 0].reset_index(drop=True)  # CAMS O₃ dips below zero (~0.07% of hours): no target
    X = features(df)
    feats = list(X.columns)
    y = (np.log1p(df[f"obs_{p}"]) - np.log1p(df[f"cams_{p}"])).to_numpy()
    have = np.isfinite(y)
    sp = splits_for(df)
    tr, es, cal, te = (part(df, k, sp) & have for k in ("train", "es", "cal", "test"))

    w = weights(df)
    m = _regressor(MAX_TREES, device).fit(X[tr], y[tr], sample_weight=w[tr], eval_set=[(X[es], y[es])], verbose=False)
    n_trees = int(m.best_iteration) + 1
    corr = m.predict(X)
    pred = np.expm1(np.log1p(df[f"cams_{p}"].to_numpy()) + corr)
    resid = np.log1p(df[f"obs_{p}"].to_numpy()) - np.log1p(pred)  # log-space error of the corrected forecast

    obs = df[f"obs_{p}"].to_numpy()
    base = baselines(df, p, sp)
    test = {"xgboost": metrics(obs[te], pred[te]), **{k: metrics(obs[te], v[te]) for k, v in base.items()}}
    diwali = te & (X["diwali"].to_numpy() > 0)
    lso = leave_stations_out(df, X.to_numpy(), y, p, n_trees, device, sp)

    q05, q95 = np.nanquantile(resid[cal], [0.05, 0.95])  # honest: calibrated on cal, checked on test
    cover = float(np.mean((resid[te] >= q05) & (resid[te] <= q95)))
    q05s, q95s = np.nanquantile(resid[cal | te], [0.05, 0.95])  # shipped: all out-of-sample residuals
    errors = error_structure(df[cal | te], resid[cal | te])

    final = _regressor(n_trees, device, early=False).fit(X[have], y[have], sample_weight=w[have])  # shipped: every month
    out_dir.mkdir(parents=True, exist_ok=True)
    final.get_booster().save_model(str(out_dir / f"{p}_correction.ubj"))
    test_gain = gain(test["xgboost"], test["cams"])
    use = bool(test_gain is not None and lso["mae_gain"] is not None
               and test_gain >= GATE["test_mae_gain"] and lso["mae_gain"] >= GATE["lso_mae_gain"])
    imp = final.get_booster().get_score(importance_type="gain")
    meta = {
        "city": city, "pollutant": p, "version": time.strftime("%Y-%m-%d"), "use": use, "gate": GATE,
        "features": feats, "target": "log1p(station) - log1p(CAMS)", "n_trees": n_trees, "params": PARAMS, "half_life_days": HALF_LIFE_DAYS,
        "trained_on": {"from": str(df.time.min()), "to": str(df.time.max()), "rows": int(have.sum()),
                       "stations": int(df.station.nunique()), "splits": sp},
        "test": {**test, "mae_gain_vs_cams": test_gain,
                 "diwali": {"xgboost": metrics(obs[diwali], pred[diwali]), "cams": metrics(obs[diwali], base["cams"][diwali])}},
        "leave_stations_out": lso,
        "conformal": {"q05": round(float(q05s), 4), "q95": round(float(q95s), 4),
                      "test_coverage_90": round(cover, 3), "q05_cal": round(float(q05), 4), "q95_cal": round(float(q95), 4)},
        "error_structure": errors,
        "top_features": sorted(imp, key=imp.get, reverse=True)[:10],
        "seconds": round(time.time() - t0),
    }
    (out_dir / f"{p}_correction.meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def report(metas: list[dict]) -> dict:
    """One comparison table across pollutants (models/reports/baselines_<city>.json)."""
    rows = {}
    for m in metas:
        rows[m["pollutant"]] = {"use": m["use"], "mae": {k: v.get("mae") for k, v in m["test"].items() if isinstance(v, dict) and "mae" in v},
                                "mae_gain_vs_cams": m["test"]["mae_gain_vs_cams"],
                                "leave_stations_out_gain": m["leave_stations_out"]["mae_gain"],
                                "coverage_90": m["conformal"]["test_coverage_90"]}
    return {"city": metas[0]["city"], "test_period": metas[0]["trained_on"]["splits"]["test"], "pollutants": rows}
