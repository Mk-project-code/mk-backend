"""
Real routed ETA + route polyline for live delivery tracking, via Google's
Routes API (the current replacement for the older standalone Directions
API - new Google Cloud projects only offer Routes API, so this targets
that directly rather than the deprecated one) - the first Google Maps
call anywhere in this codebase (geocoding.py's Nominatim lookups are a
different provider with their own quirks, not a pattern to extend here).
Follows the `httpx`-with-timeout convention already used in
app/scraping.py for external HTTP calls, not geocoding.py's raw-urllib
convention, since that one is specifically mirroring Nominatim's own
usage requirements.
"""

import httpx

from app.config import settings

_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
_ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"


class DirectionsUnavailable(Exception):
    """Raised when the Routes API can't be reached or returns no usable
    route - callers fall back to not showing a routed ETA rather than
    fabricating one (same "never fabricate" discipline as every other
    geocoding-dependent feature in this codebase)."""


def get_eta_and_route(origin: tuple[float, float], destination: tuple[float, float]) -> tuple[int, str]:
    """
    Returns (eta_seconds, encoded_polyline) for the fastest current driving
    route. Raises DirectionsUnavailable if `google_maps_api_key` isn't
    configured, the request fails, or Google returns no route - never
    returns a guessed/estimated value under any of those conditions.
    """
    if not settings.google_maps_api_key:
        raise DirectionsUnavailable("GOOGLE_MAPS_API_KEY is not configured")

    body = {
        "origin": {"location": {"latLng": {"latitude": origin[0], "longitude": origin[1]}}},
        "destination": {"location": {"latLng": {"latitude": destination[0], "longitude": destination[1]}}},
        "travelMode": "DRIVE",
    }
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": settings.google_maps_api_key,
        # Routes API returns nothing by default - every field used below
        # must be explicitly requested via this field mask.
        "X-Goog-FieldMask": "routes.duration,routes.polyline.encodedPolyline",
    }
    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            response = client.post(_ROUTES_URL, json=body, headers=headers)
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise DirectionsUnavailable("Couldn't reach the Routes API") from exc

    routes = data.get("routes") or []
    if not routes:
        raise DirectionsUnavailable("No route found")

    route = routes[0]
    # Routes API returns duration as a string like "1234s", not a number.
    eta_seconds = int(str(route["duration"]).rstrip("s"))
    polyline = route["polyline"]["encodedPolyline"]
    return eta_seconds, polyline
