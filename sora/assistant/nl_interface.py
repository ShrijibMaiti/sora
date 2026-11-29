"""Typed-in plans (spec §29.5; Wave 3): "home till 8:30, college 9 to 5, gym at 6 for an hour, then home" becomes the
day planner's stops. A parser, not a language model: ADR-014 keeps any language model to an optional interface and
template rules are the default, so this needs no API key and can never invent exposure numbers; it only fills the
form the person then checks. What it can't place is returned as `unresolved`, never guessed.

Clauses split on commas, semicolons, "then", "and then", new lines. In each: times ("at 6", "9 to 5 pm",
"from 9:30 till 17:00", "until 8:30", "by 9", "after 6"), a duration ("for an hour", "for 45 min", "2 hours"), and
the rest names the place: the person's own names first ("home", "college" as the current plan calls them), then the
city's place index (representation/places.py). Hours without am/pm follow the day forward (after a 9 am stop, "5"
is 17:00). A clause "from A to B (at T) (by metro)" alone is a trip.
"""
import re

from ..representation import places

SPLIT = re.compile(r"\s*(?:,|;|\n|\band then\b|\bthen\b|\bafterwards\b)\s*", re.I)
TIME = r"(\d{1,2})(?::|\.)?(\d{2})?\s*(am|pm|a\.m\.|p\.m\.)?"
RANGE = re.compile(rf"(?:from\s+)?{TIME}\s*(?:to|till|until|-|–)\s*{TIME}", re.I)
AT = re.compile(rf"\b(at|by|after|around|from|till|until|before)\s+{TIME}", re.I)
DUR = re.compile(r"\bfor\s+(?:an?\s+)?(half an hour|an hour|hour|(\d+(?:\.\d+)?)\s*(h|hr|hrs|hours?|m|min|mins|minutes?))\b|\b(\d+(?:\.\d+)?)\s*(hours?|hrs?|minutes?|mins?)\b", re.I)
FILLER = re.compile(r"\b(i|i'm|i am|will|be|go|going|head|heading|to|at|the|my|in|back|then|and|stay|staying|spend|am|is|for|a|an|visit|reach|get|leave|from|around|by|till|until|after|before|morning|evening|afternoon|night|day)\b", re.I)
MODES = {"metro": "metro", "train": "metro", "walk": "walk", "walking": "walk", "on foot": "walk", "car": "car_ac", "drive": "car_ac",
         "auto": "auto", "rickshaw": "auto", "bus": "bus", "bike": "two_wheeler", "scooter": "two_wheeler", "cycle": "cycle", "bicycle": "cycle"}
ACTIVITY = [(r"gym|run|jog|football|cricket|tennis|badminton|workout|exercise", "high"), (r"walk|park|market|shop|mall|temple|stroll", "moderate"),
            (r"home|sleep|rest|house|hostel|flat", "rest")]
AC_PLACES = r"office|mall|cinema|hospital|hotel|airport|bank"


def _hm(h, m, ap, prev: int | None) -> int:
    """Minutes of day; without am/pm an hour ≤ 12 is moved to the afternoon if that keeps the day going forward."""
    h, m = int(h), int(m or 0)
    ap = (ap or "").lower().replace(".", "")
    if ap == "pm" and h < 12:
        h += 12
    elif ap == "am" and h == 12:
        h = 0
    elif not ap and prev is not None and h < 12 and h * 60 + m < prev:
        h += 12
    return (h % 24) * 60 + m


def _fmt(mins: int) -> str:
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _duration(text: str) -> int | None:
    m = DUR.search(text)
    if not m:
        return None
    whole = m.group(0).lower()
    if "half an hour" in whole:
        return 30
    if m.group(1) and m.group(1).lower() in ("an hour", "hour"):
        return 60
    num, unit = (m.group(2), m.group(3)) if m.group(2) else (m.group(4), m.group(5))
    return int(round(float(num) * (60 if unit.lower().startswith("h") else 1)))


def _place(city: str, phrase: str, known: dict) -> dict | None:
    key = phrase.lower().strip()
    if not key:
        return None
    for name, pk in known.items():
        if name.lower() == key or re.search(rf"\b{re.escape(name.lower())}\b", key):
            hit = next((p for p in places.index(city) if p["key"] == pk), None)
            return hit or {"key": pk, "name": name.title(), "sub": "", "lat": None, "lon": None, "building": None}
    hits = places.search(city, phrase, limit=1)
    return hits[0] if hits else None


def parse(city: str, text: str, known: dict | None = None) -> dict:
    """{"kind": "day" | "trip", "day": [stop], "trip": {...} | None, "places": [WirePlace], "unresolved": [phrase]}."""
    known = {k.lower(): v for k, v in (known or {}).items()}
    t = text.strip()
    trip = re.match(r"^(?:.*?\b)?from\s+(.+?)\s+to\s+(.+?)(?:\s+(?:at|around|by)\s+" + TIME + r")?(?:\s+(?:by|on|via)\s+(\w+))?\s*$", t, re.I)
    if trip and not SPLIT.search(t):
        o, d = _place(city, trip.group(1), known), _place(city, trip.group(2), known)
        dep = _fmt(_hm(trip.group(3), trip.group(4), trip.group(5), None)) if trip.group(3) else None
        mode = MODES.get((trip.group(6) or "").lower())
        found = [p for p in (o, d) if p]
        return {"kind": "trip", "day": [], "trip": {"origin": o["key"] if o else None, "dest": d["key"] if d else None, "dep": dep, "mode": mode},
                "places": found, "unresolved": [x for x, p in ((trip.group(1), o), (trip.group(2), d)) if not p]}
    stops, found, unresolved, prev = [], [], [], None
    for clause in [c for c in SPLIT.split(t) if c and c.strip()]:
        after = before = None
        r = RANGE.search(clause)
        if r:
            after = _hm(r.group(1), r.group(2), r.group(3) or r.group(6), prev)
            before = _hm(r.group(4), r.group(5), r.group(6), after)
            rest = clause[:r.start()] + " " + clause[r.end():]
        else:
            rest = clause
            for m in AT.finditer(clause):
                v = _hm(m.group(2), m.group(3), m.group(4), prev)
                if m.group(1).lower() in ("till", "until", "before"):
                    before = v
                else:
                    after = v
            rest = AT.sub(" ", rest)
        dur = _duration(rest)
        rest = DUR.sub(" ", rest)
        phrase = re.sub(r"\s+", " ", FILLER.sub(" ", rest)).strip(" .!")
        p = _place(city, phrase, known)
        if p is None:
            unresolved.append(clause.strip())
            continue
        own = any(re.search(r"\b" + re.escape(k) + r"\b", phrase.lower()) for k in known)
        name = phrase[:1].upper() + phrase[1:] if own and phrase else p["name"]  # "home" → "Home"; else the place's own name
        act = next((a for pat, a in ACTIVITY if re.search(pat, phrase + " " + p["name"], re.I)), "light")
        bld = p.get("building") or ("ac_sealed" if re.search(AC_PLACES, phrase + " " + p["name"], re.I) else "naturally_ventilated")
        stop = {"name": name, "place": p["key"], "building": bld, "activity": act}
        if after is not None:
            stop["after"] = _fmt(after)
        if before is not None:
            stop["before"] = _fmt(before)
        if dur is None and after is not None and before is not None:
            dur = (before - after) % 1440
        if dur:
            stop["duration_min"] = dur
        stops.append(stop)
        found.append(p)
        prev = before if before is not None else after if after is not None else prev
    return {"kind": "day", "day": stops, "trip": None, "places": [p for p in found if p.get("lat") is not None], "unresolved": unresolved}
