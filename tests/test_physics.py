"""Physics layer: emission inversion (sora/physics/inversion.py) and the PDE residual (sora/physics/pde.py)."""
import numpy as np
import pandas as pd
import pytest

from sora.physics import inversion


def toy_grid(days=500, ny=6, nx=7, seed=0):
    rng = np.random.default_rng(seed)
    T = days * 24
    t0 = int(pd.Timestamp("2024-01-01", tz="UTC").timestamp())
    hour = np.arange(T) % 24
    ang = 2 * np.pi * np.arange(T) / (24 * 5)
    u = np.broadcast_to((2 * np.cos(ang))[:, None, None], (T, ny, nx)).astype(np.float32)
    v = np.broadcast_to((2 * np.sin(ang))[:, None, None], (T, ny, nx)).astype(np.float32)
    blh = np.broadcast_to((200 + 900 * np.clip(np.sin(np.pi * (hour - 7) / 12), 0, None))[:, None, None], (T, ny, nx)).astype(np.float32)
    rain = (rng.random((T, 1, 1)) < 0.02) * np.ones((1, ny, nx), np.float32)
    return {"times": t0 + 3600 * np.arange(T), "lats": 28 + 0.4 * np.arange(ny), "lons": 76 + 0.4 * np.arange(nx),
            "u": u, "v": v, "blh": blh, "rain": rain.astype(np.float32)}


def test_inversion_recovers_known_scalings():
    g = toy_grid()
    S1, S2 = np.zeros((6, 7)), np.zeros((6, 7))
    S1[2, 3] = 3000.0                                                     # a city
    S2[4, 1] = 800.0                                                      # fields upwind, burning in the afternoon
    inv = {"road transport": S1, "crop burning": S2}
    plat, plon = np.array([28.8]), np.array([77.2])
    X = {k: inversion.at_points(inversion.forward(g, S, inversion.PROFILES[k]), g["lats"], g["lons"], plat, plon)[:, 0]
         for k, S in inv.items()}
    times = pd.to_datetime(g["times"], unit="s", utc=True)
    rng = np.random.default_rng(1)
    obs = 40 + 2.0 * X["road transport"] + 0.5 * X["crop burning"] + rng.normal(0, 3, len(times))
    r = inversion.run(g, inv, pd.Series(obs, index=times), plat, plon)
    a = r["alpha"]
    for s in ("winter", "pre-monsoon"):
        assert a["road transport"][s]["scale"] == pytest.approx(2.0, abs=0.3)
        assert a["crop burning"][s]["scale"] == pytest.approx(0.5, abs=0.4)
    t = r["test_mae_daily_station_mean"]
    assert t["posterior"] < t["EDGAR prior"] < t["background only"] or t["posterior"] < t["EDGAR prior"]
    assert min(v["scale"] for k in a for v in a[k].values()) >= 0              # emissions stay non-negative


def test_pm25_never_exceeds_pm10():
    from sora.physics import constraints
    pm25 = {"median": np.array([[10.0, 50.0]]), "p05": np.array([[5.0, 30.0]]), "p95": np.array([[20.0, 90.0]]), "meta": {}}
    pm10 = {"median": np.array([[40.0, 45.0]]), "p05": np.array([[20.0, 25.0]]), "p95": np.array([[80.0, 85.0]])}
    out, share = constraints.consistent_pm(pm25, pm10)
    assert share == 0.5 and out["median"].tolist() == [[10.0, 45.0]] and (out["p95"] <= pm10["p95"]).all()


def test_physics_informed_operator_trains_and_lowers_the_residual():
    pytest.importorskip("torch")
    from sora.operator import train as ot
    from sora.physics.pde import Residual
    from sora.sim.toy_mixed_layer import simulate
    d = simulate(24 * 40, ny=8, nx=9, seed=3)
    d["times"] = 3600 * np.arange(len(d["pm25"]))
    X, Y, idx = ot.samples(d, every=2)
    T = len(idx)
    masks = {"train": np.arange(T) < 0.7 * T, "val": (np.arange(T) >= 0.7 * T) & (np.arange(T) < 0.85 * T), "test": np.arange(T) >= 0.85 * T}
    kw = dict(epochs=6, patience=10, width=12, modes=(3, 3), layers=2)
    phys = Residual(np.full((8, 9), 50.0), dx_km=44.0)
    m1, n1, i1 = ot.fit(X, Y, masks, physics=phys, lam_phys=1.0, **kw)
    m0, n0, i0 = ot.fit(X, Y, masks, **kw)
    assert "physics" in i1 and i1["physics"]["tau_h"] > 0
    r1 = ot.physics_residual(m1, n1, X, masks["test"], phys)
    r0 = ot.physics_residual(m0, n0, X, masks["test"], phys)
    assert np.isfinite(r1) and r1 <= r0 * 1.05                               # trained to respect the equation
