"""GET /api/cities and GET /api/field (docs/api_contract.md)."""
import httpx
from fastapi import APIRouter

from ... import config
from ...field import forecast
from ..schemas import Pollutant, city_or_fail, fail

router = APIRouter()


def forecast_or_fail(key: str) -> dict:
    try:
        return forecast.get(key)
    except (httpx.HTTPError, ValueError, KeyError):
        fail(503, "upstream", "Forecast data is temporarily unavailable. Try again in a few minutes.")


@router.get("/cities")
def cities():
    return [{
        "key": k, "name": c.name, "built": c.built, "status": "Live" if c.built else "Preview",
        "bbox": list(c.bbox), "route_bbox": list(c.route_bbox), "center": list(c.center), "note": c.note,
    } for k, c in config.CITIES.items()]


@router.get("/field")
def field(city: str, pollutant: Pollutant = "pm25"):
    c = city_or_fail(city)
    f = forecast_or_fail(city)["fields"].get(pollutant)
    if f is None:
        fail(404, "unavailable", f"There is no {pollutant.upper()} forecast for {c.name} right now.")
    return f


@router.get("/aqi")
def aqi_forecast(city: str):
    """India NAQI for the city by IST day, with the chance of each category (spec §18.5, field/aqi.py)."""
    from ...field import aqi
    city_or_fail(city)
    days = aqi.forecast(forecast_or_fail(city)["fields"])
    return {"city": city, "basis": "city mean of the forecast field; CPCB NAQI (2014) breakpoints and averaging", "days": days}
