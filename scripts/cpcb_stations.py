"""Coordinates for the CPCB stations in Sora's cities, written to sora/data/cpcb_stations.csv (run once; needs a key).

The CPCB downloads (github.com/Vonter/india-cpcb-aqi) name stations but carry no coordinates; OpenAQ mirrors the same
stations with coordinates. Names are matched within each city's box: exact place name first, then a close fuzzy match.

    $env:OPENAQ_API_KEY = "..."   (or setx)
    python scripts/cpcb_stations.py path/to/cpcb.parquet [more.parquet ...]
"""
import csv
import difflib
import os
import re
import sys
from pathlib import Path

import httpx
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sora import config  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "sora" / "data" / "cpcb_stations.csv"


def place(name: str) -> str:
    """'Anand Vihar, New Delhi - DPCC' → 'anand vihar'; 'R K Puram' and 'R.K.Puram' both → 'rk puram'."""
    head = name.split(",")[0].split(" - ")[0].lower()
    head = re.sub(r"\b([a-z])[ .](?=[a-z]\b)", r"\1", head)  # initials: "r k puram" / "r.k.puram" → "rk puram"
    return re.sub(r"[^a-z0-9]+", " ", head).strip()


def operator(name: str) -> str:
    m = re.search(r"-\s*([A-Za-z]+)\s*$", name)
    return m.group(1).upper() if m else ""


def openaq_locations(bbox, key):
    s, w, n, e = bbox
    r = httpx.get("https://api.openaq.org/v3/locations", headers={"X-API-Key": key},
                  params={"bbox": f"{w},{s},{e},{n}", "limit": 1000}, timeout=60)
    r.raise_for_status()
    return r.json()["results"]


def main(paths):
    key = os.environ.get("OPENAQ_API_KEY")
    if not key:
        sys.exit("set OPENAQ_API_KEY")
    names = pd.concat([pd.read_parquet(p, columns=["Station ID", "City", "Station Name"]) for p in paths]).drop_duplicates()
    rows, missing = [], []
    for city_key, city in config.CITIES.items():
        mine = names[names["City"].str.contains(city.name, case=False, na=False)].drop_duplicates("Station ID")
        locs = openaq_locations(city.bbox, key)
        by_place = {}
        for loc in locs:
            by_place.setdefault(place(loc["name"]), []).append(loc)
        for _, st in mine.iterrows():
            p, op = place(st["Station Name"]), operator(st["Station Name"])
            cands = by_place.get(p) or by_place.get(difflib.get_close_matches(p, list(by_place), n=1, cutoff=0.85)[0]
                                                    if difflib.get_close_matches(p, list(by_place), n=1, cutoff=0.85) else "", [])
            if not cands:
                missing.append(f"{city_key}: {st['Station Name']}")
                continue
            loc = next((c for c in cands if operator(c["name"]) == op), cands[0])  # same place, prefer same operator
            rows.append({"station_id": st["Station ID"], "city": city_key, "name": st["Station Name"],
                         "lat": round(loc["coordinates"]["latitude"], 5), "lon": round(loc["coordinates"]["longitude"], 5),
                         "openaq_id": loc["id"], "openaq_name": loc["name"]})
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(sorted(rows, key=lambda r: (r["city"], r["name"])))
    print(f"{len(rows)} stations with coordinates → {OUT}")
    for m in missing:
        print("  no match:", m)


if __name__ == "__main__":
    main(sys.argv[1:])
