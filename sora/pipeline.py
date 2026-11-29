"""Hourly cycle (spec §18.2): rebuild each live city's field just after the hour, so requests find it ready.

shortcut: ingest → forecast only (CAMS + stations + fires); QC, assimilation and samples join when the T0 field
model exists. One process; with several API workers each runs its own loop (fine at this size).
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import config
from .field import forecast
from .representation import places, road_graph

log = logging.getLogger("sora.pipeline")
AFTER_HOUR_S = 5
RETRY_S = 300


IN_USE = timedelta(hours=6)


def wanted(now: datetime | None = None) -> list[str]:
    """Cities to refresh this hour: ALWAYS_FRESH, plus live cities someone asked for in the last IN_USE (Open-Meteo's
    free quota is per IP; the others build on their next request)."""
    now = now or datetime.now(timezone.utc)
    return [k for k, c in config.CITIES.items()
            if c.built and (k in config.ALWAYS_FRESH or now - forecast.asked.get(k, now - 2 * IN_USE) <= IN_USE)]


def run_once() -> bool:
    """Refresh the wanted cities; True when all their fields are for the current hour."""
    ok = True
    for key in wanted():
        try:
            forecast.get(key)
            road_graph.get(key)
            places.index(key)  # cached after the first build; first start fetches OSM names (~10 s)
        except Exception:  # keep the loop alive whatever happens; requests report errors themselves
            log.exception("refresh failed for %s", key)
        ok = ok and forecast.is_fresh(key)
    return ok


def loop(stop: threading.Event):
    while True:
        wait = 3600 - time.time() % 3600 + AFTER_HOUR_S if run_once() else RETRY_S
        if stop.wait(wait):
            return
