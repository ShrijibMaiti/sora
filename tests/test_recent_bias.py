"""Recent network bias (sora/field/recent_bias.py): the estimate, its fading, freshness, and use in the forecast."""
import json
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from sora.field import correction, forecast, recent_bias

pytest.importorskip("xgboost")
META = {"recent_bias": {"cams": {"use": True, "half_life_h": 6, "rho": 0.9}, "model": {"use": False}}}


def test_step_is_an_ewma():
    assert recent_bias.step(None, 0.4, 6) == 0.4                                    # first reading starts it
    b = recent_bias.step(0.0, 1.0, 6, hours=6)
    assert math.isclose(b, 0.5)                                                     # one half-life → halfway
    assert recent_bias.step(0.2, 0.2, 6) == pytest.approx(0.2)


def test_update_learns_the_network_error(monkeypatch):
    t = pd.date_range("2026-11-29 00:00", periods=24, freq="h", tz="UTC")
    rows = [{"station_id": f"s{i}", "time": tt, "lat": 28.6, "lon": 77.2, "cams_pm25": 100.0, "obs_pm25": 150.0,
             "wind_speed_10m": 1.0, "wind_direction_10m": 90.0, "boundary_layer_height": 300.0,
             "temperature_2m": 20.0, "relative_humidity_2m": 60.0, "precipitation": 0.0} for i in range(8) for tt in t]
    table = pd.DataFrame(rows)
    models = {"pm25": (None, META)}
    monkeypatch.setattr(correction, "features", lambda df: df)
    monkeypatch.setattr(correction, "predict", lambda b, m, X: np.zeros(len(X)))
    s = recent_bias.update_from(table, models, {})["pm25"]
    assert "model" not in s                                                          # didn't pass its backtest
    assert s["cams"]["b"] == pytest.approx(math.log(151 / 101), abs=1e-3) and s["cams"]["hour"].startswith("2026-11-29T23")
    again = recent_bias.update_from(table, models, {"pm25": s})["pm25"]["cams"]
    assert again == s["cams"]                                                        # hours already counted: unchanged
    assert recent_bias.update_from(table[table.station_id.isin(["s0", "s1"])], models, {}) == {"pm25": {}}  # too few stations


def write_state(tmp_path, hour, b):
    (tmp_path / "recent_bias_delhi.json").write_text(json.dumps(
        {"pollutants": {"pm25": {"cams": {"b": b, "hour": hour.isoformat()}}}}))


def test_factors_fade_and_expire(tmp_path):
    now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    write_state(tmp_path, now - timedelta(hours=2), math.log(1.5))
    times = pd.date_range(now, periods=73, freq="h")
    f = recent_bias.factors("delhi", "pm25", "cams", META, times, now)
    assert f[0] == pytest.approx(1.5 ** 0.81, rel=1e-3) and f[0] > f[24] > f[72] > 1  # ρ² at t0 (2 h old), then fades
    assert recent_bias.factors("delhi", "pm25", "model", META, times, now) is None    # model base didn't pass
    write_state(tmp_path, now - timedelta(hours=7), math.log(1.5))
    assert recent_bias.factors("delhi", "pm25", "cams", META, times, now) is None     # stale estimate: no adjustment
    write_state(tmp_path, now, 5.0)
    assert recent_bias.factors("delhi", "pm25", "cams", META, times, now)[0] == pytest.approx(3.0)  # capped at 3×


def test_forecast_adjusts_raw_cams_when_the_model_is_off(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    raw = forecast.build("delhi", now)["fields"]["pm25"]
    monkeypatch.setattr(correction, "trained", lambda city: {"pm25": (None, META)})   # trained, but not live-approved
    monkeypatch.setattr(correction, "load", lambda city: {})
    write_state(tmp_path, now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1), math.log(1.5))
    adj = forecast.build("delhi", now)["fields"]["pm25"]
    assert "station readings" in adj["meta"]["background"]
    ratio = np.asarray(adj["median"])[0].mean() / np.asarray(raw["median"])[0].mean()
    assert 1.3 < ratio < 1.5                                                          # 1.5^0.9 ≈ 1.44 an hour after
    assert np.all(np.asarray(adj["p05"]) <= np.asarray(adj["median"]))


def test_station_state_and_local_anomalies(monkeypatch, tmp_path):
    t = pd.date_range("2026-11-29 00:00", periods=12, freq="h", tz="UTC")
    rows = [{"station_id": f"s{i}", "time": tt, "lat": 28.5 + 0.02 * i, "lon": 77.2, "cams_pm25": 100.0,
             "obs_pm25": 200.0 if i == 0 else 100.0,                          # one station reads 2× the others
             "wind_speed_10m": 1.0, "wind_direction_10m": 90.0, "boundary_layer_height": 300.0,
             "temperature_2m": 20.0, "relative_humidity_2m": 60.0, "precipitation": 0.0} for i in range(6) for tt in t]
    meta = {"local_bias": {"cams": {"use": True, "half_life_h": 6, "length_km": 0.5, "shrink": 0.1, "rho": 0.99}}}
    monkeypatch.setattr(correction, "features", lambda df: df)
    monkeypatch.setattr(correction, "predict", lambda b, m, X: np.zeros(len(X)))
    s = recent_bias.update_from(pd.DataFrame(rows), {"pm25": (None, meta)}, {})
    st = s["pm25"]["cams"]["stations"]
    assert set(st) == {f"s{i}" for i in range(6)} and st["s0"]["e"] == pytest.approx(math.log(201 / 101), abs=1e-3) and st["s1"]["e"] == 0
    (tmp_path / "recent_bias_delhi.json").write_text(json.dumps({"pollutants": s}))
    now = t[-1].timestamp()
    loc = recent_bias.local_state("delhi", "pm25", "cams", meta, now)
    assert loc["anomaly"][0] > 0.5 and abs(loc["anomaly"].sum()) < 1e-9          # relative to the network mean
    assert recent_bias.local_state("delhi", "pm25", "model", meta, now) is None    # no settings for that base
    assert recent_bias.local_state("delhi", "pm25", "cams", meta, now + 7 * 3600) is None  # all stale
