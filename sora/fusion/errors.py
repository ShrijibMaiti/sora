"""Station error model (spec §12.3, error model per instrument; Wave 2): a learned forecast of the served
forecast's error at each station, replacing the station layer's single fading average where it does better.

Wave 1 found that models fed each station's history beat Sora at the stations by 3–17% (models/reports/
evaluation_delhi.json). This keeps Sora's field and adds what those models know, in a form the live app can serve:
the log error of the served forecast (base × network bias) at a station, k hours past the newest reading, from

- the station's recent error beyond the network's (lags 0–23 h) and its hour-aware moving averages (3, 12, 48 h,
  the same update as live), the network's mean error now and its 12 h average;
- the target hour: k, hour of day (IST), the served forecast at the station, the city's wind, mixing height, rain
  (a station's error depends on the weather: a kerbside NO₂ site reads far above the city on calm nights);
- the station's position (diurnal error profiles differ by station).

One gradient-boosted model per pollutant and base ("model" = corrected field, "cams" = raw CAMS), fitted on errors
that are out of sample at every hour, as they are live (crossfit_base), so it learns from every season. Between
stations the forecasts are spread with a kernel tuned on the es months at the stations under the constraint that
it does no harm between them (leave-one-station-out); reported on the test months.
"""
import json
import warnings
from pathlib import Path

import numpy as np

from ..eval.panel import LAG_H, OBS_LAGS, Panel, issue_positions

HALF_LIVES = (3, 12, 48)
NET_HALF_LIFE = 12
LEADS_FIT = (1, 2, 3, 4, 6, 8, 12, 18, 24, 36, 48, 60, 72)
MAX_K = 80                 # hours past the newest reading the model is asked about (72 h horizon + reading delay)
STALE_H = 24               # a station silent this long has no moving average
MIN_STATIONS = 5           # an hour needs this many stations for a network mean (as field/recent_bias.py)
LENGTHS_KM = (0.5, 1.0, 2.0, 4.0)
SHRINK = (0.0, 0.25, 0.5, 1.0)
CROSS_FOLDS = 4
EVERY = 7                  # issue spacing for fitting: co-prime with 24, so issues cycle through the hours of the day
GATE = (0.03, 0.01)        # ≥3% better than the base at stations 1 h ahead, never worse; ≤1% worse between stations
CITY_MET = ("wind_speed", "log_blh", "rain")
FEATURES = (*[f"a_lag{j}" for j in OBS_LAGS], *[f"a_ewm{h}" for h in HALF_LIVES], "net", f"net_ewm{NET_HALF_LIFE}",
            "k", "hour_sin", "hour_cos", "lat", "lon", "log_served", *CITY_MET)


def anomalies(R: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(A (T, S), net (T,)): each station's log error minus the hour's network mean (NaN with too few stations)."""
    n = np.isfinite(R).sum(1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        net = np.nanmean(R, 1)
    net = np.where(n >= MIN_STATIONS, net, np.nan)
    return R - net[:, None], net


def ewm_hours(A: np.ndarray, half_life: float) -> np.ndarray:
    """Causal moving average per column with the live update (gaps decay by their length); NaN once stale."""
    T, S = A.shape
    out = np.full((T, S), np.nan)
    e, last = np.full(S, np.nan), np.full(S, -1e9)
    for t in range(T):
        x = A[t]
        ok = np.isfinite(x)
        if ok.any():
            a = 1 - 0.5 ** ((t - last[ok]) / half_life)
            prev = e[ok]
            e[ok] = np.where(np.isfinite(prev), (1 - a) * prev + a * x[ok], x[ok])
            last[ok] = t
        out[t] = np.where(t - last <= STALE_H, e, np.nan)
    return out


class History:
    """Everything the model reads about the past, for every hour of a panel (one base)."""

    def __init__(self, panel: Panel, base: np.ndarray):
        R = panel.log_obs() - np.log1p(np.clip(base, 0, None))
        self.A, self.net = anomalies(R)
        self.E = [ewm_hours(self.A, h) for h in HALF_LIVES]
        self.NE = ewm_hours(self.net[:, None], NET_HALF_LIFE)[:, 0]
        self.lat, self.lon = panel.lat, panel.lon
        self.times = panel.times

    def at(self, known: np.ndarray) -> np.ndarray:
        """(n, S, len(FEATURES) − 5) past features at reading hours `known`."""
        n, S = len(known), self.A.shape[1]
        cols = []
        for j in OBS_LAGS:
            src = known - j
            cols.append(np.where((src >= 0)[:, None], self.A[np.clip(src, 0, None)], np.nan))
        cols += [E[known] for E in self.E]
        cols += [np.repeat(self.net[known][:, None], S, 1), np.repeat(self.NE[known][:, None], S, 1)]
        return np.stack(cols, -1).reshape(n, S, -1)


def rows(past: np.ndarray, k, target_hour_ist: np.ndarray, lat, lon, log_served: np.ndarray, met: np.ndarray) -> np.ndarray:
    """(n·S, F) design rows: past features (n, S, ·), hours ahead k, target hour (n,), station positions (S,),
    log1p served forecast at the stations (n, S), city weather at the target hour (n, len(CITY_MET))."""
    n, S = past.shape[:2]
    h = 2 * np.pi * np.asarray(target_hour_ist, float) / 24
    col = lambda v: np.repeat(np.asarray(v, float)[:, None], S, 1)
    extra = np.stack([col(np.broadcast_to(np.asarray(k, float), (n,))), col(np.sin(h)), col(np.cos(h)),
                      np.broadcast_to(lat, (n, S)), np.broadcast_to(lon, (n, S)), log_served,
                      *[col(met[:, j]) for j in range(met.shape[1])]], -1)
    return np.concatenate([past, extra], -1).reshape(n * S, -1).astype(np.float32)


def _ist_hour(times) -> np.ndarray:
    return ((times.hour + times.minute / 60 + 5.5) % 24).to_numpy(float)


def city_met(panel: Panel, idx) -> np.ndarray:
    """(n, len(CITY_MET)) the city's mean weather at time positions (what the live forecast's "met" holds)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.stack([np.nanmean(panel.met[m][idx], 1) for m in CITY_MET], -1)


def _block(hist: History, panel: Panel, served, issues, L):
    """Design rows and targets for issues at lead L; served = benchmark.Layered (base × network bias)."""
    tgt = np.clip(issues + L, 0, panel.T - 1)
    pred = served.predict_lead(panel, issues, L)
    X = rows(hist.at(issues - LAG_H), L + LAG_H, _ist_hour(panel.times[tgt]), hist.lat, hist.lon,
             np.log1p(np.clip(pred, 0, None)), city_met(panel, tgt))
    y = np.where((issues + L < panel.T)[:, None], panel.log_obs()[tgt] - np.log1p(np.clip(pred, 0, None)), np.nan)
    return X, y.ravel(), pred


def dataset(hist: History, panel: Panel, served, times_mask, every: int = 3, leads=LEADS_FIT):
    """(X, y) over issue hours in the split: target = the served forecast's log error `lead` hours after issue."""
    issues = issue_positions(panel, times_mask, every=every)
    parts = [_block(hist, panel, served, issues, L)[:2] for L in leads]
    X, y = np.concatenate([q[0] for q in parts]), np.concatenate([q[1] for q in parts])
    keep = np.isfinite(y)
    return X[keep], y[keep]


def regressor(trees: int = 1500, device: str = "cpu", early: bool = True):
    import xgboost as xgb
    return xgb.XGBRegressor(n_estimators=trees, learning_rate=0.05, max_depth=6, min_child_weight=100, subsample=0.8,
                            colsample_bytree=0.8, tree_method="hist", device=device,
                            early_stopping_rounds=100 if early else None)


def crossfit_base(df, panel: Panel, sp: dict, n_trees: int, device: str = "cpu", folds: int = CROSS_FOLDS) -> np.ndarray:
    """(T, S) correction predictions that are out of sample at every hour: the test months from the benchmark's
    model (trained on the train months), earlier months from models trained on the other earlier time blocks.
    The error model then learns from every season, not just the months between training and test."""
    import pandas as pd
    from ..eval import benchmark
    from ..field import correction, train_correction as tc
    p = panel.pollutant
    out = benchmark.correction_matrix(df, panel, sp, device)
    d = df[df[f"cams_{p}"] >= 0].reset_index(drop=True)
    X = correction.features(d)
    y = (np.log1p(d[f"obs_{p}"]) - np.log1p(d[f"cams_{p}"])).to_numpy()
    pre = ~tc.part(d, "test", sp)
    w = tc.weights(d)
    t = d.time
    edges = t[pre].quantile(np.linspace(0, 1, folds + 1)).to_numpy()
    corr = np.full(len(d), np.nan)
    for k in range(folds):
        blk = pre & (t >= edges[k]).to_numpy() & ((t < edges[k + 1]) if k < folds - 1 else (t <= edges[k + 1])).to_numpy()
        fit_ = pre & ~blk & np.isfinite(y)
        m = tc._regressor(n_trees, device, early=False).fit(X[fit_], y[fit_], sample_weight=w[fit_])
        corr[blk] = m.predict(X[blk])
    s_ = pd.Series(np.expm1(np.log1p(d[f"cams_{p}"].to_numpy()) + corr), index=pd.MultiIndex.from_arrays([d.time, d.station]))
    s_ = s_[~s_.index.duplicated(keep="last")].dropna()
    cross = s_.unstack().reindex(index=panel.times, columns=panel.stations).to_numpy(np.float32)
    early_hours = ~np.asarray(benchmark.in_split(panel.times, "test", sp))
    return np.where(early_hours[:, None] & np.isfinite(cross), cross, out)


def fit(hist: History, panel: Panel, served, fit_times, es_times, device: str = "cpu", every: int = 3):
    X, y = dataset(hist, panel, served, fit_times, every)
    Xe, ye = dataset(hist, panel, served, es_times, every)
    return regressor(device=device).fit(X, y, eval_set=[(Xe, ye)], verbose=False)


def spread(ahat: np.ndarray, D: np.ndarray, length_km: float, shrink: float, own: bool) -> np.ndarray:
    """(n, S) kernel-weighted station forecasts at each station (own=False: leave the station itself out)."""
    W = np.exp(-(D ** 2) / (2 * length_km ** 2))
    if not own:
        W = W * (1 - np.eye(len(W)))
    ok = np.isfinite(ahat)
    return (np.where(ok, ahat, 0) @ W.T) / (ok.astype(float) @ W.T + shrink)


def backtest(panel: Panel, base: np.ndarray, served, ewm_layer, tm: dict, device: str = "cpu") -> tuple[dict, object]:
    """Fit on the train and cal months (base errors out of sample there: crossfit_base), early stop and tune the
    kernel on es, report on test.

    served / ewm_layer: benchmark.Layered for base × network bias, and the same plus the current station layer (or
    None). Returns (report, booster)."""
    from ..eval.panel import LEADS, targets
    from ..field.train_correction import km_matrix
    hist = History(panel, base)
    model = fit(hist, panel, served, tm["train"] | tm["cal"], tm["es"], device, EVERY)
    D = km_matrix(panel.lat, panel.lon)
    mae = lambda pred, obs: float(np.nanmean(np.abs(pred - obs)[np.isfinite(pred) & np.isfinite(obs)]))
    cache = {}

    def parts(name, every):
        if name not in cache:
            issues = issue_positions(panel, tm[name], every=every)
            cache[name] = {}
            for L in LEADS:
                X, _, pred = _block(hist, panel, served, issues, L)
                cache[name][L] = (pred, model.predict(X).reshape(len(issues), -1), targets(panel, issues, L), issues)
        return cache[name]

    cal = parts("es", 3)  # tuning months (not fitted on)
    score = lambda g, own: np.mean([mae(b * np.exp(spread(a, D, *g, own)), o) for b, a, o, _ in cal.values()])
    none_cal = np.mean([mae(b, o) for b, _, o, _ in cal.values()])
    grid = [(lk, sh) for lk in LENGTHS_KM for sh in SHRINK]
    safe = [g for g in grid if score(g, False) <= (1 + GATE[1]) * none_cal]  # no harm between stations
    best = min(safe, key=lambda g: score(g, True)) if safe else min(grid, key=lambda g: score(g, False))
    test = parts("test", 1)
    rep = {"length_km": best[0], "shrink": best[1], "trees": int(model.best_iteration) + 1,
           "test_mae": {"none": {}, "station_layer": {}, "learned": {}}, "between_stations_mae": {"none": {}, "learned": {}}}
    for L, (b, a, o, issues) in test.items():
        k = f"lead_{L}h"
        rep["test_mae"]["none"][k] = round(mae(b, o), 3)
        rep["test_mae"]["learned"][k] = round(mae(b * np.exp(spread(a, D, *best, True)), o), 3)
        rep["between_stations_mae"]["none"][k] = rep["test_mae"]["none"][k]
        rep["between_stations_mae"]["learned"][k] = round(mae(b * np.exp(spread(a, D, *best, False)), o), 3)
        if ewm_layer is not None:
            rep["test_mae"]["station_layer"][k] = round(mae(ewm_layer.predict_lead(panel, issues, L), o), 3)
    t, bt = rep["test_mae"], rep["between_stations_mae"]
    rep["passes_gate"] = bool(t["learned"]["lead_1h"] <= (1 - GATE[0]) * t["none"]["lead_1h"]
                              and all(t["learned"][k] <= t["none"][k] for k in t["none"])
                              and all(bt["learned"][k] <= (1 + GATE[1]) * bt["none"][k] for k in bt["none"]))
    rep["beats_station_layer"] = bool(ewm_layer is None or np.mean(list(t["learned"].values())) < np.mean(list(t["station_layer"].values())))
    rep["use"] = rep["passes_gate"] and rep["beats_station_layer"]
    return rep, model


# --- serving -------------------------------------------------------------------------------------------------------

def _step(v, x, gap_h, half_life):
    a = 1 - 0.5 ** (gap_h / half_life)
    return x if v is None else (1 - a) * v + a * x


def update_state(prev: dict | None, new: dict) -> dict:
    """Advance one station's live state (the same quantities History computes) with new hourly anomalies.

    prev: {"hist": {iso hour: anomaly}, "e": [moving averages], "e_hour": iso}; new: {iso hour: anomaly}."""
    import pandas as pd
    s = dict(prev or {})
    hist = dict(s.get("hist") or {})
    e, last = list(s.get("e") or [None] * len(HALF_LIVES)), s.get("e_hour")
    for t, a in sorted(new.items()):
        if last is not None and pd.Timestamp(t) <= pd.Timestamp(last):
            continue
        gap = 1.0 if last is None else (pd.Timestamp(t) - pd.Timestamp(last)) / pd.Timedelta(hours=1)
        e = [_step(v, a, gap, h) for v, h in zip(e, HALF_LIVES)]
        hist[t] = round(float(a), 4)
        last = t
    if last is not None:
        cut = pd.Timestamp(last) - pd.Timedelta(hours=max(OBS_LAGS))
        hist = {t: v for t, v in hist.items() if pd.Timestamp(t) >= cut}
    s.update(hist=hist, e=[None if v is None else round(float(v), 4) for v in e], e_hour=last)
    return s


def update_net(prev: dict | None, net_by_hour: dict) -> dict:
    """The network mean's live state: newest value and its 12 h moving average."""
    import pandas as pd
    s = dict(prev or {})
    v, last = s.get("ewm"), s.get("hour")
    for t, x in sorted(net_by_hour.items()):
        if last is not None and pd.Timestamp(t) <= pd.Timestamp(last):
            continue
        gap = 1.0 if last is None else (pd.Timestamp(t) - pd.Timestamp(last)) / pd.Timedelta(hours=1)
        v = _step(v, x, gap, NET_HALF_LIFE)
        s["now"], last = round(float(x), 4), t
    s.update(ewm=None if v is None else round(float(v), 4), hour=last)
    return s


def live_past(stations: dict, net: dict, known_iso: str) -> tuple[np.ndarray, list]:
    """(S, F_past) past features at the network's newest hour from the live state, and the station ids in order."""
    import pandas as pd
    kn = pd.Timestamp(known_iso)
    ids = sorted(stations)
    out = np.full((len(ids), len(OBS_LAGS) + len(HALF_LIVES) + 2), np.nan)
    for i, sid in enumerate(ids):
        st = stations[sid]
        hist = {pd.Timestamp(t): v for t, v in (st.get("hist") or {}).items()}
        for j, lag in enumerate(OBS_LAGS):
            out[i, j] = hist.get(kn - pd.Timedelta(hours=lag), np.nan)
        if st.get("e_hour") and (kn - pd.Timestamp(st["e_hour"])) / pd.Timedelta(hours=1) <= STALE_H:
            out[i, len(OBS_LAGS):len(OBS_LAGS) + len(HALF_LIVES)] = [np.nan if v is None else v for v in st["e"]]
    out[:, -2] = net.get("now", np.nan) if net.get("hour") == known_iso else np.nan
    out[:, -1] = np.nan if net.get("ewm") is None else net["ewm"]
    return out, ids


def forecast_table(booster, stations: dict, net: dict, known_iso: str, served_at, met_at) -> dict | None:
    """{"lat", "lon" (S,), "ahat" (S, MAX_K + 1): the served forecast's log error k = 0…MAX_K hours past
    `known_iso`}. served_at(ts (K,), lat (S,), lon (S,)) → (K, S) served forecast at the stations; met_at(ts) →
    (K, len(CITY_MET)) city weather (log mixing height)."""
    import pandas as pd
    if not stations:
        return None
    past, ids = live_past(stations, net, known_iso)
    lat = np.array([stations[i]["lat"] for i in ids])
    lon = np.array([stations[i]["lon"] for i in ids])
    ks = np.arange(1, MAX_K + 1)
    kn = pd.Timestamp(known_iso)
    times = pd.DatetimeIndex([kn + pd.Timedelta(hours=int(k)) for k in ks])
    ts = times.asi8 / 1e9
    served = np.log1p(np.clip(served_at(ts, lat, lon), 0, None))
    X = rows(np.repeat(past[None], len(ks), 0), ks, _ist_hour(times), lat, lon, served, met_at(ts))
    ahat = booster.predict(X).reshape(len(ks), len(ids)).T
    return {"ids": ids, "lat": lat, "lon": lon, "ahat": np.concatenate([ahat[:, :1], ahat], 1)}


def save(folder: Path, p: str, boosters: dict, meta: dict):
    """models/{city}/{p}_station_error.json (+ one .ubj per base)."""
    folder.mkdir(parents=True, exist_ok=True)
    for base, b in boosters.items():
        b.save_model(str(folder / f"{p}_station_error_{base}.ubj"))
    (folder / f"{p}_station_error.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")


_loaded: dict = {}


def load(city: str) -> dict:
    """{pollutant: {base: (booster, settings)}} for the bases whose backtest passed (cached; unreadable files skipped)."""
    from ..field import correction
    folder = correction.MODELS / city
    if (folder, city) in _loaded:
        return _loaded[(folder, city)]
    out = {}
    for f in sorted(folder.glob("*_station_error.json")) if folder.exists() else []:
        p = f.name.split("_station_error")[0]
        try:
            meta = json.loads(f.read_text(encoding="utf-8"))
            for base, r in (meta.get("bases") or {}).items():
                if r.get("use"):
                    import xgboost as xgb
                    b = xgb.XGBRegressor()
                    b.load_model(str(folder / f"{p}_station_error_{base}.ubj"))
                    out.setdefault(p, {})[base] = (b, r)
        except (OSError, ValueError, KeyError):
            continue
    _loaded[(folder, city)] = out
    return out


def live_table(city: str, p: str, base: str, state: dict, now: float, fresh_h: float, served_at, met_at) -> dict | None:
    """Forecast table for the point layer from the live state, or None (no model, or no fresh readings)."""
    import pandas as pd
    m = load(city).get(p, {}).get(base)
    learned = (state or {}).get("learned") or {}
    net, st = learned.get("net") or {}, learned.get("stations") or {}
    if not m or not net.get("hour"):
        return None
    known = pd.Timestamp(net["hour"])
    if now - known.timestamp() > fresh_h * 3600:
        return None
    st = {k: v for k, v in st.items() if v.get("e_hour") and (known - pd.Timestamp(v["e_hour"])) / pd.Timedelta(hours=1) <= STALE_H}
    if len(st) < MIN_STATIONS:
        return None
    tab = forecast_table(m[0], st, net, net["hour"], served_at, met_at)
    return {**tab, "hour": known.timestamp(), "length_km": m[1]["length_km"], "shrink": m[1]["shrink"]}


def train_city(df, metas: dict, folder: Path, pollutants, device: str = "cpu", log=print) -> dict:
    """Backtest and ship the station error model per pollutant and base; returns {pollutant: report}."""
    from ..eval import benchmark, panel as P
    out = {}
    for p in pollutants:
        meta = metas[p]
        d = df[df[f"cams_{p}"].notna()]
        pn = P.build(d, p)
        sp, tm = benchmark.split_times(pn, d)
        rb, lb = meta.get("recent_bias") or {}, meta.get("local_bias") or {}
        use = lambda r, k: r.get(k) if (r.get(k) or {}).get("use") else None
        bases = {"model": crossfit_base(d, pn, sp, meta["n_trees"], device), "cams": np.where(np.isfinite(pn.cams), pn.cams, np.nan)}
        reps, boosters = {}, {}
        for name, base in bases.items():
            nb = benchmark.Layered("nb", pn, base, use(rb, name), None)
            ewm = benchmark.Layered("ewm", pn, base, use(rb, name), use(lb, name)) if use(lb, name) else None
            rep, model = backtest(pn, base, nb, ewm, tm, device)
            hist = History(pn, base)  # shipped: refit on every month, same size
            X, y = dataset(hist, pn, nb, tm["train"] | tm["es"] | tm["cal"] | tm["test"], EVERY)
            boosters[name] = regressor(rep["trees"], device, early=False).fit(X, y, verbose=False)
            reps[name] = rep
            log(p, name, {k: rep[k] for k in ("use", "passes_gate", "beats_station_layer", "length_km", "shrink", "trees")},
                "1h none/ewm/learned:", rep["test_mae"]["none"]["lead_1h"], rep["test_mae"]["station_layer"].get("lead_1h"),
                rep["test_mae"]["learned"]["lead_1h"], "24h:", rep["test_mae"]["none"]["lead_24h"],
                rep["test_mae"]["station_layer"].get("lead_24h"), rep["test_mae"]["learned"]["lead_24h"])
        m = {"pollutant": p, "features": list(FEATURES), "leads_fit": list(LEADS_FIT), "lag_h": LAG_H,
             "trained_on": {"fit": "every month (backtest: fit train + cal, early stop and kernel on es, report test)",
                            "test_period": [str(pn.times[tm["test"]][0]), str(pn.times[tm["test"]][-1])]},
             "bases": reps}
        save(folder, p, boosters, m)
        out[p] = m
    return out
