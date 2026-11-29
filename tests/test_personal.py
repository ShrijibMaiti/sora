"""Personal twin (sora/personal, sora/mobility/stay_points.py): stays, routine prediction, learned trade-off, closed loop,
and the planner honouring a person's trade-off."""
import numpy as np
import pandas as pd
import pytest

from sora.mobility import stay_points as sp
from sora.personal import closed_loop as cl, patterns, preferences as pf

HOME, COLLEGE, GYM = (28.60, 77.20), (28.55, 77.19), (28.57, 77.23)


def track(day0, plan, rng):
    """Fixes every 60 s for a day: stays at places (with GPS jitter) and straight-line moves between them."""
    t, lat, lon = [], [], []
    for (a, b, pa), nxt in zip(plan, plan[1:] + [None]):
        for s in np.arange(a, b, 60):                                     # stay at pa from a to b (seconds into the day)
            t.append(day0 + s), lat.append(pa[0] + rng.normal(0, 2e-4)), lon.append(pa[1] + rng.normal(0, 2e-4))
        if nxt:
            for f in np.linspace(0, 1, 20)[1:-1]:                         # 20-minute move
                t.append(day0 + b + f * (nxt[0] - b)), lat.append(pa[0] + f * (nxt[2][0] - pa[0])), lon.append(pa[1] + f * (nxt[2][1] - pa[1]))
    return t, lat, lon


def routine(weeks=8, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(weeks * 7):
        day0 = pd.Timestamp("2025-01-06", tz="UTC").timestamp() + d * 86400 - 5.5 * 3600   # IST midnight (a Monday)
        wd = d % 7
        if wd >= 5:
            continue
        j = lambda: rng.normal(0, 600)
        plan = [(0, 8.5 * 3600 + j(), HOME), (8.5 * 3600 + 1200, 17 * 3600 + j(), COLLEGE)]
        plan += [(17 * 3600 + 1200, 19 * 3600 + j(), GYM), (19 * 3600 + 1200, 86000, HOME)] if wd == 3 else [(17 * 3600 + 1200, 86000, HOME)]
        t, la, lo = track(day0, plan, rng)
        rows += [dict(s, user="u") for s in sp.stays(t, la, lo)]
    return pd.DataFrame(rows)


def test_stays_and_places():
    st = routine(weeks=1)
    assert len(st) == 5 * 3 + 1                                               # three stays a day, gym on Thursday
    pl = patterns.places(st)
    assert pl.place.nunique() == 3


def test_routine_prediction_knows_thursdays():
    st = patterns.places(routine(weeks=8))
    tr = patterns.trips(st, 5.5)
    thursday = tr[tr.weekday == 3].day.max()
    pred = patterns.predict(tr[tr.day < thursday], thursday)
    home = st.place.iloc[0]
    assert len(pred) == 3 and pred[0]["from"] == home and abs(pred[0]["dep"] - 8.5 * 60) < 30
    tuesday = tr[tr.weekday == 1].day.max()
    assert len(patterns.predict(tr[tr.day < tuesday], tuesday)) == 2          # no gym on Tuesdays
    ev = patterns.evaluate(tr.assign(user="u"), min_days=20)
    assert ev["routine model"]["f1"] > 0.9 and ev["routine model"]["f1"] > ev["last active day"]["f1"]


def test_trade_off_is_learned_from_choices():
    sets, picks = pf.simulate(2.0, 60, seed=3)
    lp = pf.prior()
    for s, c in zip(sets, picks):
        lp = pf.update(lp, s, c)
    est = pf.summary(lp, 60)
    assert est["use"] and 1.2 < est["kappa"] < 3.3 and est["lo"] < 2.0 < est["hi"]
    assert pf.time_weight(0.67, 15) == pytest.approx(0.1, abs=0.001) and pf.time_weight(100, 15) == 0.5


def test_closed_loop_learns_lateness():
    planned = {"dep": 1000.0 * 60, "minutes": 30, "o": HOME, "d": COLLEGE}
    actual = [{"start": 1012.0 * 60, "end": 1048.0 * 60, "o": (28.6005, 77.2003), "d": (28.5502, 77.1898)},
              {"start": 1005.0 * 60, "end": 1030.0 * 60, "o": GYM, "d": HOME}]
    m = cl.match(planned, actual)
    assert m == {"delay_min": 12.0, "ratio": 1.2}
    s = None
    for _ in range(4):
        s = cl.update(s, m)
    assert s["n"] == 4 and s["delay_min"] == pytest.approx(12) and cl.reminder_lead(s) == 12
    assert cl.reminder_lead(cl.update(None, m)) == 0                           # one trip isn't a habit


def test_planner_uses_a_persons_trade_off():
    from test_decision import client, plan_body
    body = plan_body(win_min=120)
    hurried = client.post("/api/plan", json={**body, "exposure_pct_per_min": 8.0}).json()
    patient = client.post("/api/plan", json={**body, "exposure_pct_per_min": 0.05}).json()
    b = lambda r: next(o for o in r["options"] if o["id"] == "B")
    assert b(hurried)["extra_min"] <= b(patient)["extra_min"]
    assert client.post("/api/plan", json={**body, "exposure_pct_per_min": -1}).status_code == 400   # contract: invalid


def test_device_vectors_are_in_sync_with_this_code():
    """web/scripts/twin_vectors.json (checked by npm test against twin.ts) must be what this code produces."""
    import json
    from sora.personal import parity
    want = json.loads(json.dumps(parity.cases(), default=lambda o: o.item() if hasattr(o, "item") else str(o)))
    assert json.loads(parity.OUT.read_text(encoding="utf-8")) == want, "run: python -c 'from sora.personal import parity; parity.write()'"
