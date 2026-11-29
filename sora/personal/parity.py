"""Cases the device's twin (web/src/lib/twin.ts) must reproduce exactly: written to web/scripts/twin_vectors.json,
checked by `npm test` there and kept in sync with this code by tests/test_personal.py."""
import json
from pathlib import Path

import numpy as np
import pandas as pd

from ..mobility import stay_points as sp
from . import closed_loop as cl, patterns, preferences as pf

OUT = Path(__file__).resolve().parents[2] / "web" / "scripts" / "twin_vectors.json"
MONDAY = pd.Timestamp("2026-01-05", tz="Asia/Kolkata").timestamp()


def cases() -> dict:
    rng = np.random.default_rng(7)
    # one day of fixes: 40 min home, a 25-min ride, 60 min college, a 15-min walk, 30 min café
    t0, A, B, C = 1767225600.0, (28.567, 77.243), (28.545, 77.193), (28.548, 77.200)
    fx = []
    def stay(p, a, b):
        fx.extend((s, p[0] + rng.normal(0, 1.5e-4), p[1] + rng.normal(0, 1.5e-4)) for s in np.arange(a, b, 45))
    def move(p, q, a, b):
        fx.extend((s, p[0] + (q[0] - p[0]) * (s - a) / (b - a), p[1] + (q[1] - p[1]) * (s - a) / (b - a)) for s in np.arange(a, b, 60))
    stay(A, t0, t0 + 2400); move(A, B, t0 + 2400, t0 + 3900); stay(B, t0 + 3900, t0 + 7500); move(B, C, t0 + 7500, t0 + 8400); stay(C, t0 + 8400, t0 + 10200)
    fixes = [{"t": round(float(t), 1), "lat": round(float(la), 6), "lon": round(float(lo), 6)} for t, la, lo in fx]
    st = sp.stays([f["t"] for f in fixes], [f["lat"] for f in fixes], [f["lon"] for f in fixes])
    # four weeks of a routine with noise, as stays, for places / trips / predictions
    rows = []
    for d in range(28):
        if d % 7 >= 5:
            continue
        day0 = MONDAY + d * 86400
        j = lambda: float(rng.normal(0, 900))
        rows += [{"start": day0, "end": day0 + 8.5 * 3600 + j(), "lat": A[0], "lon": A[1]},
                 {"start": day0 + 9 * 3600, "end": day0 + 17 * 3600 + j(), "lat": B[0] + rng.normal(0, 3e-4), "lon": B[1]}]
        if d % 7 in (1, 3):
            rows.append({"start": day0 + 17.5 * 3600, "end": day0 + 19 * 3600 + j(), "lat": C[0], "lon": C[1] + rng.normal(0, 3e-4)})
        rows.append({"start": day0 + 19.5 * 3600, "end": day0 + 23 * 3600, "lat": A[0], "lon": A[1]})
    visits = patterns.places(pd.DataFrame(rows))
    tr = patterns.trips(visits, 5.5)
    days = ["2026-01-27", "2026-01-29", "2026-01-30", "2026-02-02"]
    preds = {d: patterns.predict(tr[tr.day < pd.Timestamp(d)], pd.Timestamp(d)) for d in days}
    sets, picks = pf.simulate(1.5, 12, seed=11)
    lp = pf.prior()
    for s, c in zip(sets, picks):
        lp = pf.update(lp, s, c)
    planned = {"dep": 1000.0 * 60, "minutes": 30, "o": [28.6, 77.2], "d": [28.55, 77.19]}
    actual = [{"start": 1009.0 * 60, "end": 1045.0 * 60, "o": [28.6006, 77.2004], "d": [28.5503, 77.1899]}]
    m = cl.match({**planned, "o": tuple(planned["o"]), "d": tuple(planned["d"])}, [{**a, "o": tuple(a["o"]), "d": tuple(a["d"])} for a in actual])
    loop = None
    for _ in range(3):
        loop = cl.update(loop, m)
    return {"fixes": fixes, "stays": [{k: round(v, 6) for k, v in s.items()} for s in st],
            "stays_in": rows, "visits": visits.place.tolist(),
            "trips": [{**r, "day": str(r["day"])[:10]} for r in tr.astype({"from": int, "to": int, "dep": int, "weekday": int}).to_dict("records")],
            "predict": preds, "choices": {"sets": [[list(o) for o in s] for s in sets], "picks": picks, "summary": pf.summary(lp, len(picks))},
            "loop": {"planned": planned, "actual": actual, "match": m, "state": loop, "lead": cl.reminder_lead(loop)}}


def write():
    OUT.write_text(json.dumps(cases(), default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
