"""Street layer pieces: R-LINE dispersion (sora/sim/rline.py), the scenario ensemble and its station test
(sora/sim/ensemble.py)."""
import numpy as np
import pytest

from sora.sim import ensemble, rline


def straight_road(length_km=6.0):
    """One long east–west road through the origin, weight 1."""
    n = 60
    x = np.linspace(-length_km / 2, length_km / 2, n + 1)
    return rline.Roads(28.6, 77.2, x[:-1], np.zeros(n), x[1:], np.zeros(n), np.ones(n))


def test_line_source_matches_the_gaussian_line_formula():
    roads = straight_road()
    rec = np.array([[0.0, 50.0], [0.0, 150.0], [0.0, 400.0], [0.0, -50.0]])  # metres north (downwind) and south
    c = rline.concentrations(roads, rec, wind_to_deg=0, wind_ms=7.0, cls="D")
    assert c[0] > c[1] > c[2] > 0 and c[3] < 0.05 * c[0]                       # falls off; upwind is clean
    for x, ci in zip((50.0, 150.0, 400.0), c[:3]):
        sz = np.sqrt(rline.SZ0 ** 2 + rline.sigma_z(x, "D") ** 2)
        Ue = np.sqrt(49 + 2 * rline.SIGMA_V ** 2)
        vert = (np.exp(-(rline.Z_REC - rline.H_SRC) ** 2 / (2 * sz ** 2)) + np.exp(-(rline.Z_REC + rline.H_SRC) ** 2 / (2 * sz ** 2)))
        line = 1 / (np.sqrt(2 * np.pi) * sz * Ue) * vert                         # infinite crosswind line, q = 1
        assert ci == pytest.approx(line, rel=0.1)
    calm = rline.concentrations(roads, rec, 0, 0.5, "F")
    assert calm[0] > 5 * c[0] and calm[3] > 0.2 * calm[0]                       # light wind: higher, and meanders


def test_ensemble_lookup_and_station_test():
    roads = straight_road()
    rec = np.array([[0.0, 60.0], [0.0, -60.0], [500.0, 300.0]])
    tab = ensemble.table(roads, rec)
    i, j = 0, 2                                                                  # wind to north, 2 m/s, day
    h = ensemble.hourly(tab, [ensemble.DIRS[i]], [ensemble.SPEEDS[j]], [12.0])
    assert np.allclose(h[0], tab[i, j, 0] * rline.TRAFFIC[12])
    rng = np.random.default_rng(0)
    T, S = 3000, 10
    road = rng.gamma(2, 1, (T, S)) * rng.uniform(0.2, 2, S)
    served = rng.uniform(40, 80, (T, S))
    obs = served + 6 * (road - road.mean(1, keepdims=True)) + rng.normal(0, 3, (T, S))
    fit, test = np.arange(T) < 2000, np.arange(T) >= 2000
    r = ensemble.station_test(obs, served, road, fit, test)
    assert all(b == pytest.approx(6, rel=0.1) for b in r["beta_by_fold"]) and r["gain"] > 0.3


def grid_roads(n=6, step_km=0.25):
    """A small street grid: n east–west and n north–south roads."""
    x0, y0, x1, y1 = [], [], [], []
    for i in range(n):
        for j in range(n - 1):
            x0 += [j * step_km, i * step_km]; y0 += [i * step_km, j * step_km]
            x1 += [(j + 1) * step_km, i * step_km]; y1 += [i * step_km, (j + 1) * step_km]
    w = np.where(np.arange(len(x0)) % 3 == 0, 1.0, 0.3)
    return rline.Roads(28.6, 77.2, *(np.asarray(v) for v in (x0, y0, x1, y1)), w)


def test_street_gnn_learns_rline_and_keeps_its_structure():
    torch = pytest.importorskip("torch")
    from sora.gnn import street_gnn as sg
    roads = grid_roads()
    tile = (np.arange(len(roads.mid)), np.ones(len(roads.mid), bool))
    scen = [(d, u, "day", rline.stability(u, 12)) for d in (0, 90, 200, 300) for u in (1.0, 3.0)]
    ex = [sg.sample(roads, tile, s) for s in scen]
    assert ex[0]["src"].size and (ex[0]["src"] != ex[0]["dst"]).all()
    model, scale, hist = sg.train(ex[:6], ex[6:], epochs=25, log=lambda *a: None)
    assert hist[-1] < hist[0]                                                    # it learns
    sc = sg.score(model, ex[6:], scale)
    assert sc["spearman"] > 0.5
    e = ex[0]
    with torch.no_grad():
        C = model(*(torch.as_tensor(e[k], dtype=torch.long if k in ("src", "dst") else torch.float32) for k in ("nodes", "edges", "src", "dst")))
    assert (C >= 0).all()                                                        # non-negative by construction


def test_hourly_lookup_survives_missing_weather():
    tab = np.ones((len(ensemble.DIRS), len(ensemble.SPEEDS), 2, 2))
    h = ensemble.hourly(tab, [np.nan, 90.0], [2.0, np.nan], [12.0, 12.0])
    assert np.isnan(h).all()
