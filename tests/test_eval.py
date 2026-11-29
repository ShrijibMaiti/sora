"""Shared splits/metrics, the station panel, the baselines and the benchmark (sora/eval, sora/baselines, sora/gnn)."""
import numpy as np
import pandas as pd
import pytest

from sora.baselines.arima import SeasonalAR
from sora.baselines.persistence import Climatology, Persistence
from sora.eval import benchmark, metrics as M, panel as P, splits


def table(stations=6, days=200, seed=0):
    """CAMS times 1.3 with a slowly drifting city-wide error and a fixed offset per station."""
    rng = np.random.default_rng(seed)
    t = pd.date_range("2025-05-01", periods=days * 24, freq="h", tz="UTC")
    hour = (t.hour.to_numpy() + 5.5) % 24
    drift = np.cumsum(rng.normal(0, 0.03, len(t)))
    drift -= pd.Series(drift).rolling(24 * 10, min_periods=1).mean().to_numpy()  # stays bounded
    rows = []
    for s in range(stations):
        cams = 80 + 40 * np.cos(2 * np.pi * hour / 24) + rng.gamma(3, 4, len(t))
        obs = cams * 1.3 * np.exp(drift + 0.15 * (s - stations / 2) / stations + rng.normal(0, 0.08, len(t)))
        rows.append(pd.DataFrame({"station": f"s{s}", "time": t, "lat": 28.55 + 0.004 * s, "lon": 77.2 + 0.004 * s,
                                  "cams_pm25": cams, "obs_pm25": obs, "wind_speed_10m": rng.uniform(0, 4, len(t)),
                                  "wind_direction_10m": rng.uniform(0, 360, len(t)), "boundary_layer_height": 300 + 600 * (hour > 10),
                                  "temperature_2m": 20.0, "relative_humidity_2m": 60.0, "precipitation": 0.0}))
    return pd.concat(rows, ignore_index=True)


def test_splits_and_metrics_are_shared_and_sane():
    df = table(days=400)
    sp = splits.splits_for(df)
    masks = [splits.part(df, k, sp) for k in ("train", "es", "cal", "test")]
    assert np.all(np.sum(masks, 0) == 1)                                   # every row in exactly one split
    assert df.time[masks[3]].min() > df.time[masks[2]].max()                # test is the newest
    m = M.metrics([1, 2, 3] * 30, [2, 2, 2] * 30)
    assert m["mae"] == pytest.approx(2 / 3, abs=1e-3) and M.gain({"mae": 1}, {"mae": 2}) == 0.5
    from sora.field import train_correction as tc
    assert tc.splits_for is splits.splits_for and tc.metrics is M.metrics  # training uses the shared ones


def test_panel_respects_the_reporting_delay():
    pn = P.build(table(days=30), "pm25")
    assert pn.obs.shape == (30 * 24, 6) and set(pn.met) == set(P.MET)
    issues = np.array([100, 200])
    lags = P.obs_lags(pn, issues)
    assert np.allclose(lags[:, :, 0], pn.log_obs()[issues - P.LAG_H])     # nothing newer than t − 4 h
    cov = P.target_covariates(pn, issues, 24)
    assert np.allclose(cov[..., 0], pn.log_cams()[issues + 24]) and cov.shape[-1] == 12


def test_baselines_and_sora_layers_on_a_known_network():
    df = table(days=420)                                                 # train months exist before es, cal, test
    pn = P.build(df, "pm25")
    sp, tm = benchmark.split_times(pn, df)
    meta = {"recent_bias": {"model": {"use": True, "half_life_h": 12, "rho": 0.98}, "cams": {"use": True, "half_life_h": 12, "rho": 0.98}},
            "local_bias": {"model": {"use": True, "half_life_h": 24, "length_km": 1.0, "shrink": 0.1, "rho": 0.999},
                           "cams": {"use": False}}}
    from sora.field import train_correction as tc
    tc_trees = tc.MAX_TREES
    tc.MAX_TREES = 60
    try:
        models = [Persistence(), Climatology().fit(pn, tm["train"]), SeasonalAR().fit(pn, tm["train"]),
                  *benchmark.sora_variants(df, pn, meta, sp)]
    finally:
        tc.MAX_TREES = tc_trees
    t = benchmark.score(models, pn, tm["test"])
    mae = lambda lead, name: t[lead][name]["mae"]
    served = "Sora as served (correction + network bias + station layer)"
    assert mae("1h", "Sora: correction only") < mae("1h", "raw CAMS (B6)")            # learned the ×1.3
    assert mae("1h", "Sora: correction + network bias") < mae("1h", "Sora: correction only")  # tracked the drift
    assert mae("1h", served) < mae("1h", "Sora: correction + network bias")          # station offsets
    assert mae("72h", "seasonal AR (B1)") < mae("72h", "persistence") * 1.2
    assert set(t) == {f"{L}h" for L in P.LEADS}


torch = pytest.importorskip("torch")


def test_sequence_models_train_and_predict():
    from sora.baselines.lstm import LSTMForecaster
    from sora.gnn import station_stgnn, train as gt
    df = table(days=420)                                                 # > test 91 + cal 122 + es 91 days
    pn = P.build(df, "pm25")
    sp, tm = benchmark.split_times(pn, df)
    tr, es = P.issue_positions(pn, tm["train"], every=6), P.issue_positions(pn, tm["es"], every=6)
    b = gt.Batches(pn, tr)
    for model in (LSTMForecaster(pn.S), station_stgnn.StationGNN(pn.S, station_stgnn.adjacency(pn.lat, pn.lon))):
        m, info = gt.fit(model, b, tr, es, epochs=3)
        pred = gt.predict(m, b, P.issue_positions(pn, tm["test"])[:50])
        assert pred.shape == (50, len(P.LEADS), pn.S) and np.isfinite(pred).all() and info["epochs"] >= 1
