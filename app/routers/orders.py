import secrets
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.database import SessionLocal, get_db
from app.delivery import validate_delivery_radius
from app.geocoding import GeocodingUnavailable, POSTAL_CODE_RE, normalize_postal_code, resolve_postal_code_coords
from app.models import CartItem, DeliveryAssignment, Order, OrderItem, Product, RewardsAccount, RewardsLedgerEntry, Store, User
from app.routers.auth import require_user
from app.routers.cart import MAX_QTY_PER_LINE, _check_purchasable, _get_or_create_cart, _serialize_cart
from app.routers.notifications import notify
from app.routers.rewards import REDEMPTION_BLOCK_POINTS, REDEMPTION_BLOCK_VALUE, award_points
from app.directions import DirectionsUnavailable, get_eta_and_route
from app.schemas import CartPublic, CreateOrderRequest, OrderListResponse, OrderPublic, ReorderRequest, RoutePublic
from app.websockets import authenticate_user_ws, location_manager

router = APIRouter(prefix="/orders", tags=["orders"])

TAX_RATE = Decimal("0.13")  # Ontario HST, matching cartTax = afterPoints*0.13 in MontKailash.dc.html

# Matches AccountNav.js's "Refer a friend, earn 500 points!" copy - paid to
# the *referrer* once the person they referred places their first real
# order (see create_order below), not at signup, so a signup that never
# converts never pays out.
REFERRAL_BONUS_POINTS = 500

# Ported from timelineFor() in MontKailash.dc.html - a 4-step timeline
# derived entirely from current status + fulfilment, same as the source.
STATUS_LABELS = {
    "placed": "Order placed",
    "preparing": "Preparing",
    "out_for_delivery": "Out for delivery",
    "ready_for_pickup": "Ready for pickup",
    "delivered": "Delivered",
    "picked_up": "Picked up",
    "cancelled": "Cancelled",
    # Real delivery-exception states (see admin.py's delivery dispatch
    # console) - a failed attempt isn't the same as a customer-initiated
    # cancellation, and "returned" is a real closeout distinct from either.
    "return_pending": "Delivery attempt failed - returning to store",
    "returned": "Returned to store",
}

# How far along the 4-step timeline each status is (0-3).
_TIMELINE_INDEX = {
    "placed": 0,
    "preparing": 1,
    "out_for_delivery": 2,
    "ready_for_pickup": 2,
    "delivered": 3,
    "picked_up": 3,
    "cancelled": 0,
    "return_pending": 2,
    "returned": 0,
}


def order_timeline(order: Order) -> list[dict]:
    is_delivery = order.fulfilment == "delivery"
    labels = [
        "Order placed",
        "Preparing",
        "Out for delivery" if is_delivery else "Ready for pickup",
        "Delivered" if is_delivery else "Picked up",
    ]
    idx = _TIMELINE_INDEX.get(order.status, 0)

    steps = []
    for i, label in enumerate(labels):
        done = i < idx
        current = i == idx
        steps.append(
            {
                "label": label,
                "icon": "✓" if done else ("●" if current else "○"),
                "state_label": "Done" if done else ("In progress" if current else "Not yet"),
                "bg": "#0F9B8E" if done else "#E5EAE6",
                "fg": "#fff" if done else "#536057",
            }
        )
    return steps


def _serialize_order(order: Order, db: Session) -> OrderPublic:
    # order.delivery_driver (a plain column, kept in sync on accept - see
    # driver_assignments.py's accept_assignment) has no photo of its own
    # to carry, so the photo is resolved live from whichever
    # DeliveryAssignment is currently "accepted" for this order, if any -
    # same "never fabricate" rule as everything else here: no assignment,
    # no photo, not a guess.
    active_assignment = db.scalar(
        select(DeliveryAssignment).where(DeliveryAssignment.order_id == order.id, DeliveryAssignment.status == "accepted")
    )
    delivery_driver_photo_url = active_assignment.driver.profile_photo_url if active_assignment else None

    items = [
        {
            "product_id": item.product_id,
            "product_name": item.product.product_name,
            "product_category": item.product.category,
            "image_url": item.product.image_url,
            "qty": item.qty,
            "unit_price": item.unit_price,
            "line_total": item.unit_price * item.qty,
        }
        for item in order.items
    ]
    return OrderPublic(
        id=order.id,
        order_number=order.order_number,
        store=order.store,
        channel=order.channel,
        fulfilment=order.fulfilment,
        fulfilment_slot=order.fulfilment_slot,
        status=order.status,
        status_label=STATUS_LABELS.get(order.status, order.status),
        contact_name=order.contact_name,
        contact_email=order.contact_email,
        contact_phone=order.contact_phone,
        delivery_address=order.delivery_address,
        delivery_postal=order.delivery_postal,
        subtotal=order.subtotal,
        points_applied=order.points_applied,
        points_discount=order.points_discount,
        tax=order.tax,
        total=order.total,
        delivery_eta=order.delivery_eta,
        delivery_driver=order.delivery_driver,
        delivery_driver_photo_url=delivery_driver_photo_url,
        delivery_pin=order.delivery_pin,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        placed_at=order.placed_at,
        items=items,
        timeline=order_timeline(order),
    )



# Every OrderPublic needs order.store and order.items[*].product -
# eager-loading both here means "20 orders, ~3 items each" costs 3 queries
# total (orders, items, products) instead of the ~1+20+60 lazy-load would
# otherwise cost across list_orders/get_order.
_ORDER_EAGER_OPTIONS = (selectinload(Order.items).selectinload(OrderItem.product), selectinload(Order.store))


@router.get("", response_model=OrderListResponse)
def list_orders(db: Session = Depends(get_db), user: User = Depends(require_user)):
    orders = db.scalars(
        select(Order)
        .options(*_ORDER_EAGER_OPTIONS)
        .where(Order.user_id == user.id)
        .order_by(Order.placed_at.desc())
    ).all()
    return OrderListResponse(items=[_serialize_order(o, db) for o in orders])


@router.get("/{order_id}", response_model=OrderPublic)
def get_order(order_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    order = db.get(Order, order_id, options=_ORDER_EAGER_OPTIONS)
    if not order or order.user_id != user.id:
        raise HTTPException(status_code=404, detail="Order not found")
    return _serialize_order(order, db)


@router.get("/{order_id}/route", response_model=RoutePublic)
def get_order_route(order_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    """
    Real routed ETA + polyline for the live-tracking map - recalculated by
    the client every ~30-60s, not on every location WebSocket tick, to
    keep Directions API usage bounded. 404s (not a softer "no route yet")
    whenever there's nothing real to route: no delivery coordinates
    geocoded for this order, no active assignment, or no live driver
    position yet - this is "not available right now", never a guessed ETA.
    """
    order = db.get(Order, order_id)
    if not order or order.user_id != user.id:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.delivery_lat is None or order.delivery_lng is None:
        raise HTTPException(status_code=404, detail="No route available for this order")

    assignment = db.scalar(
        select(DeliveryAssignment).where(DeliveryAssignment.order_id == order.id, DeliveryAssignment.status == "accepted")
    )
    if not assignment or assignment.current_lat is None or assignment.current_lng is None:
        raise HTTPException(status_code=404, detail="No live driver position yet")

    try:
        eta_seconds, polyline = get_eta_and_route(
            (float(assignment.current_lat), float(assignment.current_lng)),
            (float(order.delivery_lat), float(order.delivery_lng)),
        )
    except DirectionsUnavailable as exc:
        raise HTTPException(status_code=502, detail="Couldn't calculate a route right now - try again shortly") from exc

    return RoutePublic(eta_seconds=eta_seconds, polyline=polyline)


@router.websocket("/{order_id}/location-stream")
async def stream_order_location(websocket: WebSocket, order_id: int):
    """
    Live location tracking, customer side - watches whichever
    DeliveryAssignment is currently carrying this order and relays
    whatever the driver's own socket pushes (app/websockets.py). Only
    accepted while the order is actually out for delivery - before pickup
    there's nothing to show, and after delivery the driver's socket has
    already closed. Same 404-not-403 ownership idiom as GET /orders/{id}
    above (never confirm an order id exists to someone who doesn't own it).
    """
    token = websocket.query_params.get("token")
    with SessionLocal() as db:
        user = authenticate_user_ws(token, db)
        order = db.get(Order, order_id) if user else None
        if not user or not order or order.user_id != user.id:
            await websocket.close(code=4404)
            return
        if order.status != "out_for_delivery":
            await websocket.close(code=4409)
            return
        assignment = db.scalar(
            select(DeliveryAssignment).where(DeliveryAssignment.order_id == order.id, DeliveryAssignment.status == "accepted")
        )
        if not assignment:
            await websocket.close(code=4404)
            return
        assignment_id = assignment.id

    await websocket.accept()
    location_manager.register_customer(assignment_id, websocket)
    try:
        while True:
            await websocket.receive_text()  # customer never sends anything meaningful - just keeps the socket open
    except WebSocketDisconnect:
        pass
    finally:
        location_manager.unregister_customer(assignment_id, websocket)


def _round2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def price_and_create_order(
    db: Session,
    *,
    store_id: int,
    line_items: list[tuple[Product, int]],
    user_id: int | None,
    channel: str,
    fulfilment: str,
    fulfilment_slot: str | None,
    contact_name: str,
    contact_email: str,
    contact_phone: str | None,
    delivery_address: str | None = None,
    delivery_postal: str | None = None,
    delivery_unit_number: str | None = None,
    delivery_buzzer_code: str | None = None,
    points_applied: int = 0,
    points_discount: Decimal = Decimal("0"),
) -> Order:
    """
    Shared subtotal/tax/total + Order/OrderItem creation, extracted so
    routers/instore.py's staff-initiated orders (a plain product/qty list,
    no cart involved) and this router's own cart-based create_order below
    price and build an Order the exact same way. Does not commit or award
    points - callers do both themselves, since only some callers (a
    linked-at-creation in-store sale) award points immediately.

    points_applied/points_discount let a caller redeem loyalty points as a
    real discount (see create_order below) - tax is charged on the
    post-discount amount, matching MontKailash.dc.html's
    `cartTax = afterPoints * 0.13`, not on the pre-discount subtotal.
    """
    subtotal = sum((product.retail_price_cad * qty for product, qty in line_items), Decimal("0"))
    after_points = subtotal - points_discount
    tax = _round2(after_points * TAX_RATE)
    total = after_points + tax

    # Live tracking's destination pin - resolved once at order creation,
    # same "fail open, never block the real flow" discipline as the
    # payout feature's distance lookup: a bad postal/geocoding outage just
    # means no destination pin on the map later, not a blocked checkout.
    delivery_lat: Decimal | None = None
    delivery_lng: Decimal | None = None
    if fulfilment == "delivery" and delivery_postal:
        try:
            key = normalize_postal_code(delivery_postal)
            if POSTAL_CODE_RE.match(key):
                coords = resolve_postal_code_coords(db, key)
                if coords:
                    delivery_lat, delivery_lng = (Decimal(str(coords[0])), Decimal(str(coords[1])))
        except GeocodingUnavailable:
            pass

    order = Order(
        order_number="",  # filled in below, once we have an id
        store_id=store_id,
        user_id=user_id,
        channel=channel,
        fulfilment=fulfilment,
        fulfilment_slot=fulfilment_slot,
        status="preparing",  # matches the prototype's own seed data - orders start "Preparing", not a separate pending state
        contact_name=contact_name,
        contact_email=contact_email,
        contact_phone=contact_phone,
        delivery_address=delivery_address,
        delivery_postal=delivery_postal,
        delivery_unit_number=delivery_unit_number,
        delivery_buzzer_code=delivery_buzzer_code,
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
        subtotal=_round2(subtotal),
        points_applied=points_applied,
        points_discount=_round2(points_discount),
        tax=tax,
        total=_round2(total),
        # Uber-style handoff confirmation - delivery orders only, the
        # driver never receives this value via the API (see Order.delivery_pin's docstring).
        delivery_pin=f"{secrets.randbelow(10_000):04d}" if fulfilment == "delivery" else None,
    )
    db.add(order)
    db.flush()  # assigns order.id without committing

    order.order_number = f"MK-{10000 + order.id}"
    for product, qty in line_items:
        db.add(
            OrderItem(
                order_id=order.id,
                product_id=product.id,
                qty=qty,
                unit_price=product.retail_price_cad,
            )
        )
    return order


@router.post("", response_model=OrderPublic)
def create_order(
    body: CreateOrderRequest,
    response: Response,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    # Browsing/cart stays guest-friendly, but placing an order now requires
    # an account (a deliberate change from the original "guest checkout is
    # always available" - see mk-frontend/pages/checkout.js's sign-in
    # redirect guard for the matching frontend enforcement). Historical
    # guest orders (Order.user_id IS NULL) are untouched - this only
    # affects new orders going forward.
    cart = _get_or_create_cart(db, body.store, user, request, response)
    if not cart.items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    # Re-validate at the moment of charging, not just at add-to-cart time -
    # a product can be delisted (e.g. a real recall) or have its price
    # nulled out any time between "added to cart" and "clicked place
    # order". reorder() below silently skips items like this (it's "add
    # what's still available" to a fresh cart), but that's wrong here: the
    # customer is paying right now, so a hard reject with the item name is
    # more honest than either selling a delisted product or silently
    # charging for less than what they saw on the review screen.
    unavailable = [item.product.product_name for item in cart.items if item.product.is_delisted or item.product.retail_price_cad is None]
    if unavailable:
        raise HTTPException(status_code=400, detail=f"{', '.join(unavailable)} — no longer available. Please update your cart.")

    item_count = len(cart.items)  # captured before the delete loop below empties this live relationship collection

    # Redeem points as a real checkout discount (see rewards.py's
    # REDEMPTION_BLOCK_POINTS/VALUE). Locked with_for_update so two
    # concurrent checkouts on the same account can't both pass the balance
    # check and redeem more than the account actually has - same race the
    # /rewards/redeem endpoint already guards against.
    points_discount = Decimal("0")
    rewards_account = None
    if body.redeem_points:
        if body.redeem_points < 0 or body.redeem_points % REDEMPTION_BLOCK_POINTS != 0:
            raise HTTPException(status_code=400, detail=f"redeem_points must be a positive multiple of {REDEMPTION_BLOCK_POINTS}")
        rewards_account = db.scalar(select(RewardsAccount).where(RewardsAccount.user_id == user.id).with_for_update())
        if not rewards_account or rewards_account.points_balance < body.redeem_points:
            raise HTTPException(status_code=400, detail="Not enough points")
        blocks = body.redeem_points // REDEMPTION_BLOCK_POINTS
        points_discount = _round2(Decimal(blocks) * REDEMPTION_BLOCK_VALUE)
        subtotal = sum((item.product.retail_price_cad * item.qty for item in cart.items), Decimal("0"))
        if points_discount > subtotal:
            raise HTTPException(status_code=400, detail="Points discount cannot exceed order subtotal")

    if body.fulfilment == "delivery":
        if not body.delivery_postal:
            raise HTTPException(status_code=400, detail="Delivery postal code is required")
        store = db.get(Store, cart.store_id)
        validate_delivery_radius(db, body.delivery_postal, store)

    order = price_and_create_order(
        db,
        store_id=cart.store_id,
        line_items=[(item.product, item.qty) for item in cart.items],
        user_id=user.id,
        channel="online",
        fulfilment=body.fulfilment,
        fulfilment_slot=body.fulfilment_slot,
        contact_name=body.contact_name,
        contact_email=body.contact_email,
        contact_phone=body.contact_phone,
        delivery_address=body.delivery_address if body.fulfilment == "delivery" else None,
        delivery_postal=body.delivery_postal if body.fulfilment == "delivery" else None,
        delivery_unit_number=body.delivery_unit_number if body.fulfilment == "delivery" else None,
        delivery_buzzer_code=body.delivery_buzzer_code if body.fulfilment == "delivery" else None,
        points_applied=body.redeem_points,
        points_discount=points_discount,
    )

    if rewards_account is not None:
        rewards_account.points_balance -= body.redeem_points
        db.add(RewardsLedgerEntry(user_id=user.id, points=-body.redeem_points, reason=f"Redeemed on order {order.order_number}"))

    # list(...) is deliberate: cart.items is a live relationship collection,
    # and deleting from it while iterating it directly drops entries.
    for item in list(cart.items):
        db.delete(item)

    # "Earn 1 point per $1 spent" (TIER_BENEFITS.Bronze) - checkout now
    # always has a signed-in user (see require_user above), so this always
    # runs.
    award_points(db, user.id, round(order.subtotal), f"Order {order.order_number}")

    # Referral bonus: only on the referred user's first-ever order (the
    # just-flushed `order` above is already visible to this COUNT within
    # the same transaction, so count == 1 means this is it) - guards
    # against paying the referrer again on every later reorder.
    if user.referred_by_user_id is not None:
        order_count = db.scalar(select(func.count()).select_from(Order).where(Order.user_id == user.id))
        if order_count == 1:
            award_points(
                db,
                user.referred_by_user_id,
                REFERRAL_BONUS_POINTS,
                f"Referral bonus — {user.name} placed their first order",
            )

    notify(
        db,
        user_id=user.id,
        type="order_placed",
        title="Order placed",
        body=f"{order.order_number} — {item_count} item{'s' if item_count != 1 else ''}, ${order.total}",
    )

    db.commit()
    db.refresh(order)
    return _serialize_order(order, db)


@router.post("/{order_id}/reorder", response_model=CartPublic)
def reorder(
    order_id: int,
    body: ReorderRequest,
    response: Response,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    order = db.get(Order, order_id)
    if not order or order.user_id != user.id:
        raise HTTPException(status_code=404, detail="Order not found")

    cart = _get_or_create_cart(db, body.store, user, request, response)
    for order_item in order.items:
        product = db.get(Product, order_item.product_id)
        if not product:
            continue
        # Skip items that are no longer purchasable rather than failing the
        # whole reorder - matches the prototype's "Reorder available items".
        # Delegates to the same _check_purchasable add_item/update_item use
        # (cart.py) rather than re-checking is_delisted/retail_price_cad
        # inline, so this stays in sync with whatever else that helper ever
        # enforces (e.g. store-level "out of stock") - this endpoint used to
        # only inline-check the first two, silently re-adding a confirmed
        # out-of-stock item.
        try:
            _check_purchasable(db, product, cart.store_id)
        except HTTPException:
            continue

        cart_item = db.scalar(
            select(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == product.id)
        )
        # Same cap add_item/update_item enforce - without it, reordering the
        # same order repeatedly could push a line arbitrarily past
        # MAX_QTY_PER_LINE. Clamp rather than fail, since reorder's whole
        # point is "add what's still available", not an all-or-nothing
        # request.
        new_qty = min((cart_item.qty if cart_item else 0) + order_item.qty, MAX_QTY_PER_LINE)
        if cart_item:
            cart_item.qty = new_qty
        else:
            db.add(CartItem(cart_id=cart.id, product_id=product.id, qty=new_qty))

    db.commit()
    db.refresh(cart)
    return _serialize_cart(db, cart)
