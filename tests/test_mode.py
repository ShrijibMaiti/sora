"""Travel-mode inference (sora/mobility/mode_inference.py): thinning, windows, features, model export parity."""
import numpy as np
import pandas as pd
import pytest

from sora.mobility import mode_inference as mi


def track(kmh, minutes, step_s=5, stop_every_s=None, stop_s=0, lat0=28.6, lon0=77.2):
    """Straight eastward track at kmh, optionally stopping (bus-like) for stop_s every stop_every_s."""
    t = np.arange(0, minutes * 60 + 1, step_s, dtype=float)
    moving = np.ones(len(t), bool)
    if stop_every_s:
        moving = (t % stop_every_s) >= stop_s
    dist = np.concatenate([[0], np.cumsum(np.diff(t) * moving[1:] * kmh / 3.6)])
    lon = lon0 + dist / (6371e3 * np.cos(np.radians(lat0))) * 180 / np.pi
    return t, np.full(len(t), lat0), lon


def thinned(*args, **kw):
    t, lat, lon = track(*args, **kw)
    k = mi.keep_mask(t, lat, lon)
    return t[k], lat[k], lon[k]


def test_keep_mask_matches_the_phone_rule():
    t, lat, lon = track(4.8, 10, step_s=1)                   # walking: 25 m every ~19 s → distance rule
    k = mi.keep_mask(t, lat, lon)
    gaps = np.diff(t[k])
    assert 15 <= np.median(gaps) <= 20 and gaps.max() <= 30
    t, lat, lon = track(0.0, 10, step_s=1)                   # standing still → one fix per 30 s
    assert np.all(np.diff(t[mi.keep_mask(t, lat, lon)]) == 30)


def test_windows_cover_everything_and_absorb_a_short_tail():
    t = np.arange(0, 1320, 30.0)                              # 22 min
    w = mi.windows(t)
    assert w[0][0] == 0 and w[-1][1] == len(t) and all(a < b for a, b in w)
    assert len(w) == 2                                        # 10 min + 12 min (the 2-min tail joined)


def test_features_tell_walking_from_a_stopping_bus():
    walk = mi.features(*thinned(4.8, 10))
    bus = mi.features(*thinned(25, 10, stop_every_s=180, stop_s=60))
    assert 4 < walk["speed_p50"] < 5.6 and walk["straightness"] > 0.99 and walk["stop_share"] < 0.05
    assert bus["speed_max"] > 20 and bus["stop_share"] > 0.1 and bus["accel_p90"] > walk["accel_p90"]
    assert list(walk) == list(mi.FEATURES)


def test_exported_trees_reproduce_sklearn():
    from sklearn.ensemble import GradientBoostingClassifier
    rng = np.random.default_rng(0)
    X = rng.normal(size=(300, len(mi.FEATURES)))
    y = np.array(mi.CLASSES)[(X[:, 0] > 0).astype(int) + (X[:, 1] > 0.5).astype(int) * 2]
    clf = GradientBoostingClassifier(n_estimators=15, max_depth=3, random_state=0).fit(X, y)
    model = mi.export_gbm(clf, X)
    assert np.allclose(mi.raw_scores(model, X[:40]), clf.decision_function(X[:40]), atol=1e-4)
    assert mi.predict(model, X[:40]) == list(clf.predict(X[:40]))


@pytest.mark.parametrize("label,sora", [("taxi", "car"), ("subway", "rail"), ("bike", "cycle")])
def test_geolife_labels_map_to_sora_classes(label, sora):
    assert mi.LABELS[label] == sora and sora in mi.CLASSES


def test_read_geolife_labels_points_and_windows(tmp_path):
    import zipfile
    header = "Geolife trajectory\nWGS 84\nAltitude is in Feet\nReserved 3\n0,2,255,My Track,0,0,2,8421376\n0\n"
    lines = []
    for k in range(0, 1800, 5):  # 30 min: walk the first 12 min, then a 25 km/h ride, then an unlabelled minute
        lon = 116.3 + (min(k, 720) * 1.4 + max(k - 720, 0) * 6.9) / 97000
        hh, mm, ss = 8 + k // 3600, (k // 60) % 60, k % 60
        lines.append(f"39.9,{lon:.6f},0,100,0,2008-10-23,{hh:02d}:{mm:02d}:{ss:02d}")
    plt = header + "\n".join(lines) + "\n"
    labels = "Start Time\tEnd Time\tTransportation Mode\n2008/10/23 08:00:00\t2008/10/23 08:11:59\twalk\n" \
             "2008/10/23 08:12:00\t2008/10/23 08:28:59\tbus\n"
    z = tmp_path / "g.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("Geolife Trajectories 1.3/Data/010/labels.txt", labels)
        f.writestr("Geolife Trajectories 1.3/Data/010/Trajectory/20081023080000.plt", plt)
        f.writestr("Geolife Trajectories 1.3/Data/011/Trajectory/20081023080000.plt", plt)  # no labels: skipped
    pts = mi.read_geolife(z)
    assert set(pts.user) == {"010"} and set(pts["mode"]) == {"walk", "bus"}
    assert pts.t.max() <= pd.Timestamp("2008-10-23 08:28:59").timestamp()           # unlabelled tail dropped
    win = mi.training_windows(pts)
    assert set(win["mode"]) == {"walk", "bus"} and win.groupby("mode").speed_p50.median()["bus"] > 15 > win.groupby("mode").speed_p50.median()["walk"]
