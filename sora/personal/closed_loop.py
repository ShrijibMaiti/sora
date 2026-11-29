"""Closed loop (spec §27.5; Wave 3): compare what was planned with what the person then did, and learn from the gap.
Mirrored on the device (web/src/lib/twin.ts).

A planned trip (the option they set a reminder for: departure, minutes, origin, destination) is matched with a
recorded trip (between two stays, mobility/stay_points.py) that starts near the origin within ±MATCH_MIN of the
planned departure and ends near the destination. Each match gives a departure delay and a duration ratio; their
moving averages (half-life HALF_LIFE trips) are the person's typical lateness and how their trips compare with the
planner's typical travel times. The device uses the lateness to send reminders that much earlier.
"""
from ..mobility.stay_points import metres

MATCH_MIN = 90
NEAR_M = 500.0
HALF_LIFE = 8
MAX_LEAD_MIN = 20        # a reminder moves at most this much earlier


def match(planned: dict, actual: list[dict]) -> dict | None:
    """planned: {dep (unix s), minutes, o: (lat, lon), d: (lat, lon)}; actual: [{start, end, o, d}] trips."""
    best = None
    for a in actual:
        delay = (a["start"] - planned["dep"]) / 60
        if abs(delay) > MATCH_MIN or metres(*planned["o"], *a["o"]) > NEAR_M or metres(*planned["d"], *a["d"]) > NEAR_M:
            continue
        if best is None or abs(delay) < abs(best["delay_min"]):
            best = {"delay_min": round(delay, 1), "ratio": round((a["end"] - a["start"]) / 60 / max(planned["minutes"], 1), 3)}
    return best


def update(state: dict | None, m: dict) -> dict:
    """Running averages of delay and duration ratio over matched trips."""
    s = dict(state or {"delay_min": 0.0, "ratio": 1.0, "n": 0})
    a = 1 - 0.5 ** (1 / HALF_LIFE) if s["n"] else 1.0
    s["delay_min"] = round((1 - a) * s["delay_min"] + a * m["delay_min"], 2)
    s["ratio"] = round((1 - a) * s["ratio"] + a * m["ratio"], 3)
    s["n"] += 1
    return s


def reminder_lead(state: dict | None) -> float:
    """Minutes to move a reminder earlier: the typical lateness, once seen on 3+ trips, within [0, MAX_LEAD_MIN]."""
    if not state or state.get("n", 0) < 3:
        return 0.0
    return float(min(max(state["delay_min"], 0.0), MAX_LEAD_MIN))
