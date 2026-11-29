"""Travel mode from phone GPS (notebook 04): walk / cycle / bus / car / rail, for on-device trip recording.

Trained on GeoLife 1.3 (Microsoft Research: 69 people labelled their trips, Beijing 2007–2012), then run in the
browser (web/src/lib/track.ts). Two things keep training and the phone consistent:
- fixes are thinned with the phone's own rule (keep one every 30 s or 25 m, track.ts `keep`), so the model learns
  from what the phone records, not GeoLife's 1–5 s logging;
- features are computed by the same formulas here and in track.ts (`modeFeatures`), checked by shared test vectors
  (web/scripts/mode_vectors.json).
A move is cut into WINDOW_S windows, each classified, so a walk to the bus stop and the ride are told apart.
shortcut: Beijing data — Delhi's autos and two-wheelers aren't in it ("car" covers car/taxi; an auto will mostly
look like one); a Delhi-labelled set would fix that.
"""
import io
import json
import math
import zipfile
from pathlib import PurePosixPath

import numpy as np
import pandas as pd

R = 6371e3
WINDOW_S, MIN_WINDOW_S = 600, 240   # classify 10-minute windows; a tail shorter than 4 min joins the previous one
MIN_FIXES = 4
KEEP_S, KEEP_M = 30, 25             # the phone's thinning rule (track.ts keep)
# GeoLife label → Sora class (airplane, boat, run, motorcycle are too rare or irrelevant)
CLASSES = ("walk", "cycle", "bus", "car", "rail")
LABELS = {"walk": "walk", "bike": "cycle", "bus": "bus", "car": "car", "taxi": "car", "subway": "rail", "train": "rail",
          "railway": "rail"}
FEATURES = ("speed_p10", "speed_p50", "speed_p90", "speed_max", "speed_mean", "accel_p50", "accel_p90",
            "stop_share", "turn_per_km", "straightness")


def _xy(lat, lon, lat0):
    """Local metres, the same equirectangular projection as track.ts `metres`."""
    return (np.asarray(lon, float) * math.pi / 180 * math.cos(lat0 * math.pi / 180) * R,
            np.asarray(lat, float) * math.pi / 180 * R)


def pair_metres(lat, lon):
    """Distance between consecutive fixes, exactly as track.ts metres() (mean latitude of each pair)."""
    lat, lon = np.asarray(lat, float), np.asarray(lon, float)
    r = math.pi / 180
    x = (lon[1:] - lon[:-1]) * r * np.cos((lat[1:] + lat[:-1]) / 2 * r)
    y = (lat[1:] - lat[:-1]) * r
    return R * np.hypot(x, y)


def keep_mask(t, lat, lon) -> np.ndarray:
    """track.ts keep(): a fix is kept if 30 s or 25 m from the last kept one (GeoLife has no accuracy field)."""
    t, lat, lon = np.asarray(t, float), np.asarray(lat, float), np.asarray(lon, float)
    keep = np.zeros(len(t), bool)
    last = None
    for i in range(len(t)):
        if last is None:
            keep[i], last = True, i
            continue
        r = math.pi / 180
        d = R * math.hypot((lon[i] - lon[last]) * r * math.cos((lat[i] + lat[last]) / 2 * r), (lat[i] - lat[last]) * r)
        if t[i] - t[last] >= KEEP_S or d >= KEEP_M:
            keep[i], last = True, i
    return keep


def quantile(a, q):
    """Linear-interpolation quantile (numpy's default), mirrored in track.ts."""
    return float(np.quantile(np.asarray(a, float), q)) if len(a) else 0.0


def features(t, lat, lon) -> dict:
    """Window features from thinned fixes (t in seconds). Mirrors track.ts modeFeatures()."""
    t, lat, lon = np.asarray(t, float), np.asarray(lat, float), np.asarray(lon, float)
    dt = np.diff(t)
    ok = dt > 0
    d = pair_metres(lat, lon)[ok]
    dt = dt[ok]
    v = d / dt * 3.6  # km/h per pair
    mid = (t[1:] + t[:-1])[ok] / 2
    acc = np.abs(np.diff(v)) / (np.diff(mid) / 60) if len(v) > 1 else np.zeros(0)  # km/h per minute
    lat0 = float(lat.mean())
    x, y = _xy(lat, lon, lat0)
    mx, my = np.diff(x)[ok], np.diff(y)[ok]
    moving = d > 10
    head = np.degrees(np.arctan2(mx[moving], my[moving]))
    turn = np.abs((np.diff(head) + 180) % 360 - 180) if len(head) > 1 else np.zeros(0)
    path = d.sum()
    net = math.hypot(x[-1] - x[0], y[-1] - y[0])
    return {
        "speed_p10": quantile(v, 0.1), "speed_p50": quantile(v, 0.5), "speed_p90": quantile(v, 0.9),
        "speed_max": float(v.max()) if len(v) else 0.0, "speed_mean": float(path / dt.sum() * 3.6) if dt.sum() else 0.0,
        "accel_p50": quantile(acc, 0.5), "accel_p90": quantile(acc, 0.9),
        "stop_share": float(dt[v < 2].sum() / dt.sum()) if dt.sum() else 0.0,
        "turn_per_km": float(turn.sum() / max(path / 1000, 0.05)), "straightness": float(net / path) if path else 0.0,
    }


def windows(t) -> list[tuple[int, int]]:
    """Index ranges [a, b) of WINDOW_S windows over sorted times; a short tail joins the previous window."""
    t = np.asarray(t, float)
    if not len(t):
        return []
    cuts, a = [], 0
    for i in range(1, len(t)):
        if t[i] - t[a] >= WINDOW_S:
            cuts.append((a, i))
            a = i
    if cuts and t[-1] - t[a] < MIN_WINDOW_S:
        cuts[-1] = (cuts[-1][0], len(t))
    else:
        cuts.append((a, len(t)))
    return cuts


# ---- GeoLife ---------------------------------------------------------------------------------------------------

def _unix(ts: pd.Series) -> pd.Series:
    """Seconds since 1970, whatever unit pandas parsed to (ns in pandas 2, often µs in pandas 3)."""
    return ts.astype("datetime64[s]").astype("int64")


def read_geolife(zip_path) -> pd.DataFrame:
    """Labelled points from the GeoLife 1.3 zip: user, t (unix s), lat, lon, mode (Sora class). Unlabelled points
    and users without labels.txt are dropped."""
    out = []
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        labels = [n for n in names if n.endswith("labels.txt")]
        for lab in labels:
            user = PurePosixPath(lab).parent.name
            lb = pd.read_csv(io.BytesIO(z.read(lab)), sep="\t")
            lb.columns = ["start", "end", "mode"]
            lb = lb[lb["mode"].isin(LABELS)]
            if lb.empty:
                continue
            lb["start"] = _unix(pd.to_datetime(lb.start, format="%Y/%m/%d %H:%M:%S"))
            lb["end"] = _unix(pd.to_datetime(lb.end, format="%Y/%m/%d %H:%M:%S"))
            pts = []
            for n in names:
                if n.startswith(str(PurePosixPath(lab).parent) + "/Trajectory/") and n.endswith(".plt"):
                    p = pd.read_csv(io.BytesIO(z.read(n)), skiprows=6, header=None, usecols=[0, 1, 5, 6])
                    pts.append(p)
            if not pts:
                continue
            p = pd.concat(pts, ignore_index=True)
            p.columns = ["lat", "lon", "date", "time"]
            p["t"] = _unix(pd.to_datetime(p.date + " " + p.time))
            p = p.drop_duplicates("t").sort_values("t")
            i = np.searchsorted(lb.start.to_numpy(), p.t.to_numpy(), side="right") - 1
            inside = (i >= 0) & (p.t.to_numpy() <= lb.end.to_numpy()[np.clip(i, 0, None)])
            p = p[inside].assign(mode=lb["mode"].map(LABELS).to_numpy()[i[inside]], seg=i[inside], user=user)
            out.append(p[["user", "seg", "t", "lat", "lon", "mode"]])
    return pd.concat(out, ignore_index=True)


def training_windows(points: pd.DataFrame) -> pd.DataFrame:
    """One row per window: user, mode, FEATURES; each labelled segment thinned like the phone, then windowed."""
    rows = []
    for (user, seg), g in points.groupby(["user", "seg"], sort=False):
        k = keep_mask(g.t, g.lat, g.lon)
        t, lat, lon = g.t.to_numpy()[k], g.lat.to_numpy()[k], g.lon.to_numpy()[k]
        mode = g["mode"].iloc[0]
        for a, b in windows(t):
            if b - a >= MIN_FIXES and t[b - 1] - t[a] >= MIN_WINDOW_S / 2:
                rows.append({"user": user, "mode": mode, **features(t[a:b], lat[a:b], lon[a:b])})
    return pd.DataFrame(rows)


# ---- model export (gradient-boosted trees → JSON the browser evaluates) -------------------------------------------

def export_gbm(clf, X_sample: np.ndarray) -> dict:
    """sklearn GradientBoostingClassifier → {classes, features, lr, init, trees[stage][class] = {f, t, l, r, v}}."""
    trees = []
    for stage in clf.estimators_:
        row = []
        for est in stage:
            tr = est.tree_
            row.append({"f": tr.feature.tolist(), "t": np.round(tr.threshold, 6).tolist(),
                        "l": tr.children_left.tolist(), "r": tr.children_right.tolist(),
                        "v": np.round(tr.value[:, 0, 0], 6).tolist()})
        trees.append(row)
    model = {"classes": [str(c) for c in clf.classes_], "features": list(FEATURES), "lr": float(clf.learning_rate),
             "init": [0.0] * len(clf.classes_), "trees": trees}
    raw = clf.decision_function(X_sample[:1])[0]  # the init term, whatever sklearn's version computes it as
    model["init"] = np.round(raw - raw_scores(model, X_sample[:1])[0], 6).tolist()
    return model


def raw_scores(model: dict, X: np.ndarray) -> np.ndarray:
    """(n, K) raw scores, exactly as track.ts classify() computes them."""
    X = np.asarray(X, float)
    out = np.tile(np.asarray(model["init"], float), (len(X), 1))
    for stage in model["trees"]:
        for k, tr in enumerate(stage):
            for i, x in enumerate(X):
                n = 0
                while tr["l"][n] != -1:
                    n = tr["l"][n] if x[tr["f"][n]] <= tr["t"][n] else tr["r"][n]
                out[i, k] += model["lr"] * tr["v"][n]
    return out


def predict(model: dict, X) -> list[str]:
    return [model["classes"][i] for i in raw_scores(model, X).argmax(1)]


def vector_cases(points: pd.DataFrame, model: dict, n: int = 24, seed: int = 0) -> list[dict]:
    """Real thinned GeoLife windows with their features and the model's scores, for the browser parity test
    (web/scripts/track.test.mjs): the TypeScript side must reproduce both."""
    rng = np.random.default_rng(seed)
    segs = list(points.groupby(["user", "seg"], sort=False))
    out = []
    for i in rng.permutation(len(segs)):
        g = segs[i][1]
        k = keep_mask(g.t, g.lat, g.lon)
        t, lat, lon = g.t.to_numpy()[k], g.lat.to_numpy()[k], g.lon.to_numpy()[k]
        w = windows(t)
        if not w or w[0][1] - w[0][0] < MIN_FIXES:
            continue
        a, b = w[0]
        f = features(t[a:b], lat[a:b], lon[a:b])
        x = np.array([[f[c] for c in FEATURES]])
        out.append({"t": (t[a:b] - t[a]).tolist(), "lat": lat[a:b].tolist(), "lon": lon[a:b].tolist(), "label": g["mode"].iloc[0],
                    "features": f, "raw": raw_scores(model, x)[0].round(6).tolist(), "mode": predict(model, x)[0]})
        if len(out) == n:
            break
    return out


def save(model: dict, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(model, separators=(",", ":")), encoding="utf-8")
