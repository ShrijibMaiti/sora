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
BIAS_GATE = 0.03  # recent-bias adjustment: ≥3% better at 1 h ahead and no lead worse than without it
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


LAG_H = 4                       # station readings reach OpenAQ ~3–4 h late (measured Nov 2026; older metas used 2)
LEADS = (1, 3, 6, 12, 24)       # hours after issue
HALF_LIVES = (3, 6, 12, 24, 48)  # bias filter memory, hours
RHOS = (0.8, 0.9, 0.95, 0.98)   # how fast the bias's effect fades per hour of lead


def _city_bias(df, base, half_life):
    """Per station, the EWMA of the city-wide log error of `base` at the OTHER stations, by hour (time × station):
    what a map cell with no station learns from the network."""
    r = pd.DataFrame({"time": df.time.to_numpy(), "station": df.station.to_numpy(),
                      "r": np.log1p(df.obs.to_numpy()) - np.log1p(base)}).dropna()
    piv = r.pivot_table(index="time", columns="station", values="r").asfreq("h")
    S, N = piv.sum(axis=1, min_count=1), piv.notna().sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):  # an hour with one station: no "others"
        others = (S.to_numpy()[:, None] - piv.fillna(0).to_numpy()) / (N.to_numpy()[:, None] - piv.notna().to_numpy())
    others = pd.DataFrame(np.where(np.isfinite(others), others, np.nan), index=piv.index, columns=piv.columns)
    return others.ewm(alpha=1 - 0.5 ** (1 / half_life), ignore_na=True).mean()


def bias_backtest(df, obs, cams, model, sp) -> dict:
    """Does adding the recent city-wide error help? Simulated hourly issues on the cal months (tuning) and the test
    months (report): forecast at lead τ = base × exp(b(issue − LAG_H) · ρ^(τ+LAG_H)), b from the other stations."""
    d = df[["time", "station"]].assign(obs=obs)
    win = {k: part(df, k, sp) & np.isfinite(obs) for k in ("cal", "test")}
    keys = pd.MultiIndex.from_arrays([df.time, df.station])

    shifted = {}  # (base, H, lead) → bias known at issue time h − lead, aligned to rows

    def bias(name, base, H, lead):
        if (name, H, lead) not in shifted:
            if (name, H) not in shifted:
                shifted[(name, H)] = _city_bias(d, base, H)
            b = shifted[(name, H)].shift(lead + LAG_H).stack()
            shifted[(name, H, lead)] = np.nan_to_num(b.reindex(keys).to_numpy())
        return shifted[(name, H, lead)]

    def adjusted(name, base, H, rho, lead):
        return base * np.exp(bias(name, base, H, lead) * rho ** (lead + LAG_H))

    mae = lambda m, w: float(np.nanmean(np.abs(m[w] - obs[w])))
    out = {}
    for name, base in (("cams", cams), ("model", model)):
        H, rho = min(((h, r) for h in HALF_LIVES for r in RHOS),
                     key=lambda hr: np.mean([mae(adjusted(name, base, *hr, L), win["cal"]) for L in LEADS]))
        out[name] = {"half_life_h": H, "rho": rho, "test_mae": {"none": round(mae(base, win["test"]), 3)}}
        for L in LEADS:
            out[name]["test_mae"][f"lead_{L}h"] = round(mae(adjusted(name, base, H, rho, L), win["test"]), 3)
    return out


LOCAL_HALF_LIVES = (6, 24, 72)       # station-error memory, hours
LOCAL_LENGTHS_KM = (0.25, 0.5, 1.0)  # how far a station's local error spreads (2–10 km only hurt between stations)
LOCAL_SHRINK = (0.1, 0.5)            # pulls the estimate to 0 where few or far stations inform it
LOCAL_RHOS = (0.98, 0.995, 0.999)
LOCAL_GATE = (0.03, 0.01)            # ≥3% better at stations 1 h ahead, ≤1% worse between stations at any lead
STALE_H = 24                       # a station silent this long stops counting
SAME_SITE_KM = 0.1                 # instruments this close are one site (co-located operators)


def km_matrix(lat, lon):
    la, lo = np.radians(np.asarray(lat, float)), np.radians(np.asarray(lon, float))
    x = (lo[:, None] - lo[None, :]) * np.cos((la[:, None] + la[None, :]) / 2)
    return 6371 * np.hypot(x, la[:, None] - la[None, :])


def station_anomalies(time, station, r, half_life):
    """time × station EWMA of each station's log error, minus the network mean of those (the city-wide part is the
    recent-bias step's job); a station silent for STALE_H hours drops out."""
    piv = pd.DataFrame({"time": time, "station": station, "r": r}).dropna() \
            .pivot_table(index="time", columns="station", values="r").asfreq("h")
    E = piv.ewm(alpha=1 - 0.5 ** (1 / half_life), ignore_na=True).mean()
    seen = piv.notna().astype(float).replace(0, np.nan).ffill(limit=STALE_H).notna()
    E = E.where(seen)
    return E.sub(E.mean(axis=1), axis=0)


def spread(A: pd.DataFrame, D: np.ndarray, length_km: float, shrink: float, own: bool) -> pd.DataFrame:
    """Kernel-weighted station anomalies at each station's location: Σ w·a / (Σ w + shrink), w = exp(−d²/2L²);
    own=False leaves out the station and any instrument at the same site (what a place between stations gets)."""
    W = np.exp(-(D ** 2) / (2 * length_km ** 2))
    if not own:  # a place between stations: no instrument at the same site either (Pusa has DPCC + IMD at 0 m)
        W[D < SAME_SITE_KM] = 0
    M = A.notna().to_numpy(float)
    num = np.nan_to_num(A.to_numpy()) @ W.T
    return pd.DataFrame(num / (M @ W.T + shrink), index=A.index, columns=A.columns)


def local_backtest(df, obs, base, sp, city_term=None) -> dict:
    """Does spreading recent station-level errors help, (a) at the stations themselves and (b) between stations?
    Tuned on the cal months at stations, reported on the test months; `city_term` (rows) is the recent-bias factor
    already applied to `base`, so this measures what the local step adds on top."""
    adj = base if city_term is None else base * city_term
    r = np.log1p(obs) - np.log1p(adj)
    st = df.groupby("station")[["lat", "lon"]].first()
    keys = pd.MultiIndex.from_arrays([df.time, df.station])
    win = {k: part(df, k, sp) & np.isfinite(obs) for k in ("cal", "test")}
    mae = lambda m, w: float(np.nanmean(np.abs(m[w] - obs[w])))
    cache = {}

    def pred(H, L, k, rho, lead, own):
        if H not in cache:
            A = station_anomalies(df.time, df.station, r, H)
            cache[H] = (A, km_matrix(st.loc[A.columns, "lat"], st.loc[A.columns, "lon"]))
        A, D = cache[H]
        key = (H, L, k, own, lead)
        if key not in cache:
            cache[key] = np.nan_to_num(spread(A, D, L, k, own).shift(lead + LAG_H).stack().reindex(keys).to_numpy())
        return adj * np.exp(cache[key] * rho ** (lead + LAG_H))

    grid = [(H, L, k, rho) for H in LOCAL_HALF_LIVES for L in LOCAL_LENGTHS_KM for k in LOCAL_SHRINK for rho in LOCAL_RHOS]
    best = min(grid, key=lambda g: np.mean([mae(pred(*g, L_, True), win["cal"]) for L_ in LEADS]))
    out = {"half_life_h": best[0], "length_km": best[1], "shrink": best[2], "rho": best[3],
           "test_mae": {"none": round(mae(adj, win["test"]), 3)}, "between_stations_mae": {"none": round(mae(adj, win["test"]), 3)}}
    for L_ in LEADS:
        out["test_mae"][f"lead_{L_}h"] = round(mae(pred(*best, L_, True), win["test"]), 3)
        out["between_stations_mae"][f"lead_{L_}h"] = round(mae(pred(*best, L_, False), win["test"]), 3)
    return out


def local_layer(df, obs, bases: dict, recent: dict, sp) -> dict:
    """The station layer for each base, measured on top of the recent-bias step where that step is used; gated."""
    keys = pd.MultiIndex.from_arrays([df.time, df.station])
    out = {}
    for name, base in bases.items():
        rb, city = recent.get(name) or {}, None
        if rb.get("use"):  # served = base × city bias (at a typical 1 h lead); the local step adds to that
            cb = _city_bias(df[["time", "station"]].assign(obs=obs), base, rb["half_life_h"]).shift(1 + LAG_H).stack()
            city = np.exp(np.nan_to_num(cb.reindex(keys).to_numpy()) * rb["rho"] ** (1 + LAG_H))
        r = local_backtest(df, obs, base, sp, city)
        t, b = r["test_mae"], r["between_stations_mae"]
        leads = [k for k in t if k != "none"]
        r["use"] = bool(t["lead_1h"] <= (1 - LOCAL_GATE[0]) * t["none"] and max(t[k] for k in leads) <= t["none"]
                        and max(b[k] for k in leads) <= (1 + LOCAL_GATE[1]) * b["none"])
        out[name] = r
    return out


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
    recent = bias_backtest(df, obs, df[f"cams_{p}"].to_numpy(), pred, sp)
    for r in recent.values():
        t = r["test_mae"]
        r["use"] = bool(t["lead_1h"] <= (1 - BIAS_GATE) * t["none"] and max(v for k, v in t.items() if k != "none") <= t["none"])
    local = local_layer(df, obs, {"model": pred, "cams": df[f"cams_{p}"].to_numpy()}, recent, sp)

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
        "recent_bias": {**recent, "lag_h": LAG_H},
        "local_bias": local,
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
