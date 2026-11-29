"""Training-table assembly (sora/data/training.py) on synthetic CPCB rows: no network."""
import numpy as np
import pandas as pd

from sora.data import training


def test_station_list_covers_delhi():
    st = training.stations("delhi")
    assert len(st) >= 35 and st.lat.between(28.3, 29.0).all() and st.lon.between(76.8, 77.5).all()


def test_hourly_obs_averages_cleans_and_widens():
    st = pd.DataFrame({"station_id": ["a", "b"], "lat": [28.6, 28.5], "lon": [77.2, 77.1]})
    t = pd.date_range("2024-01-01", periods=48 * 4, freq="15min", tz="UTC")
    pm = 100 + 20 * np.sin(np.arange(len(t)) / 20)
    raw = pd.concat([
        pd.DataFrame({"Station ID": "a", "Timestamp": t, "PM2.5 (µg/m³)": pm, "CO (mg/m³)": 1.5 + 0.1 * np.cos(np.arange(len(t)))}),
        pd.DataFrame({"Station ID": "b", "Timestamp": t, "PM2.5 (µg/m³)": -5.0, "CO (mg/m³)": np.nan}),  # impossible / missing
    ])
    raw.loc[(raw["Station ID"] == "a") & (raw.Timestamp == t[100]), "PM2.5 (µg/m³)"] = 5000  # unit error
    out = training.hourly_obs(raw, st)
    a = out[out.station == "a"]
    assert len(a) == 49 and a.time.dt.minute.eq(0).all()               # 15-min → hourly (IST half-hour spans 49 UTC hours)
    assert a.time.min() == pd.Timestamp("2023-12-31 18:00", tz="UTC")    # CPCB clocks are IST: 00:00 IST = 18:30 UTC
    assert a.obs_pm25.max() < 200                                        # the 5000 reading went, not the hour
    assert np.isclose(a.obs_co.mean(), 1.5, atol=0.05)                   # CO stays in mg/m³
    assert out[out.station == "b"].obs_pm25.isna().all() or "b" not in set(out.station)  # negatives dropped, not imputed


def test_cams_co_is_converted_to_mg(monkeypatch):
    fake = pd.DataFrame({"station": ["a"], "time": [pd.Timestamp("2024-01-01", tz="UTC")],
                         **{v: [1000.0] for v in training.CAMS.values()}})
    monkeypatch.setattr(training, "_points", lambda *a, **k: fake.copy())
    df = training.cams(None, "2024-01-01", "2024-01-01", None)
    assert df.cams_co.iloc[0] == 1.0 and df.cams_pm25.iloc[0] == 1000.0


def test_openaq_units_match_cpcb():
    from sora.data.openaq import _to_sora_units
    assert _to_sora_units("pm25", "Âµg/mÂ³", [50])[0] == 50
    assert abs(_to_sora_units("no2", "ppb", [10])[0] - 18.82) < 0.01      # 10 ppb NO₂ ≈ 18.8 µg/m³
    assert abs(_to_sora_units("co", "µg/m³", [1500])[0] - 1.5) < 1e-9     # CO in mg/m³, like CPCB
    assert abs(_to_sora_units("co", "ppb", [1000])[0] - 1.1456) < 1e-3
    assert abs(_to_sora_units("o3", "ppm", [0.05])[0] - 98.16) < 0.01
    assert _to_sora_units("pm25", "ppb", [1]) is None                    # no molar mass for particles: skip


def test_openaq_measured_unit_factors_beat_labels(monkeypatch, tmp_path):
    """CPCB gas feeds labelled 'ppb' on OpenAQ carry µg/m³ (mg/m³ for CO): the measured factor wins over the label."""
    from sora.data import openaq
    table = tmp_path / "units.csv"
    table.write_text("openaq_id,station_id,pollutant,units_label,hours,ratio,conversion,factor\n"
                     "1,s1,so2,ppb,700,1.0,same,1.0\n2,s2,so2,ppb,700,1.01,same,1.0\n3,s3,co,ppb,700,0.001,÷1000,0.001\n",
                     encoding="utf-8")
    monkeypatch.setattr(openaq, "UNITS_TABLE", table)
    openaq.unit_factors.cache_clear()
    f = openaq.unit_factors()
    assert f[(1, "so2", "ppb")] == 1.0 and f[("so2", "ppb")] == 1.0     # unmeasured stations: the city's majority
    assert f[(3, "co", "ppb")] == 0.001
    openaq.unit_factors.cache_clear()
