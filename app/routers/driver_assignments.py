"""
Driver-facing half of the offer/accept/decline loop - Driver App Stage 3
(Backend Assignment Core). This is the real mechanism that replaces
admin.py's old "assign_delivery" illusion (a staff name string, nothing
ever reaches the driver) for driver-app orders. See admin.py's
"offer-to-driver" endpoint for the staff-facing half, and
app/assignment_scheduler.py for the background loop that keeps offers
expiring even when nobody's actively polling this.

Order.status stays the single source of truth for delivery progress -
this table only tracks whether a driver has agreed to carry the order,
not the delivery's own progress (that's Stage 5).
"""

from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.fcm import send_driver_push
from app.geocoding import GeocodingUnavailable, POSTAL_CODE_RE, haversine_km, normalize_postal_code, resolve_postal_code_coords
from app.models import DeliveryAssignment, Driver, DriverPayoutRate, Order
from app.schemas import DeliveryAssignmentOrderSummary, DeliveryAssignmentPublic
from app.routers.driver_auth import require_driver
from app.security import utcnow

router = APIRouter(prefix="/driver", tags=["driver"])

# Not specified anywhere in the Driver App proposal - a reasonable,
# easily-tuned default. 90s is long enough to notice a phone buzz, short
# enough that a genuinely unresponsive driver doesn't stall the order.
OFFER_TIMEOUT_SECONDS = 90

DEFAULT_PAYOUT_RATE_PER_KM = Decimal("0.70")


def _get_or_create_payout_rate(db: Session) -> Decimal:
    """
    The one admin-editable setting in this codebase (see
    app/models.py's DriverPayoutRate docstring) - lazily created with the
    $0.70 default on first read, same shape as rewards.py's
    _get_or_create_account.
    """
    rate = db.scalar(select(DriverPayoutRate).order_by(DriverPayoutRate.id))
    if not rate:
        rate = DriverPayoutRate(rate_per_km=DEFAULT_PAYOUT_RATE_PER_KM)
        db.add(rate)
        db.flush()
    return rate.rate_per_km


def _compute_distance_and_payout(db: Session, order: Order) -> tuple[Decimal | None, Decimal | None]:
    """
    Store -> delivery-postal haversine distance, same pipeline
    app/delivery.py's validate_delivery_radius already uses, times
    whatever payout rate is current right now. Computed once, at
    assignment-creation time, then never recalculated - see
    DeliveryAssignment.distance_km/payout_amount's own docstring.

    Returns (None, None) on any failure (bad postal, geocoding
    unavailable, store missing coordinates) rather than raising - payout
    math must never block offering a delivery.
    """
    store = order.store
    postal = order.delivery_postal
    if not postal or store is None or store.latitude is None or store.longitude is None:
        return None, None

    key = normalize_postal_code(postal)
    if not POSTAL_CODE_RE.match(key):
        return None, None
    try:
        coords = resolve_postal_code_coords(db, key)
    except GeocodingUnavailable:
        return None, None
    if not coords:
        return None, None

    distance_km = Decimal(str(round(haversine_km(float(store.latitude), float(store.longitude), *coords), 2)))
    rate = _get_or_create_payout_rate(db)
    payout_amount = (distance_km * rate).quantize(Decimal("0.01"))
    return distance_km, payout_amount


def _eligible_driver_query(order: Order, exclude_driver_ids: set[int]):
    """
    Same-store, approved, online, not already offered/declined this
    specific order - oldest-account-first. No "nearest available": there's
    no real-time driver location anywhere in this schema yet (confirmed
    against admin/delivery.js's own comment on that), and the proposal
    itself calls true nearest-driver auto-assign a stretch goal.
    """
    query = select(Driver).where(
        Driver.store_id == order.store_id,
        Driver.verification_status == "approved",
        Driver.is_online == True,  # noqa: E712 - mssql's IS operator only accepts NULL, not boolean literals
    )
    if exclude_driver_ids:
        query = query.where(Driver.id.notin_(exclude_driver_ids))
    return query.order_by(Driver.created_at)


def _expire_and_reassign(db: Session, assignment: DeliveryAssignment) -> DeliveryAssignment:
    """
    Called both lazily (whenever a caller reads a possibly-stale
    assignment) and periodically (app/assignment_scheduler.py) - same
    function either way, so "what counts as expired" can never drift
    between the two call sites.

    If `assignment` is already past its deadline, marks it expired. If
    it's expired (just now or previously) or was already declined, tries
    to offer the same order to the next eligible driver who hasn't
    already been offered/declined it. No eligible driver left -> the
    order simply has no active assignment, same "manual assign stays
    available as the fallback" the proposal already calls for.
    """
    if assignment.status == "offered" and assignment.expires_at < utcnow():
        assignment.status = "expired"

    if assignment.status not in ("expired", "declined"):
        return assignment

    order = db.get(Order, assignment.order_id)
    already_tried = {
        driver_id
        for (driver_id,) in db.execute(
            select(DeliveryAssignment.driver_id).where(
                DeliveryAssignment.order_id == assignment.order_id,
                DeliveryAssignment.status.in_(("offered", "declined", "expired", "accepted")),
            )
        ).all()
    }
    next_driver = db.scalar(_eligible_driver_query(order, already_tried))
    if next_driver:
        distance_km, payout_amount = _compute_distance_and_payout(db, order)
        db.add(
            DeliveryAssignment(
                order_id=order.id,
                driver_id=next_driver.id,
                status="offered",
                expires_at=utcnow() + timedelta(seconds=OFFER_TIMEOUT_SECONDS),
                distance_km=distance_km,
                payout_amount=payout_amount,
            )
        )
        send_driver_push(
            db,
            driver_id=next_driver.id,
            title="New delivery offer",
            body=f"{order.order_number} - respond within {OFFER_TIMEOUT_SECONDS} seconds",
        )
    return assignment


def _serialize(assignment: DeliveryAssignment) -> DeliveryAssignmentPublic:
    order = assignment.order
    return DeliveryAssignmentPublic(
        id=assignment.id,
        status=assignment.status,
        offered_at=assignment.offered_at,
        expires_at=assignment.expires_at,
        payout_amount=assignment.payout_amount,
        order=DeliveryAssignmentOrderSummary(
            order_number=order.order_number,
            store_name=order.store.name,
            delivery_address=order.delivery_address,
            delivery_postal=order.delivery_postal,
            fulfilment_slot=order.fulfilment_slot,
        ),
    )


@router.get("/assignments/current", response_model=DeliveryAssignmentPublic | None)
def get_current_assignment(db: Session = Depends(get_db), driver: Driver = Depends(require_driver)):
    assignment = db.scalar(
        select(DeliveryAssignment)
        .where(DeliveryAssignment.driver_id == driver.id, DeliveryAssignment.status == "offered")
        .order_by(DeliveryAssignment.offered_at.desc())
    )
    if not assignment:
        return None
    _expire_and_reassign(db, assignment)
    db.commit()
    db.refresh(assignment)
    if assignment.status != "offered":
        return None
    return _serialize(assignment)


def _get_own_offered_assignment(db: Session, assignment_id: int, driver: Driver) -> DeliveryAssignment:
    assignment = db.get(DeliveryAssignment, assignment_id)
    if not assignment or assignment.driver_id != driver.id:
        raise HTTPException(status_code=404, detail="Assignment not found")
    _expire_and_reassign(db, assignment)
    db.commit()
    db.refresh(assignment)
    if assignment.status != "offered":
        raise HTTPException(status_code=409, detail=f"This offer is no longer available ({assignment.status}).")
    return assignment


@router.post("/assignments/{assignment_id}/accept", response_model=DeliveryAssignmentPublic)
def accept_assignment(assignment_id: int, db: Session = Depends(get_db), driver: Driver = Depends(require_driver)):
    assignment = _get_own_offered_assignment(db, assignment_id, driver)
    assignment.status = "accepted"
    assignment.responded_at = utcnow()
    # Historically only admin.py's manual assign_delivery wrote this
    # column (see that file's own comment on the gap) - a real Stage 3
    # accept through this endpoint never had, so the customer-facing
    # "Driver: ..." line stayed blank for every order dispatched this
    # way until now.
    order = db.get(Order, assignment.order_id)
    order.delivery_driver = driver.name
    db.commit()
    db.refresh(assignment)
    return _serialize(assignment)


@router.post("/assignments/{assignment_id}/decline", response_model=DeliveryAssignmentPublic)
def decline_assignment(assignment_id: int, db: Session = Depends(get_db), driver: Driver = Depends(require_driver)):
    assignment = _get_own_offered_assignment(db, assignment_id, driver)
    assignment.status = "declined"
    assignment.responded_at = utcnow()
    _expire_and_reassign(db, assignment)  # tries the next driver immediately, not waiting for the background loop
    db.commit()
    db.refresh(assignment)
    return _serialize(assignment)
