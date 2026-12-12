"""
Delivery service area: MontKailash only delivers within a fixed radius of
the fulfilling store (see SavedAddress/Order in models.py). Shared by
routers/addresses.py (the saved address book) and routers/orders.py
(checkout) so both enforce the exact same rule against the exact same
coordinates, rather than drifting apart.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from fastapi import HTTPException

from app.geocoding import POSTAL_CODE_RE, GeocodingUnavailable, haversine_km, normalize_postal_code, resolve_postal_code_coords
from app.models import Store

MAX_DELIVERY_RADIUS_KM = 30


def validate_delivery_radius(db: Session, postal_code: str, store: Store | None = None) -> None:
    """
    Raises HTTPException(422) if `postal_code` is outside
    MAX_DELIVERY_RADIUS_KM of `store` - or, when `store` is None (the
    saved-address book isn't tied to one specific store), outside that
    radius of every store that has known coordinates. A postal code that
    can't be validated at all (bad format, not found, geocoding
    unreachable) is rejected rather than silently let through, since this
    is a hard business rule, not a courtesy estimate.
    """
    key = normalize_postal_code(postal_code)
    if not POSTAL_CODE_RE.match(key):
        raise HTTPException(status_code=422, detail="That doesn't look like a Canadian postal code")

    try:
        coords = resolve_postal_code_coords(db, key)
    except GeocodingUnavailable as exc:
        raise HTTPException(status_code=502, detail="Couldn't verify that address right now - try again shortly") from exc
    if not coords:
        raise HTTPException(status_code=422, detail="Couldn't locate that postal code")
    lat, lng = coords

    candidate_stores = [store] if store is not None else db.scalars(select(Store)).all()
    reachable = [s for s in candidate_stores if s.latitude is not None and s.longitude is not None]
    if not reachable:
        # No store has coordinates to check against - fail open rather than
        # block every delivery because of a data-entry gap unrelated to the
        # customer's own address.
        return

    nearest_km = min(haversine_km(float(s.latitude), float(s.longitude), lat, lng) for s in reachable)
    if nearest_km > MAX_DELIVERY_RADIUS_KM:
        raise HTTPException(
            status_code=422,
            detail=f"Sorry, that address is outside our {MAX_DELIVERY_RADIUS_KM}km delivery area.",
        )
