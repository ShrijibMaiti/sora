"""Prepare a city's map data before it goes live: road graph, place index, metro lines and main roads, fetched once
from OpenStreetMap (Overpass) into data_cache/. Models come from the notebooks (01–10); this is everything else.

    python scripts/build_city.py delhi
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run from anywhere
from sora import config  # noqa: E402
from sora.representation import places, road_graph, street, transit  # noqa: E402


def build(key: str):
    if key not in config.CITIES:
        sys.exit(f"unknown city {key!r}; configured: {', '.join(config.CITIES)}")
    for name, fn in (("road graph", road_graph.get), ("places", places.index), ("metro", transit.get), ("main roads", street.get)):
        t0 = time.time()
        out = fn(key)
        size = len(out) if hasattr(out, "__len__") else getattr(out, "n", "")
        print(f"{name:10s} ready in {time.time() - t0:5.1f} s {size}")


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else "delhi")
