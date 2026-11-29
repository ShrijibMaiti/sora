"""CAMS correction (sora/field/correction.py, train_correction.py): features, training, and its use in the forecast."""
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from sora.field import correction, forecast, train_correction
from sora.uncertainty import ensemble

pytest.importorskip("xgboost")


def test_features_time_wind_and_diwali():
    df = pd.DataFrame({"time": pd.to_datetime(["2025-10-20 13:30", "2025-10-20 06:30"], utc=True),  # 19:00 / 12:00 IST
                       "lat": 28.6, "lon": 77.2, "cams_pm25": [100.0, 50.0], "wind_speed_10m": 2.0,
                       "wind_direction_10m": [270.0, 0.0], "boundary_layer_height": [200.0, 1.0],
                       "temperature_2m": 20.0, "relative_humidity_2m": 50.0, "precipitation": 0.0})
    X = correction.features(df)
    assert list(X.diwali) == [1.0, 0.0]                         # Diwali night 2025, not that noon
    assert np.isclose(X.hour_cos.iloc[1], -1)                    # 12:00 IST, not 06:30 UTC
    assert np.isclose(X.wind_u.iloc[0], 2) and np.isclose(X.wind_v.iloc[1], -2)  # from the west → blows east
    assert np.isclose(X.log_blh.iloc[1], np.log(10))             # clipped, no -inf
    assert X.cams_no2.isna().all()                               # missing CAMS gas → NaN (xgboost handles it)


def synthetic(stations=8, step_h=3):
    """Stations measure 1.5 × CAMS, more at night: a correction the model must find."""
    t = pd.date_range("2022-08-01", "2025-12-31 23:00", freq=f"{step_h}h", tz="UTC")
    rng = np.random.default_rng(1)
    rows = []
    for i in range(stations):
        doy = t.dayofyear.to_numpy()
        hour_ist = ((t.hour.to_numpy() + 5.5) % 24)
        cams = 60 + 40 * np.sin(2 * np.pi * doy / 365) + rng.gamma(4, 5, len(t))
        night = 1 + 0.3 * np.cos(2 * np.pi * hour_ist / 24)
        rows.append(pd.DataFrame({
            "station": f"s{i}", "time": t, "lat": 28.5 + 0.03 * i, "lon": 77.1 + 0.02 * i,
            "cams_pm25": cams, "obs_pm25": cams * 1.5 * night * np.exp(0.15 * rng.standard_normal(len(t))),
            "wind_speed_10m": rng.uniform(0, 5, len(t)), "wind_direction_10m": rng.uniform(0, 360, len(t)),
            "boundary_layer_height": rng.uniform(100, 1500, len(t)), "temperature_2m": 25.0,
            "relative_humidity_2m": 50.0, "precipitation": 0.0}))
    return pd.concat(rows, ignore_index=True)


@pytest.fixture
def trained(tmp_path, monkeypatch):
    monkeypatch.setattr(train_correction, "MAX_TREES", 60)
    meta = train_correction.run(synthetic(), "delhi", "pm25", tmp_path / "models" / "delhi")
    passing(tmp_path)
    return meta


def passing(tmp_path, ok=True):
    """A live-check verdict (correction.load needs one before applying a model)."""
    import json
    (tmp_path / "live_check_delhi.json").write_text(json.dumps({"checked_at": "2026-11-29T00:00:00+00:00",
                                                                "pollutants": {"pm25": {"ok": ok}}}))
    correction.reload()


def test_training_beats_cams_and_is_calibrated(trained):
    m = trained
    assert m["use"] and m["test"]["mae_gain_vs_cams"] > 0.3 and m["leave_stations_out"]["mae_gain"] > 0.3
    assert m["test"]["xgboost"]["mae"] < min(m["test"][k]["mae"] for k in ("cams", "cams_linear", "climatology"))
    assert 0.8 <= m["conformal"]["test_coverage_90"] <= 0.97     # 90% ranges hold out of sample
    assert 0 < m["error_structure"]["share_city"] < 1
    rb = m["recent_bias"]                                         # backtested on cal/test, gated per base
    assert {"model", "cams"} <= set(rb) and all({"use", "half_life_h", "rho", "test_mae"} <= set(rb[k]) for k in ("model", "cams"))
    lb = m["local_bias"]                                          # station layer: at and between stations, gated
    assert all({"use", "length_km", "test_mae", "between_stations_mae"} <= set(lb[k]) for k in ("model", "cams"))
    assert m["features"] == list(correction.features(synthetic(1, 24).head()).columns)
    assert {"cams_pm25", "hour_cos", "hour_sin"} & set(m["top_features"])


def test_forecast_applies_a_passing_model(trained, monkeypatch):
    now = datetime.now(timezone.utc)
    corrected = forecast.build("delhi", now)["fields"]["pm25"]
    assert "corrected" in corrected["meta"]["background"] and corrected["meta"]["error"] == trained["error_structure"]
    monkeypatch.setattr(correction, "load", lambda city: {})       # same CAMS, no model
    raw = forecast.build("delhi", now)["fields"]["pm25"]
    ratio = np.mean(corrected["median"]) / np.mean(raw["median"])
    assert 1.2 < ratio < 2.0                                        # learned "stations read ~1.5× CAMS"
    lo, med, hi = (np.asarray(corrected[k]) for k in ("p05", "median", "p95"))
    assert (lo <= med).all() and (med <= hi).all() and (hi[-1] / med[-1]).mean() > (hi[0] / med[0]).mean()  # widens past 24 h
    s = ensemble.get(corrected)                                     # sampler runs on the measured error structure
    assert s["C"].shape[1:] == med.shape


def test_no_live_verdict_means_raw_cams(trained, tmp_path):
    (tmp_path / "live_check_delhi.json").unlink()
    correction.reload()
    assert correction.trained("delhi") and correction.load("delhi") == {}   # passed offline, never checked live
    passing(tmp_path, ok=False)
    assert correction.load("delhi") == {}


def test_failing_gate_or_bad_file_serves_raw_cams(trained, tmp_path, monkeypatch):
    import json
    meta_path = tmp_path / "models" / "delhi" / "pm25_correction.meta.json"
    json.dump({**trained, "use": False}, meta_path.open("w"))
    correction.reload()
    assert correction.load("delhi") == {}
    (tmp_path / "models" / "delhi" / "pm25_correction.ubj").write_bytes(b"not a model")
    json.dump(trained, meta_path.open("w"))
    correction.reload()
    f = forecast.build("delhi", datetime.now(timezone.utc))["fields"]["pm25"]
    assert f["meta"]["background"] == "CAMS global forecast"        # broken model file → raw CAMS, no outage


def test_live_check_turns_a_losing_correction_off_and_back_on(trained, monkeypatch):
    from sora.field import live_check
    rows = synthetic(stations=4, step_h=1)
    rows = rows[rows.time >= "2025-11-01"].head(4000).copy()
    monkeypatch.setenv("OPENAQ_API_KEY", "test")
    assert "pm25" in correction.load("delhi")              # the fixture's passing verdict

    rows["obs_pm25"] = rows.cams_pm25                       # this year CAMS is right: the "×1.5" model now loses
    monkeypatch.setattr(live_check, "recent_table", lambda city, now, ps: rows)
    v = live_check.run("delhi")["pm25"]
    assert v["ok"] is False and v["model_mae"] > v["cams_mae"]
    assert "pm25" not in correction.load("delhi")           # the forecast serves raw CAMS
    assert not live_check.due("delhi", datetime.now(timezone.utc))

    rows["obs_pm25"] = rows.cams_pm25 * 1.5                 # back to the old relation: the model wins again
    assert live_check.run("delhi")["pm25"]["ok"] is True and "pm25" in correction.load("delhi")

    monkeypatch.setattr(live_check, "recent_table", lambda city, now, ps: rows.head(50))  # too little data
    assert live_check.run("delhi")["pm25"]["ok"] is True    # keeps the previous verdict
