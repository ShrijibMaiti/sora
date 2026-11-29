"""Toy simulator (sora/sim/toy_mixed_layer.py) and the regional operator (sora/operator/*). Torch parts run where torch
is installed (Colab); the rest everywhere."""
import numpy as np
import pandas as pd
import pytest

from sora.operator import assimilation
from sora.sim import toy_mixed_layer as sim


def test_advection_moves_a_blob_downwind_and_keeps_mass():
    C = np.zeros((12, 14))
    C[6, 3] = 1
    for _ in range(4):  # 5 m/s east for 4 h ≈ 1.64 cells of 44 km
        C = sim.advect(C, np.full((12, 14), 5.0), np.zeros((12, 14)), inflow=0.0)
    cx = (C.sum(0) * np.arange(14)).sum() / C.sum()
    assert abs(cx - (3 + 5 * 3.6 * 4 / 44)) < 0.05 and abs(C.sum() - 1) < 1e-9
    C = np.zeros((12, 14))
    C[2, 6] = 1
    C = sim.advect(C, np.zeros((12, 14)), np.full((12, 14), 5.0), inflow=0.0)   # northward = up the rows
    assert (C.sum(1) * np.arange(12)).sum() > 2


def test_diffusion_spreads_without_creating_mass():
    C = np.zeros((12, 14))
    C[6, 7] = 1
    D = sim.diffuse(C)
    assert D.max() < 1 and abs(D.sum() - 1) < 1e-9 and D[6, 8] > 0


def test_simulation_has_a_night_peak_and_moves_with_the_wind():
    s = sim.simulate(24 * 20, seed=2)
    p = s["pm25"]
    assert p.shape == (480, 12, 14) and np.isfinite(p).all() and p.min() >= 1
    by_hour = p.reshape(-1, 24, 12, 14).mean((0, 2, 3))
    assert by_hour[5:9].mean() > by_hour[12:16].mean()          # shallow mixing at night/morning, deep at noon


def test_kernel_and_bilinear_readout():
    d = {"lats": np.array([28.0, 28.4, 28.8]), "lons": np.array([77.0, 77.4, 77.8])}
    W = assimilation.kernel(d, 28.4, 77.4)
    assert W[1, 1] == pytest.approx(1) and 0.1 < W[0, 0] < 0.2       # 59 km away, 30 km kernel: e^(-1.9)
    f = np.arange(9, dtype=float).reshape(3, 3)
    assert assimilation.at_points(f, d, np.array([28.2]), np.array([77.2]))[0] == pytest.approx(2.0)


def test_city_residuals_need_enough_stations():
    t = pd.to_datetime(["2026-11-01 00:00"] * 6 + ["2026-11-01 01:00"] * 2, utc=True)
    df = pd.DataFrame({"time": t, "obs_pm25": 199.0, "cams_pm25": 99.0})
    r = assimilation.city_residuals(df)
    assert list(r.index) == [t[0]] and r.iloc[0] == pytest.approx(np.log(200 / 100))


torch = pytest.importorskip("torch")


def test_fno_shapes_and_a_learnable_step():
    from sora.operator import train as tr
    from sora.operator.fno import FNO2d
    m = FNO2d()
    assert m(torch.zeros(2, 10, 12, 14)).shape == (2, 1, 12, 14)
    s = sim.simulate(24 * 60, seed=3)
    s["times"] = np.arange(len(s["pm25"])) * 3600 + 1_700_000_000
    X, Y, idx = tr.samples(s)
    masks = {"train": idx < 24 * 45, "val": (idx >= 24 * 45) & (idx < 24 * 52), "test": idx >= 24 * 52}
    model, norm, info = tr.fit(X, Y, masks, epochs=40, patience=40, width=16, modes=(4, 4), layers=3)
    ev = tr.evaluate(model, norm, s, idx[masks["test"]][::6])
    assert ev["3h"]["operator"] < ev["3h"]["persistence"]          # it learned transport, not just "no change"
    assert tr.rollout(model, norm, s, int(idx[masks["test"]][0]), 4).shape == (4, 12, 14)


def test_grid_fetch_blocks_seconds_and_wind(monkeypatch, tmp_path):
    from sora.operator import data
    calls = []

    def fake_block(url, la, lo, variables, a, b):
        calls.append(url)
        t = pd.date_range(a, pd.Timestamp(b) + pd.Timedelta(hours=23), freq="h", tz="UTC")
        vals = {"pm2_5": 80.0, "wind_speed_10m": 2.0, "wind_direction_10m": 270.0, "boundary_layer_height": 500.0, "precipitation": 0.0}
        return t, {v: np.full((len(t), len(la)), vals[v]) for v in variables}
    monkeypatch.setattr(data, "_block", fake_block)
    monkeypatch.setattr(data, "CALLS_PER_MIN", 1e9)                     # no pacing in the test
    box = (28.0, 77.0, 28.4, 77.4)
    path = data.fetch("2026-01-01", "2026-01-20", tmp_path, box=box)
    with np.load(path) as z:
        assert z["pm25"].shape == (20 * 24, 2, 2) and z["times"][0] == pd.Timestamp("2026-01-01", tz="UTC").timestamp()
        assert np.all(np.diff(z["times"]) == 3600)                         # unix seconds, hourly, no gap between blocks
        assert np.allclose(z["u"], 2.0) and np.allclose(z["v"], 0.0, atol=1e-6)  # wind FROM the west blows east
    n = len(calls)
    path.unlink()
    data.fetch("2026-01-01", "2026-01-20", tmp_path, box=box)                # rebuilt from cached blocks
    assert len(calls) == n
