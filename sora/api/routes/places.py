"""GET /api/places and GET /api/search (docs/api_contract.md)."""
from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from ... import config
from ...representation import places
from ..schemas import city_or_fail

router = APIRouter()


@router.get("/places")
def featured(city: str):
    city_or_fail(city)
    return {"places": places.featured(city), "example": config.EXAMPLES.get(city)}


@router.get("/search")
def search(city: str, q: str = Query(min_length=1, max_length=80)):
    city_or_fail(city)
    return places.search(city, q)


class ParseRequest(BaseModel):
    city: str
    text: str = Field(min_length=1, max_length=600)
    known: dict[str, str] = Field(default_factory=dict, max_length=20)  # the person's own names → place keys


@router.post("/parse")
def parse(body: ParseRequest):
    """A typed day or trip → the planner's form (spec §29.5; assistant/nl_interface.py). Nothing is computed here."""
    from ...assistant import nl_interface
    city_or_fail(body.city)
    return nl_interface.parse(body.city, body.text, body.known)
