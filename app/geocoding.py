"""
Shared low-level Nominatim (OpenStreetMap) geocoding call, used by both
routers/geocode.py's postal-code lookup (customer-facing "search distance")
and routers/admin.py's city-name lookup (the "top ordered items near a
city" report). Each caller owns its own cache table (PostalGeocode /
CityGeocode) and query-shaping (postalcode= vs q=), since the two key
spaces (postal codes vs. free-text place names) aren't interchangeable -
this module only knows how to call Nominatim and parse a result.

stdlib `urllib.request` rather than adding an HTTP client dependency -
see geocode.py's original docstring for why.
"""

import json
import math
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

import certifi

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "MontKailashStorefront/1.0 (dev; no contact configured)"
REQUEST_TIMEOUT_SECONDS = 5

# Explicit CA bundle (certifi's, not whatever the OS/Python install
# happens to trust) - some local dev machines' Python has no system CA
# bundle wired up at all, which otherwise fails every live Nominatim call
# with a silent-looking SSLCertVerificationError (surfaces here as a
# GeocodingUnavailable, same as a real network outage would).
_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())

# Applied to the already-normalized (whitespace-stripped, uppercased) code -
# so "L7R 2K3", "l7r2k3", "L7R  2K3" etc. all validate identically, rather
# than requiring one specific spacing. Shared by routers/geocode.py and
# app/delivery.py so both agree on what a valid Canadian postal code looks
# like.
POSTAL_CODE_RE = re.compile(r"^[A-Z]\d[A-Z]\d[A-Z]\d$")


def normalize_postal_code(postal_code: str) -> str:
    """Accepts either "A1A 1A1" or "A1A1A1" (any/no whitespace, any case) -
    both are standardized to the same unspaced uppercase DB key."""
    return re.sub(r"\s+", "", postal_code.upper().strip())


class GeocodingUnavailable(Exception):
    """Nominatim couldn't be reached (network/timeout/bad response)."""


def nominatim_lookup(params: dict) -> tuple[float, float] | None:
    """
    Calls Nominatim's /search with the given query params (merged with
    format=json&limit=1) plus a real User-Agent per its usage policy.
    Returns (latitude, longitude) for the first match, or None when
    Nominatim genuinely found nothing - never a fabricated/estimated
    location. Raises GeocodingUnavailable if the service can't be reached
    at all, distinct from "found nothing" so callers can return an honest
    404 vs. a 502.
    """
    query = {**params, "format": "json", "limit": 1}
    request = urllib.request.Request(
        f"{NOMINATIM_URL}?{urllib.parse.urlencode(query)}", headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS, context=_SSL_CONTEXT) as response:
            results = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise GeocodingUnavailable(str(exc)) from exc

    if not results:
        return None
    return float(results[0]["lat"]), float(results[0]["lon"])


# A generous bounding box around the one real store (Burlington, ON - see
# mk-frontend/lib/stores.js's STORES) used to bias free-text address
# search toward local results (e.g. typing "King St" should surface
# Burlington's before some unrelated King St elsewhere). Soft bias, not a
# hard restriction (nominatim_search_addresses passes bounded=0) - the
# real 30km enforcement happens at save/checkout time via
# app/delivery.py's validate_delivery_radius regardless of what this
# returns. Revisit with a per-store viewbox if a second real store is
# ever added somewhere else in the province.
_SEARCH_BIAS_VIEWBOX = "-80.3,43.0,-79.3,43.7"  # left,top,right,bottom


def nominatim_search_addresses(query: str, limit: int = 5) -> list[dict]:
    """
    Free-text address search (not a postal-code lookup) for autofill-as-
    you-type - the frontend is responsible for debouncing calls to this,
    per Nominatim's usage policy. Returns a list of {address,
    postal_code, latitude, longitude} dicts, cheapest-shaped-first;
    `postal_code` is None when Nominatim's result didn't include one
    (common for a house-number-only match) - the caller still needs the
    customer to confirm/enter it themselves in that case.
    """
    left, top, right, bottom = _SEARCH_BIAS_VIEWBOX.split(",")
    query_params = {
        "q": query,
        "format": "json",
        "addressdetails": 1,
        "countrycodes": "ca",
        "viewbox": f"{left},{top},{right},{bottom}",
        "bounded": 0,
        "limit": limit,
    }
    request = urllib.request.Request(
        f"{NOMINATIM_URL}?{urllib.parse.urlencode(query_params)}", headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS, context=_SSL_CONTEXT) as response:
            results = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise GeocodingUnavailable(str(exc)) from exc

    suggestions = []
    for r in results:
        addr = r.get("address", {})
        house_number = addr.get("house_number")
        road = addr.get("road")
        if house_number and road:
            street = f"{house_number} {road}"
        else:
            street = road or r.get("display_name", "").split(",")[0]
        city = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("municipality")
        full = f"{street}, {city}" if city and city not in street else street
        suggestions.append(
            {
                "address": full,
                "postal_code": addr.get("postcode"),
                "latitude": float(r["lat"]),
                "longitude": float(r["lon"]),
            }
        )
    return suggestions


def resolve_postal_code_coords(db, key: str) -> tuple[float, float] | None:
    """
    The same 3-tier lookup routers/geocode.py's endpoint exposes over HTTP
    (PostalGeocode cache -> CanadaPostalCode bulk table -> live Nominatim,
    cached on success), pulled out here so other backend code (delivery
    radius validation) can resolve a postal code without an internal HTTP
    round-trip. `key` must already be normalized (see geocode.py's
    _normalize) - this has no opinion on input formatting.

    Returns None only for "no coordinates found anywhere" - raises
    GeocodingUnavailable if Nominatim itself couldn't be reached, same
    distinction the HTTP endpoint makes.
    """
    from app.models import CanadaPostalCode, PostalGeocode  # local import avoids a circular import with models.py

    cached = db.get(PostalGeocode, key)
    if cached:
        return (float(cached.latitude), float(cached.longitude))

    reference = db.get(CanadaPostalCode, key)
    if reference:
        return (float(reference.latitude), float(reference.longitude))

    found = nominatim_lookup({"postalcode": key, "country": "Canada"})
    if not found:
        return None

    latitude, longitude = found
    db.add(PostalGeocode(postal_code=key, latitude=latitude, longitude=longitude))
    db.commit()
    return (latitude, longitude)


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in km - shared by routers/products.py's market
    endpoint and routers/admin.py's "top ordered items near a city" report,
    so the two features measure "nearby" the same way."""
    r = 6371.0  # Earth radius, km
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
