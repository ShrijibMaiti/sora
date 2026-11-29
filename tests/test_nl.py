"""Typed-in plans (sora/assistant/nl_interface.py, POST /api/parse): a parser fills the form, never invents places."""
from fastapi.testclient import TestClient

from sora.api.main import app
from sora.assistant import nl_interface as nl

client = TestClient(app)
KNOWN = {"home": "lajpat", "college": "iitd"}


def test_a_typed_day_becomes_stops():
    r = nl.parse("delhi", "home till 8:30, college 9 to 5, Connaught Place at 6 for an hour, then home", KNOWN)
    assert r["kind"] == "day" and not r["unresolved"]
    home, college, cp, back = r["day"]
    assert home["place"] == "lajpat" and home["before"] == "08:30" and home["activity"] == "rest"
    assert college["place"] == "iitd" and (college["after"], college["before"], college["duration_min"]) == ("09:00", "17:00", 480)
    assert cp["place"] == "cp" and cp["after"] == "18:00" and cp["duration_min"] == 60     # "6" after 17:00 is the evening
    assert back["place"] == "lajpat"


def test_trip_and_what_cannot_be_placed():
    r = nl.parse("delhi", "from college to Connaught Place at 8:15 am by metro", KNOWN)
    assert r["kind"] == "trip" and r["trip"] == {"origin": "iitd", "dest": "cp", "dep": "08:15", "mode": "metro"}
    r = nl.parse("delhi", "home till 8, zzqxv at 9", KNOWN)
    assert r["unresolved"] == ["zzqxv at 9"] and len(r["day"]) == 1                     # never guessed
    assert nl.parse("delhi", "gym at 7 pm for 45 min", {"gym": "hkv"})["day"][0] | {} == {
        "name": "Gym", "place": "hkv", "building": "naturally_ventilated", "activity": "high", "after": "19:00", "duration_min": 45}


def test_api_parse_contract():
    r = client.post("/api/parse", json={"city": "delhi", "text": "college 9 to 5", "known": KNOWN})
    assert r.status_code == 200 and r.json()["day"][0]["place"] == "iitd"
    assert client.post("/api/parse", json={"city": "delhi", "text": ""}).status_code == 400
