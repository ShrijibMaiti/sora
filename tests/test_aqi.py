"""India NAQI (sora/field/aqi.py) and GET /api/aqi."""
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from conftest import fake_points
from sora.api.main import app
from sora.data import openmeteo
from sora.field import aqi

client = TestClient(app)


def test_breakpoints_and_bands():
    assert aqi.sub_index("pm25", [0, 30, 60, 90, 120, 250, 380, 1000]).tolist() == [0, 50, 100, 200, 300, 400, 500, 500]
    assert aqi.sub_index("pm10", 175).item() == 150 and aqi.sub_index("co", 2.0).item() == 100
    assert aqi.category([0, 50, 51, 100, 101, 200, 201, 300, 301, 400, 401, 500]).tolist() == [0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5]


def test_daily_averaging_is_24h_or_highest_8h():
    t = pd.date_range("2026-11-28 18:30", periods=24, freq="h", tz="UTC")       # one IST day, 00:00–23:00
    x = np.r_[np.full(16, 10.0), np.full(8, 90.0)]
    _, m24, h = aqi.daily("pm25", x, t)
    _, m8, _ = aqi.daily("o3", x, t)
    assert h.tolist() == [24] and m24[0] == pytest.approx(36.67, abs=0.01) and m8[0] == 90.0


def test_api_aqi_needs_three_pollutants():
    assert client.get("/api/aqi", params={"city": "delhi"}).json()["days"] == []      # synthetic CAMS has PM2.5 only


def test_api_aqi_has_days_categories_and_chances(monkeypatch):
    monkeypatch.setattr(openmeteo, "fetch_points", fake_points(gases={"pm10": 150.0, "nitrogen_dioxide": 60.0, "carbon_monoxide": 1200.0}))
    r = client.get("/api/aqi", params={"city": "delhi"})
    assert r.status_code == 200, r.text
    days = r.json()["days"]
    assert days, "the 72 h forecast covers at least two full IST days"
    for d in days:
        assert abs(sum(d["probabilities"].values()) - 1) < 0.02 and d["category"] in aqi.CATEGORIES
        assert d["aqi"] == max(d["sub_index"].values()) and d["dominant"] in d["sub_index"] and d["hours"] >= aqi.MIN_HOURS
