"""
Driver-facing "Active delivery" flow - Driver App Stage 5. Builds on
Stage 3's DeliveryAssignment ("accepted" means a driver has agreed to
carry this order) to let the driver advance the same Order.status
progress admin.py's advance_delivery already drives for staff - see
app/delivery_status.py's module docstring for why that shared logic
lives in its own neutral module rather than being imported from admin.py
directly (circular import).

The final out_for_delivery -> delivered transition only ever happens as
a side effect of submitting proof of delivery - there's no separate
"just mark delivered" action. id_verified is a driver-asserted checkbox,
not real ID-scanning/age-verification software (see ProofOfDelivery's
own docstring in models.py).
"""

import secrets
from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.blob_storage import upload_proof_of_delivery_photo
from app.database import SessionLocal, get_db
from app.delivery_status import advance_order_status
from app.directions import DirectionsUnavailable, get_eta_and_route
from app.models import DeliveryAssignment, Driver, ProofOfDelivery
from app.routers.driver_auth import require_driver
from app.routers.notifications import notify
from app.routers.orders import STATUS_LABELS
from app.schemas import (
    ActiveDeliveryPublic,
    DeliveryAssignmentOrderSummary,
    DeliveryHistoryRow,
    RegisterDriverPushTokenRequest,
    RoutePublic,
    SubmitProofOfDeliveryRequest,
    UploadDriverDocumentResponse,
)
from app.security import utcnow
from app.websockets import authenticate_driver_ws, location_manager

router = APIRouter(prefix="/driver", tags=["driver"])


def _serialize_active(assignment: DeliveryAssignment) -> ActiveDeliveryPublic:
    order = assignment.order
    return ActiveDeliveryPublic(
        assignment_id=assignment.id,
        order_status=order.status,
        payout_amount=assignment.payout_amount,
        order=DeliveryAssignmentOrderSummary(
            order_number=order.order_number,
            store_name=order.store.name,
            delivery_address=order.delivery_address,
            delivery_postal=order.delivery_postal,
            fulfilment_slot=order.fulfilment_slot,
            delivery_lat=order.delivery_lat,
            delivery_lng=order.delivery_lng,
            store_lat=order.store.latitude,
            store_lng=order.store.longitude,
        ),
    )


def _get_own_accepted_assignment(db: Session, assignment_id: int, driver: Driver) -> DeliveryAssignment:
    assignment = db.get(DeliveryAssignment, assignment_id)
    if not assignment or assignment.driver_id != driver.id or assignment.status != "accepted":
        raise HTTPException(status_code=404, detail="Active delivery not found")
    return assignment


@router.post("/push/register-token")
def register_push_token(
    body: RegisterDriverPushTokenRequest,
    db: Session = Depends(get_db),
    driver: Driver = Depends(require_driver),
):
    """
    Driver App Stage 4 - called on every app launch and on FCM token
    refresh, not just once at signup, since a token can rotate at any
    time. Overwrites unconditionally rather than upserting into a
    separate devices table - a driver only ever has the one phone this
    app runs on, unlike the brand portal's BrandPushSubscription (which
    genuinely needs multiple browsers/devices per account).
    """
    driver.fcm_token = body.token
    db.commit()
    return {"status": "ok"}


@router.get("/deliveries/active", response_model=ActiveDeliveryPublic | None)
def get_active_delivery(db: Session = Depends(get_db), driver: Driver = Depends(require_driver)):
    assignment = db.scalar(
        select(DeliveryAssignment)
        .where(DeliveryAssignment.driver_id == driver.id, DeliveryAssignment.status == "accepted")
        .order_by(DeliveryAssignment.responded_at.desc())
    )
    if not assignment or assignment.order.status == "delivered":
        return None
    return _serialize_active(assignment)


@router.get("/deliveries/{assignment_id}/route", response_model=RoutePublic)
def get_driver_route(
    assignment_id: int,
    lat: float,
    lng: float,
    db: Session = Depends(get_db),
    driver: Driver = Depends(require_driver),
):
    """
    Real routed ETA + polyline for the driver's own in-app map - the
    driver-side counterpart to routers/orders.py's get_order_route.
    Origin is the driver's current position, passed in directly (the
    driver app already has it live from its own GPS stream, no need to
    round-trip through the stored current_lat/lng this same tick wrote).
    404s whenever there's nothing real to route - same "never fabricate"
    rule as the customer-side endpoint.
    """
    assignment = db.get(DeliveryAssignment, assignment_id)
    if not assignment or assignment.driver_id != driver.id or assignment.status != "accepted":
        raise HTTPException(status_code=404, detail="Active delivery not found")
    order = assignment.order
    if order.delivery_lat is None or order.delivery_lng is None:
        raise HTTPException(status_code=404, detail="No route available for this order")

    try:
        eta_seconds, polyline = get_eta_and_route((lat, lng), (float(order.delivery_lat), float(order.delivery_lng)))
    except DirectionsUnavailable as exc:
        raise HTTPException(status_code=502, detail="Couldn't calculate a route right now - try again shortly") from exc
    return RoutePublic(eta_seconds=eta_seconds, polyline=polyline)


@router.get("/deliveries/history", response_model=list[DeliveryHistoryRow])
def get_delivery_history(db: Session = Depends(get_db), driver: Driver = Depends(require_driver)):
    """
    Driver App Stage 7 - completed deliveries only (an "accepted"
    assignment whose order has reached "delivered"). Order.updated_at
    stands in for a delivered-at timestamp - there's no dedicated column
    for it, and a delivery order's updated_at only ever moves forward as
    it progresses, so it's accurate here, not just a convenient stand-in.
    """
    assignments = db.scalars(
        select(DeliveryAssignment)
        .where(DeliveryAssignment.driver_id == driver.id, DeliveryAssignment.status == "accepted")
        .order_by(DeliveryAssignment.responded_at.desc())
    ).all()
    rows = []
    for assignment in assignments:
        order = assignment.order
        if order.status != "delivered":
            continue
        pod = assignment.proof_of_delivery
        rows.append(
            DeliveryHistoryRow(
                order_number=order.order_number,
                store_name=order.store.name,
                delivery_address=order.delivery_address,
                delivered_at=order.updated_at,
                id_verified=pod.id_verified if pod else False,
                payout_amount=assignment.payout_amount,
            )
        )
    return rows


@router.post("/deliveries/{assignment_id}/advance", response_model=ActiveDeliveryPublic)
def advance_delivery_as_driver(
    assignment_id: int, db: Session = Depends(get_db), driver: Driver = Depends(require_driver)
):
    assignment = _get_own_accepted_assignment(db, assignment_id, driver)
    order = assignment.order
    if order.status != "preparing":
        raise HTTPException(
            status_code=400, detail="Already picked up - submit proof of delivery to finish this delivery."
        )
    advance_order_status(order)  # preparing -> out_for_delivery
    db.commit()
    db.refresh(assignment)
    return _serialize_active(assignment)


@router.websocket("/deliveries/{assignment_id}/location-stream")
async def stream_driver_location(websocket: WebSocket, assignment_id: int):
    """
    Live location tracking - the driver app opens this once an assignment
    is accepted and pushes `{"lat": ..., "lng": ...}` on every GPS update;
    each point is persisted (DeliveryAssignment.current_lat/lng, so a
    reconnecting customer or a REST fallback always has a last-known
    position) and relayed to any customer socket watching this same
    assignment (app/websockets.py's connection manager). See that module's
    own docstring for why the bearer token arrives as a `?token=` query
    param instead of a header on this one endpoint.

    A short-lived session per message (not the one long-lived connection
    for the whole socket's life) - this connection can stay open for the
    entire out-for-delivery leg, holding one Session open that whole time
    would be a real connection-pool leak risk.
    """
    token = websocket.query_params.get("token")
    with SessionLocal() as db:
        driver = authenticate_driver_ws(token, db)
        assignment = db.get(DeliveryAssignment, assignment_id) if driver else None
        if not driver or not assignment or assignment.driver_id != driver.id or assignment.status != "accepted":
            await websocket.close(code=4401)
            return

    await websocket.accept()
    try:
        while True:
            data = await websocket.receive_json()
            try:
                lat = Decimal(str(data["lat"]))
                lng = Decimal(str(data["lng"]))
            except (KeyError, TypeError, ValueError):
                continue  # malformed point - skip it, don't drop the connection over one bad message
            with SessionLocal() as db:
                assignment = db.get(DeliveryAssignment, assignment_id)
                if not assignment or assignment.status != "accepted":
                    break  # delivered/reassigned mid-stream - nothing left to track
                assignment.current_lat = lat
                assignment.current_lng = lng
                assignment.location_updated_at = utcnow()
                db.commit()
            await location_manager.broadcast(assignment_id, {"lat": float(lat), "lng": float(lng)})
    except WebSocketDisconnect:
        pass


@router.post("/deliveries/{assignment_id}/proof-of-delivery/upload-photo", response_model=UploadDriverDocumentResponse)
async def upload_proof_photo(
    assignment_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    driver: Driver = Depends(require_driver),
):
    _get_own_accepted_assignment(db, assignment_id, driver)  # 404s if not this driver's - don't let anyone probe ids
    file_bytes = await file.read()
    url = upload_proof_of_delivery_photo(file_bytes=file_bytes, content_type=file.content_type or "")
    return UploadDriverDocumentResponse(url=url)


@router.post("/deliveries/{assignment_id}/proof-of-delivery", response_model=ActiveDeliveryPublic)
def submit_proof_of_delivery(
    assignment_id: int,
    body: SubmitProofOfDeliveryRequest,
    db: Session = Depends(get_db),
    driver: Driver = Depends(require_driver),
):
    assignment = _get_own_accepted_assignment(db, assignment_id, driver)
    order = assignment.order
    if order.status != "out_for_delivery":
        raise HTTPException(status_code=400, detail="Mark this delivery picked up before submitting proof of delivery.")

    # Uber-style handoff confirmation - skipped when order.delivery_pin is
    # None (a pickup order, or a delivery order placed before this column
    # existed) rather than permanently blocking that one delivery.
    if order.delivery_pin is not None and not secrets.compare_digest(body.delivery_pin, order.delivery_pin):
        raise HTTPException(status_code=422, detail="Incorrect delivery PIN. Ask the customer to confirm it.")

    db.add(ProofOfDelivery(assignment_id=assignment.id, photo_url=body.photo_url, id_verified=body.id_verified))
    advance_order_status(order)  # out_for_delivery -> delivered

    # Same notify() call admin.py's own advance_delivery makes - order.user_id
    # can be null for a phone order not yet linked to an account.
    if order.user_id:
        notify(
            db,
            user_id=order.user_id,
            type="order_update",
            title="Order update",
            body=f"{order.order_number} is now {STATUS_LABELS.get(order.status, order.status)}",
        )

    db.commit()
    db.refresh(assignment)
    return _serialize_active(assignment)
