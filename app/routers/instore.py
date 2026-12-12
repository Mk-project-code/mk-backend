"""
Staff-side half of the customer QR code feature: a customer pulls up a
short-lived code in their account (see routers/auth.py's
create_instore_token, pages/account/qr.js), staff scan it here to either
identify them before ringing up a walk-in sale, or to attach a
previously-taken phone order to their account once they arrive. Both
paths award real rewards points via routers/rewards.py's award_points -
purchase points as usual, plus a flat bonus for actually using the
account/QR feature.

Nothing here trusts a client-supplied user_id - every endpoint that acts
on a scanned identity re-verifies the token itself via
decode_purpose_token, never a raw id passed in the request body.
"""

from datetime import timedelta

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import Order, Product, RewardsAccount, StaffUser, User
from app.routers.cart import _get_store_or_404
from app.routers.orders import _serialize_order, price_and_create_order
from app.routers.rewards import award_points, tier_for
from app.routers.staff_auth import require_staff_role
from app.schemas import (
    CreateStaffOrderRequest,
    LinkPhoneOrderRequest,
    LinkResultResponse,
    OrderPublic,
    ResolveInstoreTokenRequest,
    ResolveInstoreTokenResponse,
    TierPublic,
    UnlinkedPhoneOrderPublic,
    UnlinkedPhoneOrdersResponse,
)
from app.security import decode_purpose_token, utcnow

router = APIRouter(prefix="/admin/instore", tags=["instore"])

INSTORE_STAFF_ROLES = ("manager", "dispatcher")
INSTORE_LINK_BONUS_POINTS = 20  # flat bonus for actually using the QR/account feature, on top of purchase points
UNLINKED_ORDER_WINDOW = timedelta(hours=24)  # "today's phone orders" - simpler than store-local calendar-day math


def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if len(local) <= 2:
        masked_local = local[:1] + "*" * max(len(local) - 1, 1)
    else:
        masked_local = local[0] + "*" * (len(local) - 2) + local[-1]
    return f"{masked_local}@{domain}" if domain else masked_local


def _resolve_customer(db: Session, token: str) -> User:
    """Decodes and verifies an in-store QR token, returning the live User
    row - never trusts anything the client claims about who it belongs to."""
    try:
        claims = decode_purpose_token(token, "instore_link")
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Code expired or invalid — ask the customer to reopen it") from exc
    user = db.get(User, int(claims["sub"]))
    if not user or user.status == "disabled":
        raise HTTPException(status_code=404, detail="Account not found")
    return user


def _resolve_line_items(db: Session, items: list) -> list[tuple[Product, int]]:
    if not items:
        raise HTTPException(status_code=400, detail="Add at least one item")
    resolved = []
    for entry in items:
        if entry.qty < 1:
            raise HTTPException(status_code=400, detail="qty must be at least 1")
        product = db.get(Product, entry.product_id)
        if not product or product.is_delisted:
            raise HTTPException(status_code=404, detail=f"Product {entry.product_id} not available")
        if product.retail_price_cad is None:
            raise HTTPException(status_code=400, detail=f"{product.product_name} is not yet priced")
        resolved.append((product, entry.qty))
    return resolved


@router.post("/resolve", response_model=ResolveInstoreTokenResponse)
def resolve_instore_token(
    body: ResolveInstoreTokenRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*INSTORE_STAFF_ROLES)),
):
    user = _resolve_customer(db, body.token)
    account = db.get(RewardsAccount, user.id)
    points = account.points_balance if account else 0
    name_parts = user.name.split(" ")
    display_name = f"{name_parts[0]} {name_parts[-1][:1]}." if len(name_parts) > 1 else user.name
    return ResolveInstoreTokenResponse(
        user_id=user.id,
        display_name=display_name,
        masked_email=_mask_email(user.email),
        points_balance=points,
        tier=TierPublic(**tier_for(points)),
    )


@router.post("/create-order", response_model=OrderPublic)
def create_instore_order(
    body: CreateStaffOrderRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*INSTORE_STAFF_ROLES)),
):
    """"Before checkout": the QR is scanned first, so this walk-in sale is
    created already linked to the customer's account - same as an online
    purchase, just rung up by staff."""
    if body.channel != "in_store":
        raise HTTPException(status_code=422, detail="channel must be 'in_store' for this endpoint")
    if not body.token:
        raise HTTPException(status_code=422, detail="Scan the customer's code before checkout")

    user = _resolve_customer(db, body.token)
    store = _get_store_or_404(db, body.store)
    line_items = _resolve_line_items(db, body.items)

    order = price_and_create_order(
        db,
        store_id=store.id,
        line_items=line_items,
        user_id=user.id,
        channel="in_store",
        fulfilment=body.fulfilment,
        fulfilment_slot=body.fulfilment_slot,
        contact_name=body.contact_name,
        contact_email=body.contact_email,
        contact_phone=body.contact_phone,
    )
    award_points(db, user.id, round(order.subtotal), f"Order {order.order_number}")
    award_points(db, user.id, INSTORE_LINK_BONUS_POINTS, "Linked account in-store via QR")
    log_audit(db, staff.name, "Created in-store order", f"{order.order_number} for {user.email}")

    db.commit()
    db.refresh(order)
    return _serialize_order(order)


@router.post("/create-phone-order", response_model=OrderPublic)
def create_phone_order(
    body: CreateStaffOrderRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*INSTORE_STAFF_ROLES)),
):
    """Taken over the phone - the customer isn't present to scan anything
    yet, so this starts with no account attached (user_id NULL) and no
    points awarded. See link_phone_order below for when they arrive."""
    if body.channel != "phone":
        raise HTTPException(status_code=422, detail="channel must be 'phone' for this endpoint")

    store = _get_store_or_404(db, body.store)
    line_items = _resolve_line_items(db, body.items)

    order = price_and_create_order(
        db,
        store_id=store.id,
        line_items=line_items,
        user_id=None,
        channel="phone",
        fulfilment=body.fulfilment,
        fulfilment_slot=body.fulfilment_slot,
        contact_name=body.contact_name,
        contact_email=body.contact_email,
        contact_phone=body.contact_phone,
    )
    log_audit(db, staff.name, "Took phone order", order.order_number)

    db.commit()
    db.refresh(order)
    return _serialize_order(order)


@router.get("/unlinked-phone-orders", response_model=UnlinkedPhoneOrdersResponse)
def unlinked_phone_orders(
    store: str = Query(..., description="Store slug"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*INSTORE_STAFF_ROLES)),
):
    """The picker list for 'transfer a phone order' - today's phone orders
    at this store that haven't been attached to an account yet."""
    store_row = _get_store_or_404(db, store)
    since = utcnow() - UNLINKED_ORDER_WINDOW
    orders = db.scalars(
        select(Order)
        .where(
            Order.store_id == store_row.id,
            Order.channel == "phone",
            Order.user_id.is_(None),
            Order.placed_at >= since,
        )
        .order_by(Order.placed_at.desc())
    ).all()
    return UnlinkedPhoneOrdersResponse(items=[UnlinkedPhoneOrderPublic.model_validate(o) for o in orders])


@router.post("/link-order", response_model=LinkResultResponse)
def link_phone_order(
    body: LinkPhoneOrderRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*INSTORE_STAFF_ROLES)),
):
    """"Transfer the phone order": the customer has arrived and scanned
    their code, so an already-placed, still-unlinked phone order gets
    attached to their account, and both purchase points and the flat
    linking bonus are credited retroactively."""
    user = _resolve_customer(db, body.token)
    store = _get_store_or_404(db, body.store)

    # Locked (not a plain db.get) so the "already linked" check and the
    # user_id assignment below are atomic - two near-simultaneous link
    # attempts on the same order (two POS tabs, a retried request) could
    # otherwise both read user_id IS NULL before either commits, both
    # award points, and the order ends up linked to whichever wins the
    # race while the other's award silently duplicates.
    order = db.scalar(select(Order).where(Order.id == body.order_id).with_for_update())
    if not order or order.channel != "phone" or order.store_id != store.id:
        raise HTTPException(status_code=404, detail="Phone order not found for this store")
    if order.user_id is not None:
        raise HTTPException(status_code=400, detail="This order is already linked to an account")

    order.user_id = user.id
    purchase_points = round(order.subtotal)
    award_points(db, user.id, purchase_points, f"Phone order {order.order_number} linked in-store")
    award_points(db, user.id, INSTORE_LINK_BONUS_POINTS, "Linked account in-store via QR")
    log_audit(db, staff.name, "Linked phone order to account", f"{order.order_number} -> {user.email}")

    account = db.get(RewardsAccount, user.id)  # same session identity map - already reflects both awards above
    db.commit()
    db.refresh(order)
    return LinkResultResponse(
        order_id=order.id,
        order_number=order.order_number,
        points_awarded=purchase_points + INSTORE_LINK_BONUS_POINTS,
        new_points_balance=account.points_balance,
    )
