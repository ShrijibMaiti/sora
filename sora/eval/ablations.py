"""Ablations (spec §36): what each layer is worth.

Where truth exists the benchmark measures accuracy (field layers at the stations: sora/eval/benchmark.py variants;
travel-mode model on GeoLife: notebook 06). Where it doesn't (the dynamic indoor model has no indoor measurements),
this measures the layer's effect on decisions: how much plan doses move and how often the recommendation changes
when the layer is switched off, on real Delhi trips with today's forecast.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import numpy as np

from ..exposure import dose as dosing
from ..exposure import indoor
from ..field import correction, forecast, point_layers, recent_bias
from ..uncertainty import ensemble

LAYERS = ("correction", "network_bias", "station_layer", "indoor_dynamic")


def steady_weights(h_a, h_b, building, vent_lpm):
    """The indoor model without its lag: indoor air = F_inf × outdoor air, hour by hour."""
    if h_b <= h_a:
        return np.zeros(0), np.zeros(0)
    t = np.arange(h_a, h_b, indoor.STEP_H)
    present = np.clip(np.minimum(t + indoor.STEP_H, h_b) - t, 0, None) * 60
    return t + indoor.STEP_H / 2, present * vent_lpm / 1000 * indoor.f_inf(building)


@contextmanager
def off(*layers):
    """Switch layers off for the duration (forecast and sample caches are dropped on the way in and out)."""
    saved = {"load": correction.load, "factors": recent_bias.factors, "for_ctx": point_layers.for_ctx,
             "weights": dosing.indoor.dose_weights}
    try:
        if "correction" in layers:
            correction.load = lambda city: {}
        if "network_bias" in layers:
            recent_bias.factors = lambda *a, **k: None
        if "station_layer" in layers:
            point_layers.for_ctx = lambda *a, **k: None
        if "indoor_dynamic" in layers:
            dosing.indoor.dose_weights = steady_weights
        forecast._cache.clear()
        ensemble._cache.clear()
        yield
    finally:
        correction.load, recent_bias.factors, point_layers.for_ctx = saved["load"], saved["factors"], saved["for_ctx"]
        dosing.indoor.dose_weights = saved["weights"]
        forecast._cache.clear()
        ensemble._cache.clear()


def plans(city: str, pairs, pollutant: str = "pm25", mode: str = "car_ac", now: datetime | None = None) -> list[dict]:
    """Run the planner for origin/destination pairs, departing 2 h from now ± 1 h; one summary per plan."""
    from ..api.schemas import PlanRequest
    from ..decision import routing
    now = now or datetime.now(timezone.utc)
    dep = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=2)
    out = []
    for o, d in pairs:
        req = PlanRequest(city=city, origin=o, dest=d, mode=mode, planned_departure=dep, earliest=dep - timedelta(hours=1),
                          latest_departure=dep + timedelta(hours=1), max_extra_min=15, origin_building="naturally_ventilated",
                          dest_building="ac_sealed", pollutant=pollutant)
        try:
            r = routing.plan(req)
        except routing.PlanError:
            continue
        b = next(x for x in r["options"] if x["id"] == r["recommended"])
        out.append({"pair": (tuple(o), tuple(d)), "dose": r["baseline"]["dose"]["median"], "rec_departure": b["departure"],
                    "rec_path": tuple(map(tuple, b["path"])), "reliable": r["reliable"],
                    "sources": {x["source"]: x["share"] for x in r.get("uncertainty_sources") or []}})
    return out


def effects(full: list[dict], ablated: list[dict]) -> dict:
    """How much switching a layer off moves doses and changes the recommendation, over the same trips."""
    a = {x["pair"]: x for x in ablated}
    both = [(f, a[f["pair"]]) for f in full if f["pair"] in a]
    if not both:
        return {"n": 0}
    rel = [abs(g["dose"] - f["dose"]) / max(f["dose"], 1e-9) for f, g in both]
    changed = [f["rec_departure"] != g["rec_departure"] or f["rec_path"] != g["rec_path"] for f, g in both]
    flips = [f["reliable"] != g["reliable"] for f, g in both]
    return {"n": len(both), "median_dose_change_pct": round(100 * float(np.median(rel)), 1),
            "p90_dose_change_pct": round(100 * float(np.quantile(rel, 0.9)), 1),
            "recommendation_changed_share": round(float(np.mean(changed)), 3),
            "confidence_flipped_share": round(float(np.mean(flips)), 3)}


def run(city: str, pairs, pollutants=("pm25", "no2"), mode: str = "car_ac", now: datetime | None = None) -> dict:
    """{pollutant: {layer: effects}} for each layer switched off alone."""
    out = {}
    for p in pollutants:
        with off():
            full = plans(city, pairs, p, mode, now)
        out[p] = {}
        for layer in LAYERS:
            with off(layer):
                out[p][layer] = effects(full, plans(city, pairs, p, mode, now))
    return out


def uncertainty_sources(city: str, pairs, pollutants=("pm25", "no2"), mode: str = "car_ac") -> dict:
    """Spec §19.5's research figure: for each pollutant, the median (and spread) over real trips of each source's
    share of the recommended dose's uncertainty (Sobol, uncertainty/sobol.py)."""
    out = {}
    for p in pollutants:
        rows = [x["sources"] for x in plans(city, pairs, p, mode) if x["sources"]]
        keys = sorted({k for r in rows for k in r})
        out[p] = {"trips": len(rows), **{k: {"median": round(float(np.median([r.get(k, 0) for r in rows])), 3),
                                             "p10": round(float(np.quantile([r.get(k, 0) for r in rows], 0.1)), 3),
                                             "p90": round(float(np.quantile([r.get(k, 0) for r in rows], 0.9)), 3)} for k in keys}}
    return out
