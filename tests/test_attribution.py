"""Event attribution (sora/events/attribution.py) and innovation episodes / sensor faults (sora/events/episodes.py)."""
import json

import numpy as np
import pandas as pd

from sora.events import attribution, detect, episodes
from sora.field import recent_bias
from test_physics import toy_grid


def test_drivers_split_and_the_weather_factor():
    g = toy_grid(days=20)
    S_city, S_fire = np.zeros((6, 7)), np.zeros((6, 7))
    S_city[2, 3], S_fire[4, 1] = 3000.0, 800.0
    seasons = ("winter", "pre-monsoon", "monsoon", "post-monsoon")
    post = {"prior_flux_ug_m2_h": {"road transport": S_city, "residential": 0 * S_city, "power and industry": 0 * S_city,
                                   "other": 0 * S_city, "crop burning": S_fire},
            "alpha": {k: {s: {"scale": 1.0} for s in seasons} for k in ("road transport", "residential", "power and industry", "other", "crop burning")},
            "background_ug_m3": {s: 40.0 for s in seasons}}
    clim = {s: [2000.0] * 24 for s in seasons}                               # a deep "typical" layer
    days = attribution.run(g, post, clim, np.array([28.8]), np.array([77.2]))
    assert len(days) >= 18
    for d in days:
        assert abs(sum(d["shares"].values()) - 1) < 0.01 and d["shallow_layer_factor"] > 1   # shallower than typical
    ev = attribution.as_events(days[:2])
    assert ev[0]["kind"] == "drivers" and "Local sources" in ev[0]["body"] and ev[0]["severity"] == "info"


def test_episode_needs_the_whole_network_and_a_fault_is_one_station():
    rng = np.random.default_rng(0)
    Z = rng.normal(0, 0.5, (30, 10))
    Z[10:15] += 3.0                                                          # every station off for 5 hours
    Z[20:26, 3] += 8.0                                                       # one station alone for 6 hours
    eps = episodes.episodes(Z)
    assert len(eps) == 1 and eps[0]["start"] == 10 and eps[0]["end"] == 15 and eps[0]["sign"] == 1
    gappy = Z.copy()
    gappy[:, 6:] = np.nan                                                    # 4 of 10 stations not reporting
    assert len(episodes.episodes(gappy)) == 1                                # agreement among those that report
    lat = 28.5 + 0.1 * np.arange(10)                                         # 11 km apart: no neighbours
    D = np.abs(lat[:, None] - lat[None, :]) * 111.32
    F = episodes.faults(Z, D)
    assert F[20:26, 3].all() and F.sum() == 6
    D2 = D.copy()
    D2[3, 4] = D2[4, 3] = 1.0                                                # a neighbour that sees it too
    Z2 = Z.copy()
    Z2[20:26, 4] += 8.0
    assert not episodes.faults(Z2, D2)[20:26, 3].any()                       # a shared local event, not a fault


def test_live_episodes_and_faulty_stations_leave_the_layer(tmp_path):
    now = pd.Timestamp.now(tz="UTC").floor("h")
    times = [(now - pd.Timedelta(hours=k)).isoformat() for k in (3, 2, 1, 0)]
    meta = {"local_bias": {"cams": {"use": True, "half_life_h": 6, "length_km": 0.5, "shrink": 0.1, "rho": 0.99}}}
    stations = {f"s{i}": {"lat": 28.5 + 0.05 * i, "lon": 77.2, "e": 0.1 * i, "hour": times[-1]} for i in range(7)}
    state = {"pollutants": {"pm25": {"cams": {"stations": stations}}},
             "innovations": {"pm25": {"times": times, "faults": ["s6"],
                                      "episodes": [{"start": times[0], "end": times[-1], "sign": 1, "median_z": 2.1, "share": 0.8}]}}}
    (tmp_path / "recent_bias_delhi.json").write_text(json.dumps(state))
    ev = detect.live_episodes("delhi")
    assert len(ev) == 1 and ev[0]["kind"] == "episode" and ev[0]["end"] is None and "above" in ev[0]["title"]
    loc = recent_bias.local_state("delhi", "pm25", "cams", meta, now.timestamp())
    assert len(loc["anomaly"]) == 6                                         # the faulty station is left out
