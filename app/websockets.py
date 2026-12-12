"""
Live driver-location relay for delivery tracking - the driver app pushes
its position over one WebSocket, this relays it to every customer socket
watching that same delivery. In-memory only, one process (same "single
uvicorn process" assumption app/assignment_scheduler.py already relies
on) - no Redis/pub-sub needed at this scale.

WebSocket auth doesn't flow through FastAPI's normal header-based
Depends() dependencies as cleanly as a REST request (not every client can
set a custom header on the handshake), so the bearer token travels as a
`?token=` query param instead and gets decoded manually here with the
same `decode_access_token` every REST auth dependency already uses -
same JWT, same claims, just read from a different place on the request.
"""

import jwt
from fastapi import WebSocket
from sqlalchemy.orm import Session

from app.models import Driver, User
from app.security import decode_access_token


def authenticate_driver_ws(token: str | None, db: Session) -> Driver | None:
    if not token:
        return None
    try:
        claims = decode_access_token(token)
    except jwt.PyJWTError:
        return None
    if claims.get("typ") != "driver":
        return None
    driver = db.get(Driver, int(claims["sub"]))
    if not driver or driver.account_status == "suspended":
        return None
    return driver


def authenticate_user_ws(token: str | None, db: Session) -> User | None:
    if not token:
        return None
    try:
        claims = decode_access_token(token)
    except jwt.PyJWTError:
        return None
    if claims.get("typ") not in (None, "customer"):
        return None
    user = db.get(User, int(claims["sub"]))
    if not user or user.status == "disabled":
        return None
    return user


class LocationConnectionManager:
    """Keyed by DeliveryAssignment.id - the driver side pushes a point in,
    every registered customer socket for that same assignment gets it
    relayed out. A broadcast target that's gone stale (closed without a
    clean disconnect) is dropped rather than left to error on every
    future tick."""

    def __init__(self) -> None:
        self._customers: dict[int, set[WebSocket]] = {}

    def register_customer(self, assignment_id: int, ws: WebSocket) -> None:
        self._customers.setdefault(assignment_id, set()).add(ws)

    def unregister_customer(self, assignment_id: int, ws: WebSocket) -> None:
        conns = self._customers.get(assignment_id)
        if conns:
            conns.discard(ws)
            if not conns:
                self._customers.pop(assignment_id, None)

    async def broadcast(self, assignment_id: int, message: dict) -> None:
        for ws in list(self._customers.get(assignment_id, ())):
            try:
                await ws.send_json(message)
            except Exception:
                self.unregister_customer(assignment_id, ws)


location_manager = LocationConnectionManager()
