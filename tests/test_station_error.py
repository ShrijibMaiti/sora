"""Station error model (sora/fusion/errors.py): learns station-specific error patterns the fading average can't,
and the live state reproduces the training features exactly."""
import numpy as np
import pandas as pd

from sora.eval import benchmark, panel as P
from sora.fusion import errors
from test_eval import table


def diurnal_table(days=420):
    """Each station reads high at its own hour of day (a near-road rush hour the city field can't see)."""
    df = table(days=days)
    s = df.station.str[1:].astype(int).to_numpy()
    hour = ((df.time.dt.hour + 5.5) % 24).to_numpy()
    df["obs_pm25"] *= np.exp(0.35 * np.cos(2 * np.pi * (hour - 4 * s) / 24))
    return df


def test_learned_station_errors_beat_the_fading_average():
    df = diurnal_table()
    pn = P.build(df, "pm25")
    sp, tm = benchmark.split_times(pn, df)
    base = pn.cams * 1.3
    nb = benchmark.Layered("nb", pn, base, {"half_life_h": 12, "rho": 0.98}, None)
    ewm = benchmark.Layered("ewm", pn, base, {"half_life_h": 12, "rho": 0.98},
                            {"half_life_h": 24, "length_km": 1.0, "shrink": 0.1, "rho": 0.99})
    rep, model = errors.backtest(pn, base, nb, ewm, tm)
    t = rep["test_mae"]
    assert t["learned"]["lead_1h"] < 0.8 * t["none"]["lead_1h"]           # learns each station's hour
    assert t["learned"]["lead_24h"] < t["station_layer"]["lead_24h"]       # a fading average can't
    assert rep["use"] and rep["beats_station_layer"]


def test_live_state_matches_training_features():
    df = diurnal_table(days=40)
    pn = P.build(df, "pm25")
    hist = errors.History(pn, pn.cams * 1.3)
    stations, net = {}, {}
    iso = lambda i: pn.times[i].isoformat()
    upto = 30 * 24
    for i in range(upto + 1):                                              # hour by hour, as the live thread does
        for j, sid in enumerate(pn.stations):
            if np.isfinite(hist.A[i, j]):
                stations[sid] = {**errors.update_state(stations.get(sid), {iso(i): float(hist.A[i, j])}),
                                 "lat": float(pn.lat[j]), "lon": float(pn.lon[j])}
        if np.isfinite(hist.net[i]):
            net = errors.update_net(net, {iso(i): float(hist.net[i])})
    live, ids = errors.live_past(stations, net, iso(upto))
    assert ids == sorted(pn.stations)
    train = hist.at(np.array([upto]))[0]
    assert np.allclose(live, train, atol=2e-3, equal_nan=True)            # same lags, averages, network state

    class Echo:                                                            # the forecast table asks for every k
        def predict(self, X):
            return X[:, errors.FEATURES.index("k")]
    served_at = lambda ts, lat, lon: np.full((len(ts), len(lat)), 100.0)
    met_at = lambda ts: np.zeros((len(ts), len(errors.CITY_MET)))
    tab = errors.forecast_table(Echo(), stations, net, iso(upto), served_at, met_at)
    assert tab["ahat"].shape == (pn.S, errors.MAX_K + 1) and np.allclose(tab["ahat"][0, 1:], np.arange(1, errors.MAX_K + 1))
    assert pd.Timestamp(iso(upto)) == pn.times[upto]


def test_served_end_to_end(monkeypatch, tmp_path):
    """Model files → hourly live state → the planner's point factor (station reading 2× the network → higher)."""
    import json
    import math
    import xgboost as xgb
    from sora.field import correction, point_layers, recent_bias
    rng = np.random.default_rng(0)
    X = rng.normal(0, 0.5, (4000, len(errors.FEATURES)))
    b = xgb.XGBRegressor(n_estimators=50, max_depth=3).fit(X, X[:, 0])  # "tomorrow's anomaly = today's"
    errors.save(correction.MODELS / "delhi", "pm25", {"cams": b},
                {"bases": {"cams": {"use": True, "length_km": 1.0, "shrink": 0.0}, "model": {"use": False}}})
    correction.reload()
    assert set(errors.load("delhi")["pm25"]) == {"cams"}
    t = pd.date_range("2026-11-29 00:00", periods=12, freq="h", tz="UTC")
    rows = [{"station_id": f"s{i}", "time": tt, "lat": 28.5 + 0.05 * i, "lon": 77.2, "cams_pm25": 100.0,
             "obs_pm25": 200.0 if i == 0 else 100.0} for i in range(6) for tt in t]
    monkeypatch.setattr(correction, "features", lambda df: df)
    monkeypatch.setattr(correction, "predict", lambda b, m, X: np.zeros(len(X)))
    s = recent_bias.update_from(pd.DataFrame(rows), {"pm25": (None, {})}, {}, errors.load("delhi"))
    lr = s["pm25"]["cams"]["learned"]
    assert lr["net"]["hour"] == t[-1].isoformat() and len(lr["stations"]["s0"]["hist"]) == 12
    (tmp_path / "recent_bias_delhi.json").write_text(json.dumps({"pollutants": s}))
    ft = pd.date_range(t[-1], periods=80, freq="h")
    field = {"median": np.full((80, 4, 4), 100.0), "lats": np.linspace(28.4, 28.9, 4), "lons": np.linspace(77.0, 77.4, 4),
             "times": [x.isoformat() for x in ft]}
    met = {"times": field["times"], "wind_speed_10m": np.ones(80), "boundary_layer_height": np.full(80, 500.0),
           "precipitation": np.zeros(80)}
    layer = point_layers.PointLayer("delhi", "pm25", "cams", {}, t[-1].timestamp(), t[-1].timestamp() + 600, field, met)
    assert layer.learned is not None and layer.local is None
    f = layer(np.array([1.0, 1.0]), np.array([28.5, 28.65]), np.array([77.2, 77.2]))
    assert f[0] > 1.3 and f[1] < 1.0                                       # at the high station vs at a normal one
    a0 = math.log(201 / 101) * 5 / 6                                        # its anomaly beyond the network mean
    assert abs(math.log(f[0]) - a0) < 0.2
    stale = point_layers.PointLayer("delhi", "pm25", "cams", {}, t[-1].timestamp(), t[-1].timestamp() + 8 * 3600, field, met)
    assert stale.learned is None                                            # old readings: nothing served
