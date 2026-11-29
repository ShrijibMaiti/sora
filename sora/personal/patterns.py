"""Personal routine (spec §27.2–27.3; Wave 3): where someone usually goes, when, by weekday. Simple first (ADR-019):
a frequency model, mirrored on the device (web/src/lib/twin.ts) and evaluated here on GeoLife's months-long
trajectories (notebook 10).

- Places: stays (mobility/stay_points.py) within PLACE_M of a place's centre join it (duration-weighted centre).
- Trips: consecutive stays at different places, the departure being the end of the first stay (local time).
- Prediction for a day: each trip (A → B) seen before gets p = share of past active days of the same weekday that had
  it (backing off to weekdays / weekends when there are fewer than MIN_SAME such days), and the median departure.
  Trips with p ≥ P_MIN are the predicted routine ("This is probably your normal Thursday").
"""
import numpy as np
import pandas as pd

PLACE_M = 150.0
MIN_SAME = 3
P_MIN = 0.5
MATCH_MIN = 90          # a predicted and an actual trip match if same places and departures within this


def places(st: pd.DataFrame) -> pd.DataFrame:
    """Stays with a place id (per person), clustered greedily in time order."""
    from ..mobility.stay_points import metres
    ids, centres = [], []                                       # centres: [lat, lon, weight]
    for r in st.itertuples():
        w = max(r.end - r.start, 1.0)
        d = [metres(c[0], c[1], r.lat, r.lon) for c in centres]
        if d and min(d) <= PLACE_M:
            k = int(np.argmin(d))
            c = centres[k]
            c[0], c[1], c[2] = (c[0] * c[2] + r.lat * w) / (c[2] + w), (c[1] * c[2] + r.lon * w) / (c[2] + w), c[2] + w
        else:
            k = len(centres)
            centres.append([r.lat, r.lon, w])
        ids.append(k)
    return st.assign(place=ids)


def trips(st: pd.DataFrame, tz_hours: float) -> pd.DataFrame:
    """Trips between consecutive stays at different places: from, to, dep (local minutes of day), day, weekday."""
    st = st.sort_values("start")
    a, b = st.iloc[:-1].reset_index(drop=True), st.iloc[1:].reset_index(drop=True)
    keep = (a.place.to_numpy() != b.place.to_numpy()) & ((b.start - a.end).to_numpy() <= 3 * 3600)
    dep = pd.to_datetime(a.end[keep] + tz_hours * 3600, unit="s")
    return pd.DataFrame({"from": a.place[keep].to_numpy(), "to": b.place[keep].to_numpy(),
                         "dep": (dep.dt.hour * 60 + dep.dt.minute).to_numpy(), "day": dep.dt.normalize().to_numpy(),
                         "weekday": dep.dt.weekday.to_numpy()})


def _group(wd):
    return np.where(np.asarray(wd) >= 5, "weekend", "weekday")


def predict(history: pd.DataFrame, day: pd.Timestamp, p_min: float = P_MIN) -> list[dict]:
    """Predicted trips for `day` from the trips of earlier days (history: trips() rows before that day)."""
    wd = pd.Timestamp(day).weekday()
    days = history.groupby("day").weekday.first()
    same = days[days == wd].index
    pool = same if len(same) >= MIN_SAME else days[_group(days.to_numpy()) == _group([wd])[0]].index
    if not len(pool):
        return []
    h = history[history.day.isin(pool)]
    out = []
    for (a, b), g in h.groupby(["from", "to"]):
        p = g.day.nunique() / len(pool)
        if p >= p_min:
            out.append({"from": int(a), "to": int(b), "p": round(float(p), 3), "dep": int(np.median(g.dep)),
                        "spread": int(np.subtract(*np.percentile(g.dep, [75, 25]))) if len(g) > 1 else 0})
    return sorted(out, key=lambda x: x["dep"])


def score(pred: list[dict], actual: pd.DataFrame) -> dict:
    """Matches (same from/to, departure within MATCH_MIN): true positives, false positives, misses, departure errors."""
    used, tp, err = set(), 0, []
    for p in pred:
        c = actual[(actual["from"] == p["from"]) & (actual["to"] == p["to"])]
        c = c[~c.index.isin(used)]
        if len(c):
            j = (c.dep - p["dep"]).abs().idxmin()
            if abs(c.dep[j] - p["dep"]) <= MATCH_MIN:
                used.add(j), err.append(abs(c.dep[j] - p["dep"]))
                tp += 1
    return {"tp": tp, "fp": len(pred) - tp, "fn": len(actual) - tp, "dep_err": err}


def evaluate(tr: pd.DataFrame, min_days: int = 28, test_share: float = 0.25, p_min: float = P_MIN) -> dict:
    """Held-out days per person (the last quarter of their active days, each predicted from all days before it):
    the frequency model against 'same as the last active day' and 'same as the last same weekday'."""
    res = {k: {"tp": 0, "fp": 0, "fn": 0, "dep_err": []} for k in ("routine model", "last active day", "last same weekday")}
    people = 0
    for user, t in tr.groupby("user"):
        days = np.sort(t.day.unique())
        if len(days) < min_days:
            continue
        people += 1
        for d in days[int(len(days) * (1 - test_share)):]:
            hist, actual = t[t.day < d], t[t.day == d]
            prev = hist.day.max()
            same = hist[hist.weekday == pd.Timestamp(d).weekday()].day.max() if (hist.weekday == pd.Timestamp(d).weekday()).any() else None
            copy = lambda dd: [{"from": int(r["from"]), "to": int(r["to"]), "dep": int(r.dep)} for _, r in hist[hist.day == dd].iterrows()] if dd is not None else []
            for k, pred in (("routine model", predict(hist, d, p_min)), ("last active day", copy(prev)), ("last same weekday", copy(same))):
                s = score(pred, actual)
                for x in ("tp", "fp", "fn"):
                    res[k][x] += s[x]
                res[k]["dep_err"] += s["dep_err"]
    out = {"people": people}
    for k, r in res.items():
        prec = r["tp"] / max(1, r["tp"] + r["fp"])
        rec = r["tp"] / max(1, r["tp"] + r["fn"])
        out[k] = {"precision": round(prec, 3), "recall": round(rec, 3), "f1": round(2 * prec * rec / max(1e-9, prec + rec), 3),
                  "departure_mae_min": round(float(np.mean(r["dep_err"])), 1) if r["dep_err"] else None, "matched_trips": r["tp"]}
    return out
