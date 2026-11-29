"""Street layer (representation/street.py, field/lur.py) and the point-layer hook in the planner's doses."""
import numpy as np
import pytest
from fastapi.testclient import TestClient

from sora.api.main import app
from sora.exposure import dose as dosing
from sora.field import lur, point_layers
from sora.representation.street import Streets

client = TestClient(app)


def road(lat0, lon0, lat1, lon1, major, n=500):  # ~40 m segments, like OSM
    la, lo = np.linspace(lat0, lat1, n + 1), np.linspace(lon0, lon1, n + 1)
    d = np.hypot((la[1:] - la[:-1]) * 111320, (lo[1:] - lo[:-1]) * 111320 * np.cos(np.radians(lat0)))
    return {"mid_lat": ((la[1:] + la[:-1]) / 2).tolist(), "mid_lon": ((lo[1:] + lo[:-1]) / 2).tolist(),
            "length": d.tolist(), "major": [major] * n}


def test_street_features_near_and_far():
    a, b = road(28.60, 77.10, 28.60, 77.30, True), road(28.50, 77.20, 28.70, 77.20, False)
    s = Streets({k: a[k] + b[k] for k in a}, 28.6)
    F = s.features([28.6005, 28.68], [77.15, 77.15])
    near, far = F
    assert 0.5 < near[0] <= 0.65 and near[1] > near[0]           # ~600 m of the major road within 300 m
    assert near[3] < 2 and far[0] == 0 and far[3] == np.log10(3000)  # ~55 m away vs out of reach (capped 3 km)
    assert F[:, 2].sum() == 0                                       # the minor road is >300 m from both


def test_lur_fit_recovers_a_traffic_effect_and_caps_it():
    rng = np.random.default_rng(0)
    F = np.c_[rng.uniform(0, 1.5, 30), rng.uniform(0, 10, 30), rng.uniform(0, 3, 30), rng.uniform(1.5, 3.4, 30)]
    offsets = 0.06 * F[:, 1] + rng.normal(0, 0.03, 30)                # more major road within 1 km → higher
    e = lur.train(dict(zip(range(30), offsets)), F, list(range(30)))
    assert e["cv_r2"] > 0.5 and e["coef"][1] > 0
    f = lur.factor(e, np.array([[0, 0, 0, 3.4], [1.5, 10, 3, 1.5], [9, 99, 9, 0]]))
    assert f[0] < 1 < f[1] and f[2] == pytest.approx(f[1], rel=0.2)   # beyond the stations' range: clipped
    assert np.all((f >= 0.5) & (f <= 2))


def test_dose_applies_the_point_layer():
    C = np.full((4, 3, 2, 2), 100.0)
    ens = {"C": C, "param": {"x": np.ones(4)}}
    p = dosing.Pieces().add(np.array([0.5, 1.0]), [28.6, 28.6], [77.2, 77.2], [1.0, 1.0], "x")
    plain = dosing.dose(ens, [28.5, 28.7], [77.1, 77.3], p)
    scaled = dosing.dose({**ens, "point": lambda h, la, lo: np.full(len(h), 1.5)}, [28.5, 28.7], [77.1, 77.3], p)
    assert np.allclose(scaled, 1.5 * plain)


def test_point_layer_combines_street_and_stations(monkeypatch):
    monkeypatch.setattr(lur, "load", lambda city: {"pm25": {"x": 1}})
    monkeypatch.setattr(lur, "multipliers", lambda city, p, lat, lon: np.full(len(lat), 1.2))
    st = {"lat": np.array([28.60, 28.70]), "lon": np.array([77.20, 77.20]), "anomaly": np.array([np.log(1.5), -np.log(1.5)]),
          "hour": 1e9, "length_km": 1.0, "shrink": 0.5, "rho": 0.99}
    monkeypatch.setattr(point_layers.recent_bias, "local_state", lambda *a: st)
    layer = point_layers.PointLayer("delhi", "pm25", "model", {}, t0=1e9, now=1e9)
    f = layer(np.array([0.0, 0.0, 0.0]), np.array([28.60, 28.70, 28.65]), np.array([77.20, 77.20, 77.50]))
    assert f[0] > 1.2 * 1.2 and f[1] < 1.2 / 1.2 and f[2] == pytest.approx(1.2, rel=1e-3)  # at, at, far from stations


def test_planner_doses_follow_the_point_layer(monkeypatch):
    from test_decision import plan_body
    plain = client.post("/api/plan", json=plan_body()).json()["baseline"]["dose"]["median"]
    monkeypatch.setattr(point_layers, "for_ctx", lambda *a: (lambda h, la, lo: np.full(np.shape(la), 2.0)))
    doubled = client.post("/api/plan", json=plan_body()).json()["baseline"]["dose"]["median"]
    assert doubled == pytest.approx(2 * plain, rel=0.02)
