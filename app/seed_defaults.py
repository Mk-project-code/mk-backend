"""
Idempotent startup seed data - upserts rows that need to exist for the app
to function but aren't imported from anywhere (unlike `products`, which
comes from ../scraper-service).
"""

from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.orm import Session

from app.models import Order, OrderItem, PriceWatch, Product, ProductBadge, StaffUser, Store, User, WishlistItem
from app.routers.rewards import award_points
from app.security import hash_password

DEFAULT_STORES = [
    {
        "slug": "burlington",
        "name": "MontKailash Burlington",
        "address": "1220 Brant St UNIT 3B, Burlington, ON L7P 1X8",
        # Real hours vary by day - see mk-frontend/lib/stores.js's
        # todaysHours(), which is what customers/staff actually see.
        # This flat field isn't read by any UI (kept only for schema
        # completeness), so it's a rough summary, not the source of truth.
        "hours": "8 a.m.–11 p.m. Mon-Fri, 9 a.m.–11 p.m. Sat, 9 a.m.–10 p.m. Sun",
        # Real coordinates, matching app/migrations.py's STORE_COORDINATES
        # backfill for pre-existing deployments - kept here too so a fresh
        # database gets them straight away without needing the migration.
        "latitude": 43.3577,
        "longitude": -79.7996,
        "city": "Burlington",  # matches app/migrations.py's STORE_CITIES backfill
    },
    # No Oakville entry - never a real operating location (see the
    # 2026-09-09 removal: its Store row, along with the 4 orders and the
    # one staff account it had accumulated, was deleted outright rather
    # than hidden). Leaving it out here too, not just deleted from the live
    # DB, so a fresh/reseeded database can't silently recreate it.
]

# Ported from STAFF_DIRECTORY in MontKailash.dc.html - same people/roles/
# stores, but real hashed passwords instead of the prototype's plaintext
# ones. DEV-ONLY seed credentials - see mk-backend/README.md and
# docs/TEST_ACCOUNTS.md. Never seed accounts like this against a production
# database.
#
# "admin" is the super-admin role added alongside the JWT auth overhaul -
# unrestricted access to every admin tab/action, unlike manager (which is
# still gated per-tab like everyone else - see ADMIN_TAB_ROLES in
# routers/staff_auth.py).
DEFAULT_STAFF = [
    {"name": "Jordan Ellery", "email": "admin@montkailash.ca", "password": "admin123", "role": "admin", "title": "Platform Admin", "store_slug": "burlington"},
    {"name": "Priya Nair", "email": "priya.nair@montkailash.ca", "password": "manager123", "role": "manager", "title": "Store Manager", "store_slug": "burlington"},
    {"name": "Sam Okafor", "email": "sam.okafor@montkailash.ca", "password": "analyst123", "role": "analyst", "title": "Ops Analyst", "store_slug": "burlington"},
    {"name": "Devon Marsh", "email": "devon.marsh@montkailash.ca", "password": "dispatch123", "role": "dispatcher", "title": "Dispatch Lead", "store_slug": "burlington"},
]


# Sensible starting set of merchandising badge types for the admin
# "Product badges" tab (routers/admin_badges.py) - staff can rename/recolor/
# deactivate/add more from there; this only seeds them once (see seed_badges
# below), so an admin's later edits are never overwritten by a restart.
# Colors reuse the site's existing semantic palette (styles/globals.css /
# lib/productDisplay.js's colorFor PALETTE, and the design plan's color
# rules): teal for "New" (matches badgeFor's existing "new" badge), amber
# for "Clearance" (review/aging signal), purple for "Featured"/"Staff Pick"
# (lifecycle/special status - never used decoratively elsewhere).
DEFAULT_BADGES = [
    {"key": "new", "label": "New", "bg_color": "#E3F6F4", "text_color": "#0F9B8E", "sort_order": 0},
    {"key": "featured", "label": "Featured", "bg_color": "#F1EAF7", "text_color": "#6A4B8A", "sort_order": 1},
    {"key": "staff_pick", "label": "Staff Pick", "bg_color": "#F1EAF7", "text_color": "#6A4B8A", "sort_order": 2},
    {"key": "clearance", "label": "Clearance", "bg_color": "#FFF4D9", "text_color": "#8a6110", "sort_order": 3},
]


def seed_badges(db: Session) -> None:
    existing_keys = {key for (key,) in db.query(ProductBadge.key).all()}
    for badge in DEFAULT_BADGES:
        if badge["key"] not in existing_keys:
            db.add(ProductBadge(**badge))
    db.commit()


def seed_stores(db: Session) -> None:
    existing_slugs = {slug for (slug,) in db.query(Store.slug).all()}
    for store in DEFAULT_STORES:
        if store["slug"] not in existing_slugs:
            db.add(Store(**store))
    db.commit()


def seed_staff(db: Session) -> None:
    existing_emails = {email for (email,) in db.query(StaffUser.email).all()}
    stores_by_slug = {s.slug: s for s in db.query(Store).all()}
    for staff in DEFAULT_STAFF:
        if staff["email"] in existing_emails:
            continue
        store = stores_by_slug.get(staff["store_slug"])
        db.add(
            StaffUser(
                name=staff["name"],
                email=staff["email"],
                password_hash=hash_password(staff["password"]),
                role=staff["role"],
                title=staff["title"],
                store_id=store.id if store else None,
                status="active",
            )
        )
    db.commit()


# DEV-ONLY seed credentials, same caveat as DEFAULT_STAFF above - never
# seed accounts like this against a production database. "loyal" gets real
# order/points/wishlist/watch history so the account dashboard has
# something to show; "new" is deliberately bare (no orders, no rewards
# account row - /rewards lazily creates one at 0 points on first call) so
# the dashboard's empty states can be checked too.
DEFAULT_CUSTOMERS = [
    {"name": "Meera Chandran", "email": "meera.chandran@example.com", "password": "customer123", "persona": "loyal"},
    {"name": "Alex Whitfield", "email": "alex.whitfield@example.com", "password": "customer123", "persona": "new"},
]

TAX_RATE = Decimal("0.13")  # Ontario HST - matches TAX_RATE in routers/orders.py


def _round2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


    # Category-appropriate demo retail prices. Product.retail_price_cad is
    # "MK's own storefront price, set by staff" (see its docstring) - the
    # scraper-service catalogue import never sets it, and as of writing
    # nothing in the ~18k-row dev catalogue has been priced at all, so
    # literally nothing sitewide is addable to cart yet. Pricing a small
    # real demo set here does exactly what staff would do through the real
    # inventory "Set price" action (mk-frontend/pages/admin/inventory.js),
    # just for a handful of products instead of one at a time - so both the
    # seeded order history below and the storefront generally have
    # something real to add to cart.
CATEGORY_PRICE_RANGES = {
    "Flower": (25, 55),
    "Vapes": (30, 60),
    "Edibles": (12, 35),
    "Extracts": (35, 75),
    "Topicals": (18, 40),
    "Accessories": (8, 45),
}
DEFAULT_PRICE_RANGE = (20, 50)


def _price_for(product: Product) -> Decimal:
    lo, hi = CATEGORY_PRICE_RANGES.get(product.category, DEFAULT_PRICE_RANGE)
    span = max(hi - lo, 1)
    offset = Decimal((product.id * 37) % (span * 100)) / Decimal(100)
    return _round2(Decimal(lo) + offset)


def _seed_loyal_customer(db: Session, user: User, stores: list[Store]) -> None:
    # Real catalogue rows only - never hardcoded product ids, since the
    # catalogue comes from a separate import (scraper-service). Spread
    # across a few categories so a category-mix breakdown (account
    # dashboard "Purchase Insights") has more than one slice.
    pool: list[Product] = []
    seen_ids: set[int] = set()
    categories = db.query(Product.category).filter(Product.category.isnot(None)).distinct().limit(6).all()
    for (category,) in categories:
        rows = (
            db.query(Product)
            .filter(Product.category == category, Product.is_delisted == False)
            .order_by(Product.id)
            .limit(4)
            .all()
        )
        for p in rows:
            if p.id not in seen_ids:
                pool.append(p)
                seen_ids.add(p.id)
    if len(pool) < 8:
        # Fallback for a thin/unfiltered catalogue - top up from anywhere available.
        extra = (
            db.query(Product)
            .filter(Product.is_delisted == False, Product.id.notin_(seen_ids))
            .order_by(Product.id)
            .limit(16 - len(pool))
            .all()
        )
        pool.extend(extra)
    if len(pool) < 6:
        return  # catalogue too thin to seed a believable order history - skip rather than fake it

    for p in pool:
        if p.retail_price_cad is None:
            p.retail_price_cad = _price_for(p)
    db.flush()

    # Reserve a few products for wishlist/watches so they're guaranteed to
    # be products she never actually ordered, not just "probably distinct".
    reserve_count = min(4, max(0, len(pool) - 2))
    order_pool = pool[: len(pool) - reserve_count] or pool
    reserved = pool[len(pool) - reserve_count :]

    now = datetime.now(timezone.utc)
    # (days_ago, store, fulfilment, status) - oldest first. The most recent
    # order is left "out_for_delivery" so the account dashboard's Recent
    # Order card has a real in-progress timeline to render.
    order_plan = [
        (210, stores[0], "pickup", "picked_up"),
        (165, stores[-1], "delivery", "delivered"),
        (125, stores[0], "delivery", "delivered"),
        (80, stores[0], "pickup", "picked_up"),
        (35, stores[-1], "delivery", "delivered"),
        (2, stores[0], "delivery", "out_for_delivery"),
    ]

    for i, (days_ago, store, fulfilment, status) in enumerate(order_plan):
        items_for_order = [order_pool[(i * 3 + j) % len(order_pool)] for j in range(3)]
        # qty=4/item (not the more typical 1-2) so 6 orders' worth of spend
        # organically lands her in Gold (>=1500 pts, 1 pt/$1 - the real
        # rule award_points below applies) rather than needing a fabricated
        # bonus ledger entry to top the balance up.
        subtotal = sum((p.retail_price_cad * 4 for p in items_for_order), Decimal("0"))
        tax = _round2(subtotal * TAX_RATE)
        order = Order(
            order_number="",
            store_id=store.id,
            user_id=user.id,
            fulfilment=fulfilment,
            fulfilment_slot="Today 3-4pm" if fulfilment == "delivery" and status == "out_for_delivery" else None,
            status=status,
            contact_name=user.name,
            contact_email=user.email,
            subtotal=_round2(subtotal),
            tax=tax,
            total=_round2(subtotal + tax),
            placed_at=now - timedelta(days=days_ago),
        )
        db.add(order)
        db.flush()  # assigns order.id without committing
        order.order_number = f"MK-{10000 + order.id}"
        for product in items_for_order:
            db.add(OrderItem(order_id=order.id, product_id=product.id, qty=4, unit_price=product.retail_price_cad))
        # "Earn 1 point per $1 spent" - the same real rule routers/orders.py
        # uses at real checkout, not a fabricated bonus mechanic.
        award_points(db, user.id, round(subtotal), f"Order {order.order_number}")

    # Wishlist + watches from the reserved products - guaranteed not in her
    # order history above.
    if len(reserved) < 4:
        reserved = (reserved + order_pool)[:4]
    for product in reserved[:2]:
        db.add(WishlistItem(user_id=user.id, product_id=product.id))
    for idx, product in enumerate(reserved[2:4]):
        price = product.retail_price_cad
        # First watch: threshold above current price -> already "at target".
        # Second: threshold below current price -> still "watching".
        threshold = price * Decimal("1.1") if idx == 0 else price * Decimal("0.8")
        db.add(PriceWatch(user_id=user.id, product_id=product.id, threshold=_round2(threshold)))


def seed_customers(db: Session) -> None:
    existing_emails = {email for (email,) in db.query(User.email).all()}
    stores = db.query(Store).order_by(Store.id).all()
    for customer in DEFAULT_CUSTOMERS:
        if customer["email"] in existing_emails:
            continue
        user = User(name=customer["name"], email=customer["email"], password_hash=hash_password(customer["password"]))
        db.add(user)
        db.flush()  # assigns user.id without committing
        if customer["persona"] == "loyal" and stores:
            _seed_loyal_customer(db, user, stores)
    db.commit()
