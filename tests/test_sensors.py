"""Low-cost and unverified sensors (sora/fusion/lowcost_calibration.py): calibration models, screening, the station-
layer test, and the live rule that sensors feed the station layer but never the network mean."""
import json
import math

import numpy as np
import pandas as pd
import pytest

from sora.field import correction, recent_bias
from sora.fusion import lowcost_calibration as lc


def test_hygroscopic_fit_undoes_humid_swelling():
    rng = np.random.default_rng(0)
    ref = rng.gamma(3, 30, 5000)
    rh = rng.uniform(20, 95, 5000)
    pm = ref * (1 + 0.3 * rh / (100 - rh)) + rng.normal(0, 3, 5000)          # optical counter in humid air
    m = lc.fit("hygroscopic", pm, rh, ref)
    assert m["kappa"] == pytest.approx(0.3, rel=0.25)
    assert np.mean(np.abs(lc.apply(m, pm, rh) - ref)) < 0.3 * np.mean(np.abs(pm - ref))
    pairs = pd.DataFrame({"pm": pm, "rh": rh, "ref": ref, "kind": "low-cost", "sensor": np.repeat([1, 2], 2500)})
    r = lc.evaluate(pairs, "low-cost")
    assert r["leave_one_sensor_out"] and r["hygroscopic"]["mae"] < r["raw"]["mae"]


def test_sensors_join_the_station_layer_but_not_the_network_mean(monkeypatch, tmp_path):
    t = pd.date_range("2026-11-29 00:00", periods=6, freq="h", tz="UTC")
    rows = [{"station_id": f"s{i}", "time": tt, "lat": 28.5 + 0.05 * i, "lon": 77.2, "cams_pm25": 100.0, "obs_pm25": 100.0}
            for i in range(6) for tt in t]
    rows += [{"station_id": recent_bias.SENSOR + "9", "time": tt, "lat": 28.7, "lon": 77.3, "cams_pm25": 100.0, "obs_pm25": 300.0} for tt in t]
    meta = {"recent_bias": {"cams": {"use": True, "half_life_h": 6, "rho": 0.9}},
            "local_bias": {"cams": {"use": True, "half_life_h": 6, "length_km": 0.5, "shrink": 0.1, "rho": 0.99}}}
    monkeypatch.setattr(correction, "features", lambda df: df)
    monkeypatch.setattr(correction, "predict", lambda b, m, X: np.zeros(len(X)))
    s = recent_bias.update_from(pd.DataFrame(rows), {"pm25": (None, meta)}, {})
    assert s["pm25"]["cams"]["b"] == pytest.approx(0, abs=1e-9)             # the high sensor doesn't move the city bias
    assert recent_bias.SENSOR + "9" in s["pm25"]["cams"]["stations"]
    (tmp_path / "recent_bias_delhi.json").write_text(json.dumps({"pollutants": s}))
    loc = recent_bias.local_state("delhi", "pm25", "cams", meta, t[-1].timestamp())
    assert len(loc["anomaly"]) == 7 and loc["anomaly"].max() == pytest.approx(math.log(301 / 101), abs=1e-3)  # vs the stations' mean


def test_live_sensors_only_when_the_gate_passed():
    (correction.MODELS / "delhi").mkdir(parents=True, exist_ok=True)
    f = correction.MODELS / "delhi" / "lowcost_calibration.json"
    f.write_text(json.dumps({"use": False, "sensors": [{"id": 1, "use": True}]}))
    assert lc.live_sensors("delhi") == []
    f.write_text(json.dumps({"use": True, "sensors": [{"id": 1, "use": True}, {"id": 2, "use": False}]}))
    assert [s["id"] for s in lc.live_sensors("delhi")] == [1]
