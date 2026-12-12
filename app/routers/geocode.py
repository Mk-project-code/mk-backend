"""
Turns a written postal code into real coordinates (+ city/province where
known), so "search distance in km" (GET /products/{id}/market's
lat/lng/radius_km params) has something real to measure from. The actual
coordinate lookup (cache -> bulk reference table -> live Nominatim) lives
in app/geocoding.py's resolve_postal_code_coords, shared with the delivery
radius check in app/delivery.py - this module adds city/province (always
from CanadaPostalCode, independent of which tier supplied the coordinates)
and HTTP status mapping on top of that.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.geocoding import (
    POSTAL_CODE_RE,
    GeocodingUnavailable,
    nominatim_search_addresses,
    normalize_postal_code,
    resolve_postal_code_coords,
)
from app.models import CanadaPostalCode
from app.schemas import AddressSearchResponse, GeocodeResponse

router = APIRouter(tags=["geocode"])


def _display(key: str) -> str:
    """Canonical "A1A 1A1" display form, regardless of how it was entered -
    how Canada Post itself formats a postal code."""
    return f"{key[:3]} {key[3:]}"


@router.get("/geocode", response_model=GeocodeResponse)
def geocode_postal_code(
    postal_code: str = Query(..., min_length=6, description="Canadian postal code, e.g. 'L7R 2K3' or 'L7R2K3'"),
    db: Session = Depends(get_db),
):
    key = normalize_postal_code(postal_code)
    if not POSTAL_CODE_RE.match(key):
        raise HTTPException(status_code=422, detail="That doesn't look like a Canadian postal code")

    reference = db.get(CanadaPostalCode, key)
    city = reference.city if reference else None
    province = reference.province if reference else None

    try:
        coords = resolve_postal_code_coords(db, key)
    except GeocodingUnavailable as exc:
        raise HTTPException(status_code=502, detail="Couldn't reach the geocoding service - try again shortly") from exc

    if not coords:
        raise HTTPException(status_code=404, detail="Couldn't locate that postal code")

    latitude, longitude = coords
    return GeocodeResponse(postal_code=_display(key), latitude=latitude, longitude=longitude, city=city, province=province)


@router.get("/geocode/search", response_model=AddressSearchResponse)
def search_addresses(
    q: str = Query(..., min_length=3, description="Partial street address to autocomplete, e.g. '123 Main'"),
):
    """
    Autofill-as-you-type for the delivery address fields (account/
    delivery.js, checkout.js, and their mobile-app equivalents) - the
    caller is expected to debounce keystrokes before hitting this, same
    expectation Nominatim's own usage policy places on autocomplete-style
    callers. Results are a UX aid only; the real 30km enforcement happens
    separately at save/checkout time (see app/delivery.py), regardless of
    what's suggested here or whether the customer picks a suggestion at
    all.
    """
    try:
        results = nominatim_search_addresses(q)
    except GeocodingUnavailable:
        # A down autocomplete shouldn't block typing a plain address by
        # hand - an empty suggestion list degrades gracefully instead of
        # erroring the whole form.
        return AddressSearchResponse(items=[])
    return AddressSearchResponse(items=results)
