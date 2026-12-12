"""
The staff-only admin dashboard. Implements 9 of the prototype's 11 admin
tabs with real data: executive, inventory, product360, delivery,
dataquality, reports, staffroles, auditlog, plus login-activity below.
The remaining two - "Market & pricing desk" (+ its map) and "Analytics &
usability" - are real, but live in their own routers (`admin_market.py`,
`admin_analytics.py`) rather than here; both use real data (competitor
prices, order/rewards aggregates), not fabricated numbers. An earlier
version of this docstring called them unimplemented - that's no longer
true, and stayed uncorrected long enough that an independent audit of this
codebase repeated the claim.
"""

import csv
import io
import secrets
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.date_ranges import RANGE_PATTERN, previous_window, resolve_range
from app.delivery_status import DELIVERY_EXCEPTION_STATUSES, DELIVERY_STATUSES, advance_order_status
from app.fcm import send_driver_push
from app.geocoding import GeocodingUnavailable, haversine_km, nominatim_lookup
from app.models import (
    AuditLogEntry,
    BrandProductEditRequest,
    CartItem,
    CityGeocode,
    CompetitorPrice,
    DeliveryAssignment,
    Driver,
    LoginEvent,
    Order,
    OrderItem,
    PriceWatch,
    Product,
    ProductInternalPricing,
    ProductPriceChange,
    ScrapeJob,
    StaffUser,
    Store,
    StoreInventory,
    ValueAlias,
    WishlistItem,
)
from app.routers.driver_assignments import OFFER_TIMEOUT_SECONDS, _compute_distance_and_payout, _expire_and_reassign
from app.routers.notifications import notify
from app.routers.orders import STATUS_LABELS
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import (
    AssignDeliveryRequest,
    AuditLogResponse,
    FailDeliveryRequest,
    InviteStaffRequest,
    LoginEventResponse,
    MatchCompetitorPriceRequest,
    OfferToDriverRequest,
    StaffListResponse,
    StaffPublic,
    TopOrderedItemRow,
    TopOrderedItemsResponse,
    UpdateStaffRoleRequest,
    UpsertValueAliasRequest,
    ValueAliasPublic,
)
from app.search_utils import escape_like
from app.security import hash_password, utcnow

router = APIRouter(prefix="/admin", tags=["admin"])

# Matches the UX/UI spec's own "below 10% margin floor" example (Executive
# command centre, "Attention required" panel) - a real, named threshold
# rather than an unexplained magic number.
MARGIN_FLOOR_PCT = Decimal("0.10")

# top-items is the one range consumer that also offers "all time" (the
# seeded dev DB has a small, fixed amount of order history rather than a
# rolling window) - every other report uses RANGE_PATTERN as-is.
TOP_ITEMS_RANGE_PATTERN = RANGE_PATTERN[:-2] + "|all)$"


def _range_query(range: str, range_start: date | None, range_end: date | None):
    """Common (since, until, previous_since, previous_until) resolution for
    every report below - see app/date_ranges.py for what each range key
    means and why "previous period" is always the same-length window
    immediately before, not a fixed day count."""
    since, until = resolve_range(range, range_start, range_end)
    previous_since, previous_until = previous_window(since, until)
    return since, until, previous_since, previous_until


# ── Executive ────────────────────────────────────────────────────────────


def _cost_by_product(db: Session, product_ids: set[int]) -> dict[int, Decimal]:
    """OCS wholesale unit cost per product, for the products actually
    appearing in an order-item set. A product with no internal-pricing row
    (never imported/priced) is simply absent from this dict rather than
    assumed to cost $0 - callers must skip those lines when computing
    margin, not treat missing cost as free (see MARGIN_FLOOR_PCT usage
    below, and ocs_catalogue.py's own "never fabricate" convention)."""
    if not product_ids:
        return {}
    rows = db.execute(
        select(ProductInternalPricing.product_id, ProductInternalPricing.ocs_unit_price).where(
            ProductInternalPricing.product_id.in_(product_ids)
        )
    ).all()
    return {r.product_id: r.ocs_unit_price for r in rows}


@router.get("/executive")
def executive_summary(
    range: str = Query("last_30d", pattern=RANGE_PATTERN),
    range_start: date | None = Query(None, description="Required when range=custom"),
    range_end: date | None = Query(None, description="Required when range=custom"),
    store: str | None = Query(None, description="Store slug; omitted = all stores combined"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["executive"])),
):
    since, until, previous_since, previous_until = _range_query(range, range_start, range_end)

    store_row = None
    if store:
        store_row = db.scalar(select(Store).where(Store.slug == store))
        if not store_row:
            raise HTTPException(status_code=404, detail=f"Unknown store '{store}'")

    def _scope(stmt, lo, hi):
        stmt = stmt.where(Order.placed_at >= lo, Order.placed_at < hi)
        if store_row:
            stmt = stmt.where(Order.store_id == store_row.id)
        return stmt

    orders = db.scalars(_scope(select(Order), since, until)).all()

    revenue = sum((o.total for o in orders), Decimal("0"))
    order_count = len(orders)
    avg_order_value = (revenue / order_count) if order_count else Decimal("0")

    # Same-length window immediately before `since`, so the KPI tiles can
    # show "vs. previous period" instead of a static number with no trend
    # signal - both range pickers on this page/on Analytics already imply
    # "compare periods" as the mental model, they just never rendered one.
    previous_orders = db.scalars(_scope(select(Order), previous_since, previous_until)).all()
    previous_revenue = sum((o.total for o in previous_orders), Decimal("0"))
    previous_order_count = len(previous_orders)
    previous_avg_order_value = (previous_revenue / previous_order_count) if previous_order_count else Decimal("0")

    status_counts: dict[str, int] = {}
    for o in orders:
        status_counts[o.status] = status_counts.get(o.status, 0) + 1

    deliveries = sum(1 for o in orders if o.fulfilment == "delivery")
    previous_deliveries = sum(1 for o in previous_orders if o.fulfilment == "delivery")

    # Top products by revenue in range.
    rows = db.execute(
        _scope(
            select(
                OrderItem.product_id,
                Product.product_name,
                func.sum(OrderItem.qty).label("qty"),
                func.sum(OrderItem.unit_price * OrderItem.qty).label("revenue"),
            )
            .join(Order, OrderItem.order_id == Order.id)
            .join(Product, OrderItem.product_id == Product.id),
            since,
            until,
        )
        .group_by(OrderItem.product_id, Product.product_name)
        .order_by(func.sum(OrderItem.unit_price * OrderItem.qty).desc())
        .limit(5)
    ).all()

    # Per-line-item detail for this range and the previous one, to compute
    # gross margin, items/basket, the daily sales/margin trend and basket
    # composition by category - none of which are derivable from the
    # order-level totals fetched above.
    item_rows = db.execute(
        _scope(
            select(OrderItem.order_id, OrderItem.product_id, OrderItem.qty, OrderItem.unit_price, Order.placed_at, Product.category)
            .join(Order, OrderItem.order_id == Order.id)
            .join(Product, OrderItem.product_id == Product.id),
            since,
            until,
        )
    ).all()
    previous_item_rows = db.execute(
        _scope(
            select(OrderItem.order_id, OrderItem.product_id, OrderItem.qty, OrderItem.unit_price, Product.category)
            .join(Order, OrderItem.order_id == Order.id)
            .join(Product, OrderItem.product_id == Product.id),
            previous_since,
            previous_until,
        )
    ).all()

    cost_by_product = _cost_by_product(
        db, {r.product_id for r in item_rows} | {r.product_id for r in previous_item_rows}
    )

    items_qty_total = sum(r.qty for r in item_rows)
    items_per_basket = (Decimal(items_qty_total) / order_count) if order_count else Decimal("0")
    previous_items_qty_total = sum(r.qty for r in previous_item_rows)
    previous_items_per_basket = (
        (Decimal(previous_items_qty_total) / previous_order_count) if previous_order_count else Decimal("0")
    )

    def _margin_pct(cost: Decimal, priced_revenue: Decimal):
        return ((priced_revenue - cost) / priced_revenue) if priced_revenue > 0 else None

    cost_total = Decimal("0")
    priced_revenue_total = Decimal("0")
    category_revenue: dict[str, Decimal] = {}
    daily: dict[str, dict] = {}
    for r in item_rows:
        line_revenue = r.unit_price * r.qty
        category = r.category or "Other"
        category_revenue[category] = category_revenue.get(category, Decimal("0")) + line_revenue

        day_key = r.placed_at.date().isoformat()
        day = daily.setdefault(
            day_key,
            {"date": day_key, "label": r.placed_at.strftime("%b %d"), "revenue": Decimal("0"), "cost": Decimal("0"), "priced_revenue": Decimal("0")},
        )
        day["revenue"] += line_revenue

        cost = cost_by_product.get(r.product_id)
        if cost is not None:
            line_cost = cost * r.qty
            cost_total += line_cost
            priced_revenue_total += line_revenue
            day["cost"] += line_cost
            day["priced_revenue"] += line_revenue

    gross_margin_pct = _margin_pct(cost_total, priced_revenue_total)

    previous_cost_total = Decimal("0")
    previous_priced_revenue_total = Decimal("0")
    for r in previous_item_rows:
        cost = cost_by_product.get(r.product_id)
        if cost is not None:
            previous_cost_total += cost * r.qty
            previous_priced_revenue_total += r.unit_price * r.qty
    previous_gross_margin_pct = _margin_pct(previous_cost_total, previous_priced_revenue_total)

    sales_trend = [
        {
            "date": day["date"],
            "label": day["label"],
            "revenue": day["revenue"],
            "margin_pct": _margin_pct(day["cost"], day["priced_revenue"]),
        }
        for day in sorted(daily.values(), key=lambda d: d["date"])
    ]

    basket_composition = [
        {"category": category, "revenue": rev}
        for category, rev in sorted(category_revenue.items(), key=lambda kv: kv[1], reverse=True)
    ]

    # "Attention required" - current-state exception signals, not scoped to
    # the selected date range (these are "right now" facts, same as the
    # spec's own examples).
    stock_counts = dict(
        db.execute(select(StoreInventory.stock_status, func.count()).group_by(StoreInventory.stock_status)).all()
    )
    low_or_out_stock = stock_counts.get("low", 0) + stock_counts.get("out", 0)

    below_margin_floor = (
        db.scalar(
            select(func.count())
            .select_from(Product)
            .join(ProductInternalPricing, ProductInternalPricing.product_id == Product.id)
            .where(
                Product.is_delisted == False,
                Product.retail_price_cad.isnot(None),
                Product.retail_price_cad > 0,
                (Product.retail_price_cad - ProductInternalPricing.ocs_unit_price) / Product.retail_price_cad
                < MARGIN_FLOOR_PCT,
            )
        )
        or 0
    )

    # "How long since the last scrape", not "how many rows are stale" - the
    # dev DB has 600k+ competitor_prices rows from a single scraper source
    # that hasn't run in weeks, so a row count reads as a six-figure number
    # that looks broken rather than informative. Time-since-last-scrape is
    # the actual freshness signal an executive glance needs, and stays
    # meaningful regardless of how many rows the source produces.
    newest_scrape = db.scalar(select(func.max(CompetitorPrice.scraped_at)))
    competitor_data_age_hours = ((utcnow() - newest_scrape).total_seconds() / 3600) if newest_scrape else None

    # ── Growth opportunities ────────────────────────────────────────────
    # A smaller, honestly-computable subset of the spec's four-row panel
    # (accessory attach, repeat purchase, price win, new products) - each
    # metric here is derived from data this app actually has, same
    # "honest subset" approach as dataquality.js's module docstring.

    def _accessory_attach_rate(rows):
        """Share of orders containing a non-Accessories item that also
        contain an Accessories item. Orders that are Accessories-only have
        nothing to "attach" to and are excluded from the denominator."""
        by_order: dict[int, set[str]] = {}
        for r in rows:
            by_order.setdefault(r.order_id, set()).add(r.category or "Other")
        host_orders = [cats for cats in by_order.values() if cats - {"Accessories"}]
        if not host_orders:
            return None
        return sum(1 for cats in host_orders if "Accessories" in cats) / len(host_orders)

    attach_rate = _accessory_attach_rate(item_rows)
    previous_attach_rate = _accessory_attach_rate(previous_item_rows)
    attach_delta_pts = (
        (attach_rate - previous_attach_rate) * 100 if attach_rate is not None and previous_attach_rate is not None else None
    )

    # Repeat-purchase revenue/cycle: orders in range placed by a customer
    # who also has an earlier order (any time before `since`, same store
    # scope as everything else on this page).
    order_user_ids = {o.user_id for o in orders if o.user_id is not None}
    repeat_revenue = Decimal("0")
    repeat_gap_days: list[float] = []
    if order_user_ids:
        history_stmt = select(Order.user_id, Order.placed_at).where(Order.user_id.in_(order_user_ids))
        if store_row:
            history_stmt = history_stmt.where(Order.store_id == store_row.id)
        history_by_user: dict[int, list] = {}
        for uid, placed_at in db.execute(history_stmt):
            history_by_user.setdefault(uid, []).append(placed_at)
        for o in orders:
            if o.user_id is None:
                continue
            prior = [d for d in history_by_user.get(o.user_id, []) if d < o.placed_at]
            if not prior:
                continue
            repeat_revenue += o.total
            repeat_gap_days.append((o.placed_at - max(prior)).total_seconds() / 86400)
    repeat_gap_days.sort()
    median_repeat_days = None
    if repeat_gap_days:
        mid = len(repeat_gap_days) // 2
        median_repeat_days = (
            repeat_gap_days[mid] if len(repeat_gap_days) % 2 else (repeat_gap_days[mid - 1] + repeat_gap_days[mid]) / 2
        )

    # Price wins: a real retail-price decrease this period whose product
    # now sits at/under every matched competitor's current price - i.e.
    # genuinely the best verified local price right now, not merely "we
    # changed it". Products with no matched competitor price can't be
    # judged a "win" either way and are excluded, same reasoning as
    # CompetitorPrice's own docstring on unmatched rows.
    price_changes = db.scalars(
        select(ProductPriceChange).where(
            ProductPriceChange.created_at >= since,
            ProductPriceChange.created_at < until,
            ProductPriceChange.new_price < ProductPriceChange.old_price,
        )
    ).all()
    changed_product_ids = {c.product_id for c in price_changes}
    price_win_count = 0
    if changed_product_ids:
        competitor_min = dict(
            db.execute(
                select(CompetitorPrice.product_id, func.min(CompetitorPrice.price))
                .where(CompetitorPrice.product_id.in_(changed_product_ids))
                .group_by(CompetitorPrice.product_id)
            ).all()
        )
        current_prices = dict(
            db.execute(select(Product.id, Product.retail_price_cad).where(Product.id.in_(changed_product_ids))).all()
        )
        for pid in changed_product_ids:
            comp_min = competitor_min.get(pid)
            our_price = current_prices.get(pid)
            if comp_min is not None and our_price is not None and our_price <= comp_min:
                price_win_count += 1

    new_product_count = (
        db.scalar(
            select(func.count())
            .select_from(Product)
            .where(Product.created_at >= since, Product.created_at < until, Product.is_delisted == False)
        )
        or 0
    )

    growth = {
        "accessory_attach_rate": attach_rate,
        "accessory_attach_delta_pts": attach_delta_pts,
        "repeat_revenue": repeat_revenue,
        "repeat_median_days": median_repeat_days,
        "price_win_count": price_win_count,
        "price_change_count": len(price_changes),
        "new_product_count": new_product_count,
    }

    return {
        "range": range,
        "range_since": since,
        "range_until": until,
        "store": store,
        "revenue": revenue,
        "order_count": order_count,
        "avg_order_value": avg_order_value,
        "previous_revenue": previous_revenue,
        "previous_order_count": previous_order_count,
        "previous_avg_order_value": previous_avg_order_value,
        "status_counts": status_counts,
        "top_products": [{"product_id": r.product_id, "name": r.product_name, "qty": r.qty, "revenue": r.revenue} for r in rows],
        "gross_margin_pct": gross_margin_pct,
        "previous_gross_margin_pct": previous_gross_margin_pct,
        "items_per_basket": items_per_basket,
        "previous_items_per_basket": previous_items_per_basket,
        "deliveries": deliveries,
        "previous_deliveries": previous_deliveries,
        "sales_trend": sales_trend,
        "basket_composition": basket_composition,
        "attention": {
            "low_or_out_stock": low_or_out_stock,
            "below_margin_floor": below_margin_floor,
            "competitor_data_age_hours": competitor_data_age_hours,
        },
        "growth": growth,
    }


# ── Inventory ────────────────────────────────────────────────────────────


@router.get("/inventory")
def inventory_status(
    store: str = Query(..., description="Store slug"),
    q: str | None = None,
    category: str | None = None,
    range: str = Query("last_30d", pattern=RANGE_PATTERN),
    range_start: date | None = Query(None, description="Required when range=custom"),
    range_end: date | None = Query(None, description="Required when range=custom"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["inventory"])),
):
    store_row = db.scalar(select(Store).where(Store.slug == store))
    if not store_row:
        raise HTTPException(status_code=404, detail=f"Unknown store '{store}'")

    stmt = select(Product).where(Product.is_delisted == False)
    if q:
        like = f"%{escape_like(q)}%"
        stmt = stmt.where(or_(Product.product_name.ilike(like, escape="\\"), Product.brand.ilike(like, escape="\\")))
    if category:
        stmt = stmt.where(Product.category == category)

    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    products = db.scalars(stmt.order_by(Product.product_name).limit(limit).offset(offset)).all()

    inv_rows = db.execute(
        select(StoreInventory.product_id, StoreInventory.stock_status).where(StoreInventory.store_id == store_row.id)
    ).all()
    stock_by_product = {r.product_id: r.stock_status for r in inv_rows}

    items = [
        {
            "product_id": p.id,
            "product_name": p.product_name,
            "brand": p.brand,
            "category": p.category,
            "retail_price_cad": p.retail_price_cad,
            "stock_status": stock_by_product.get(p.id, "unknown"),
        }
        for p in products
    ]

    # Status breakdown covers the *whole filtered set*, not just this page -
    # previously this counted only the (silently truncated) first 200 rows,
    # so the summary chips undercounted for any store/search wider than
    # that. Cheap enough as a second, unpaginated query over just the two
    # narrow columns needed.
    all_matching_ids = db.scalars(stmt.with_only_columns(Product.id)).all()
    counts: dict[str, int] = {}
    for pid in all_matching_ids:
        status = stock_by_product.get(pid, "unknown")
        counts[status] = counts.get(status, 0) + 1

    # ── Velocity / risk / action queue ──────────────────────────────────
    # A deliberately smaller subset of Wireframe 18's board: StoreInventory
    # only ever stored a stock *status* (in/low/out/unknown), never a real
    # on-hand quantity, and there's no purchase-order/receiving table in
    # this schema - so "days of supply", "ATP" and "open PO $" cannot be
    # honestly computed and are left out entirely rather than fabricated.
    # What *is* real: sales velocity from actual order history, and a
    # risk/action signal built from velocity + the real stock status.
    # Scoped to the whole store catalogue, not the paginated/searched
    # `items` above - same "second unpaginated query" reasoning as
    # `counts`, since a risk queue is a fixed operational view, not
    # filtered by whatever the staff member happened to type into search.
    since, until = resolve_range(range, range_start, range_end)
    range_days = max((until - since).total_seconds() / 86400, 1 / 24)

    velocity_rows = db.execute(
        select(OrderItem.product_id, func.sum(OrderItem.qty))
        .join(Order, OrderItem.order_id == Order.id)
        .where(Order.store_id == store_row.id, Order.placed_at >= since, Order.placed_at < until)
        .group_by(OrderItem.product_id)
    ).all()
    velocity_by_product = {pid: float(qty) / range_days for pid, qty in velocity_rows}

    # "Dead stock" uses a fixed 90-day lookback independent of the range
    # picker above - a short selected range (e.g. "Today") would flag
    # almost the entire catalogue as dead, which isn't a meaningful signal.
    dead_stock_since, _ = resolve_range("last_90d")
    sold_in_90d = {
        pid
        for (pid,) in db.execute(
            select(OrderItem.product_id.distinct())
            .join(Order, OrderItem.order_id == Order.id)
            .where(Order.store_id == store_row.id, Order.placed_at >= dead_stock_since)
        ).all()
    }

    # Narrow-column select, not full Product ORM rows - Product.attributes
    # is a scraper-owned JSONB blob rebuilt on every OCS catalogue import
    # (see that column's docstring), and pulling it across the wire for
    # every one of this store's 5000+ SKUs just to read id/name/category/
    # price turned this endpoint from ~2s into ~15s+ in practice.
    catalogue_rows = db.execute(
        select(Product.id, Product.product_name, Product.category, Product.retail_price_cad).where(Product.is_delisted == False)
    ).all()

    velocity_by_category: dict[str, float] = {}
    selling_now = 0
    stockout_risk_count = 0
    dead_stock_count = 0
    # Two passes: first classify every product and collect only the
    # at-risk candidates, then look up cost for just those - MSSQL caps
    # query parameters around 2100, so passing every one of this store's
    # 5000+ SKUs into _cost_by_product's IN(...) clause (as an earlier
    # version of this endpoint did) raised a "COUNT field incorrect"
    # DBAPIError. The candidate set here is realistically a handful.
    candidates = []
    for pid, product_name, category, retail_price_cad in catalogue_rows:
        status = stock_by_product.get(pid, "unknown")
        velocity = velocity_by_product.get(pid, 0.0)
        if velocity > 0:
            selling_now += 1
            bucket = category or "Other"
            velocity_by_category[bucket] = velocity_by_category.get(bucket, 0.0) + velocity

        is_stockout_risk = status in ("low", "out") and velocity > 0
        is_dead_stock = status == "in" and pid not in sold_in_90d
        if is_stockout_risk:
            stockout_risk_count += 1
        if is_dead_stock:
            dead_stock_count += 1
        if is_stockout_risk or is_dead_stock:
            candidates.append((pid, product_name, category, retail_price_cad, status, velocity))

    cost_by_product = _cost_by_product(db, {c[0] for c in candidates})

    action_queue = []
    for pid, product_name, category, retail_price_cad, status, velocity in candidates:
        cost = cost_by_product.get(pid)
        margin_per_day = float(retail_price_cad - cost) * velocity if cost is not None and retail_price_cad is not None else None
        if status == "out" and velocity > 0:
            action = "Reorder urgently - selling out"
        elif status == "low" and velocity > 0:
            action = "Reorder soon - limited stock, still selling"
        else:
            action = "Reduce reorder - no sales in 90 days"
        action_queue.append(
            {
                "product_id": pid,
                "product_name": product_name,
                "category": category,
                "stock_status": status,
                "units_per_day": round(velocity, 2),
                "margin_per_day": margin_per_day,
                "recommended_action": action,
            }
        )

    # Stockout risk (highest velocity first) surfaces before dead stock -
    # a product actively selling out is more urgent than one sitting idle.
    action_queue.sort(key=lambda r: (0 if r["stock_status"] in ("low", "out") else 1, -r["units_per_day"]))
    action_queue = action_queue[:10]

    return {
        "store": store_row.slug,
        "counts": counts,
        "items": items,
        "total": total,
        "range": range,
        "risk": {
            "selling_now": selling_now,
            "stockout_risk_count": stockout_risk_count,
            "dead_stock_count": dead_stock_count,
            "velocity_by_category": [
                {"category": c, "units_per_day": round(v, 2)}
                for c, v in sorted(velocity_by_category.items(), key=lambda kv: kv[1], reverse=True)
            ],
            "action_queue": action_queue,
        },
    }


# ── Product 360 ──────────────────────────────────────────────────────────


@router.get("/product360/{product_id}")
def product_360(
    product_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["product360"])),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    inventory = db.execute(
        select(Store.slug, Store.name, StoreInventory.stock_status, StoreInventory.updated_at)
        .join(StoreInventory, StoreInventory.store_id == Store.id)
        .where(StoreInventory.product_id == product_id)
    ).all()

    sales = db.execute(
        select(func.sum(OrderItem.qty), func.sum(OrderItem.unit_price * OrderItem.qty))
        .where(OrderItem.product_id == product_id)
    ).one()

    recent_audit = db.scalars(
        select(AuditLogEntry)
        .where(AuditLogEntry.target.ilike(f"%{escape_like(product.product_name)}%", escape="\\"))
        .order_by(AuditLogEntry.created_at.desc())
        .limit(10)
    ).all()

    # ── Package siblings ("package tabs") ───────────────────────────────
    # There's no explicit "canonical product" grouping in this schema, but
    # ocs_item_number IS shared across every size/pack variant of the same
    # real product (ocs_variant_number, the per-size SKU, is what's unique -
    # see Product's column comments) - a real, already-present grouping
    # key, not an invented one. Most products have no siblings at all
    # (single-size items); that's a legitimate empty case, not a bug.
    siblings = db.execute(
        select(Product.id, Product.size, Product.retail_price_cad, Product.is_delisted)
        .where(Product.ocs_item_number == product.ocs_item_number, Product.id != product_id)
        .order_by(Product.size)
    ).all()

    # ── Commercial performance ──────────────────────────────────────────
    # "28-day units" is the spec's own literal window (Wireframe 19), not
    # one of the shared named ranges in date_ranges.py - it's a fixed
    # internal metric on this page, not a user-selectable control.
    since_28d = utcnow() - timedelta(days=28)
    recent_sales = db.execute(
        select(func.sum(OrderItem.qty), func.sum(OrderItem.unit_price * OrderItem.qty))
        .join(Order, OrderItem.order_id == Order.id)
        .where(OrderItem.product_id == product_id, Order.placed_at >= since_28d)
    ).one()
    units_28d = recent_sales[0] or 0
    revenue_28d = recent_sales[1] or Decimal("0")

    cost = db.scalar(select(ProductInternalPricing.ocs_unit_price).where(ProductInternalPricing.product_id == product_id))
    margin_pct = float((product.retail_price_cad - cost) / product.retail_price_cad) if cost is not None and product.retail_price_cad else None

    # Repeat rate: of customers who've ever bought this exact product, what
    # share have bought it more than once - same "have they come back"
    # question admin_analytics.py asks store-wide, scoped to one SKU here.
    product_orders = db.execute(
        select(Order.user_id, Order.id).join(OrderItem, OrderItem.order_id == Order.id).where(OrderItem.product_id == product_id, Order.user_id.isnot(None))
    ).all()
    orders_by_user: dict[int, set[int]] = {}
    for uid, oid in product_orders:
        orders_by_user.setdefault(uid, set()).add(oid)
    repeat_rate_pct = (sum(1 for oids in orders_by_user.values() if len(oids) > 1) / len(orders_by_user) * 100) if orders_by_user else None

    # Accessory attach: of orders containing this product, what share also
    # contain an Accessories-category item - same real signal as
    # executive_summary's store-wide accessory_attach_rate, scoped to this
    # SKU. Meaningless (left None) for a product that's itself an
    # accessory - there's nothing to "attach" it to.
    accessory_attach_pct = None
    if product.category != "Accessories":
        order_ids_with_product = db.scalars(select(OrderItem.order_id.distinct()).where(OrderItem.product_id == product_id)).all()
        if order_ids_with_product:
            accessory_order_ids = db.scalars(
                select(OrderItem.order_id.distinct())
                .join(Product, OrderItem.product_id == Product.id)
                .where(OrderItem.order_id.in_(order_ids_with_product), Product.category == "Accessories")
            ).all()
            accessory_attach_pct = len(set(accessory_order_ids)) / len(order_ids_with_product) * 100

    # ── Price history ────────────────────────────────────────────────────
    # Real retail_price_cad edits (ProductPriceChange) - there's no stock-
    # quantity-over-time table to chart alongside it (see inventory_status's
    # comment on StoreInventory only ever storing a status, not a
    # quantity), so this is price history only, not the spec's combined
    # "price and stock history" chart.
    price_history = db.scalars(
        select(ProductPriceChange).where(ProductPriceChange.product_id == product_id).order_by(ProductPriceChange.created_at.desc()).limit(20)
    ).all()

    # ── Customer signals ─────────────────────────────────────────────────
    # The real subset of the spec's "Customer discovery signals" panel -
    # product views, comparison opens and similar-product clicks all need
    # page-view/usage-event tracking this app doesn't have (see
    # admin_analytics.py's own module docstring on that same gap). What's
    # real: customers who've actually watched, saved or are currently
    # carrying this product.
    watchlist_adds = db.scalar(select(func.count()).select_from(PriceWatch).where(PriceWatch.product_id == product_id)) or 0
    wishlist_saves = db.scalar(select(func.count()).select_from(WishlistItem).where(WishlistItem.product_id == product_id)) or 0
    in_carts_now = db.scalar(select(func.count()).select_from(CartItem).where(CartItem.product_id == product_id)) or 0

    return {
        "product": product,
        "inventory": [{"store": s, "store_name": n, "stock_status": st, "updated_at": u} for s, n, st, u in inventory],
        "siblings": [{"id": sid, "size": size, "retail_price_cad": price, "is_delisted": delisted} for sid, size, price, delisted in siblings],
        "lifetime_units_sold": sales[0] or 0,
        "lifetime_revenue": sales[1] or Decimal("0"),
        "audit_trail": [{"id": a.id, "actor": a.actor, "action": a.action, "target": a.target, "created_at": a.created_at} for a in recent_audit],
        "performance": {
            "units_28d": units_28d,
            "units_per_day": round(units_28d / 28, 2),
            "revenue_28d": revenue_28d,
            "revenue_per_day": round(float(revenue_28d) / 28, 2),
            "margin_pct": margin_pct,
            "repeat_rate_pct": round(repeat_rate_pct, 1) if repeat_rate_pct is not None else None,
            "accessory_attach_pct": round(accessory_attach_pct, 1) if accessory_attach_pct is not None else None,
        },
        "price_history": [{"old_price": c.old_price, "new_price": c.new_price, "created_at": c.created_at} for c in price_history],
        "signals": {
            "watchlist_adds": watchlist_adds,
            "wishlist_saves": wishlist_saves,
            "in_carts_now": in_carts_now,
        },
    }


# ── Delivery dispatch ────────────────────────────────────────────────────
# Brought closer to the UX/UI Wireframe Specification's "Delivery Dispatch
# and Exception Console" (section 8.5): store scoping (a dispatcher only
# ever sees/acts on their own store's deliveries - Order/StaffUser both
# carry a real store_id, this just wasn't enforced before), real employee
# assignment (delivery_driver was a serialized-but-never-written column,
# see models.py's Order docstring - "display-only, not a real dispatch/ETA
# system" - assigning it from an actual eligible-staff list makes it real),
# and a genuine failed-delivery/return exception path (see orders.py's new
# return_pending/returned statuses). What's still not real: a route
# map/live GPS timeline and "assigned/arriving" sub-states - this schema
# has no location-tracking or delivery-event table, only the same 3-state
# order status everything else already uses.

def _delivery_store_scope(stmt, staff: StaffUser):
    """Staff tied to one store (any role with a store_id - dispatcher,
    manager, ...) only see that store's deliveries. Platform admin
    (store_id is null) sees every store, matching require_staff_role's own
    admin short-circuit elsewhere."""
    if staff.store_id is not None:
        stmt = stmt.where(Order.store_id == staff.store_id)
    return stmt


def _get_delivery_order(db: Session, order_id: int, staff: StaffUser) -> Order:
    order = db.get(Order, order_id)
    if not order or order.fulfilment != "delivery":
        raise HTTPException(status_code=404, detail="Delivery order not found")
    if staff.store_id is not None and order.store_id != staff.store_id:
        raise HTTPException(status_code=404, detail="Delivery order not found")
    return order


def _delivery_order_out(o: Order, assignment: DeliveryAssignment | None = None) -> dict:
    return {
        "id": o.id,
        "order_number": o.order_number,
        "status": o.status,
        "status_label": STATUS_LABELS.get(o.status, o.status),
        "store": o.store.slug if o.store else None,
        "store_name": o.store.name if o.store else None,
        "contact_name": o.contact_name,
        "contact_phone": o.contact_phone,
        # Real now (CreateOrderRequest persists it) - null for orders
        # placed before this shipped, or for pickup orders.
        "delivery_address": o.delivery_address,
        "delivery_postal": o.delivery_postal,
        "delivery_unit_number": o.delivery_unit_number,
        "delivery_buzzer_code": o.delivery_buzzer_code,
        "fulfilment_slot": o.fulfilment_slot,
        "delivery_driver": o.delivery_driver,
        "total": o.total,
        "placed_at": o.placed_at,
        # Driver App Stage 3 - the real offer/accept/decline state, where
        # one exists, alongside (not replacing) delivery_driver above:
        # orders still dispatched the old staff-name-string way have no
        # DeliveryAssignment row at all, and that's fine - null here just
        # means "not using the driver-app flow for this order".
        "active_assignment": (
            {
                "id": assignment.id,
                "status": assignment.status,
                "driver_name": assignment.driver.name,
                "expires_at": assignment.expires_at,
            }
            if assignment
            else None
        ),
    }


@router.get("/delivery")
def delivery_queue(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["delivery"])),
):
    active = db.scalars(
        _delivery_store_scope(select(Order).where(Order.fulfilment == "delivery", Order.status.in_(DELIVERY_STATUSES)), staff)
        .order_by(Order.placed_at.desc())
        .limit(100)
    ).all()
    exceptions = db.scalars(
        _delivery_store_scope(select(Order).where(Order.fulfilment == "delivery", Order.status.in_(DELIVERY_EXCEPTION_STATUSES)), staff)
        .order_by(Order.placed_at.desc())
        .limit(50)
    ).all()

    # Eligible assignees: active staff at each order's own store - fetched
    # once for every store represented in the queue, not per row.
    store_ids = {o.store_id for o in active} | {o.store_id for o in exceptions}
    eligible_by_slug: dict[str, list[dict]] = {}
    eligible_drivers_by_slug: dict[str, list[dict]] = {}
    if store_ids:
        store_slugs = dict(db.execute(select(Store.id, Store.slug).where(Store.id.in_(store_ids))).all())
        staff_rows = db.execute(
            select(StaffUser.id, StaffUser.name, StaffUser.role, StaffUser.store_id).where(
                StaffUser.store_id.in_(store_ids), StaffUser.status == "active"
            )
        ).all()
        for sid, name, role, store_id in staff_rows:
            slug = store_slugs.get(store_id)
            if slug:
                eligible_by_slug.setdefault(slug, []).append({"id": sid, "name": name, "role": role})

        # Driver App Stage 3 - same idea, for the new "Offer to driver"
        # action: approved + online drivers at each represented store.
        driver_rows = db.execute(
            select(Driver.id, Driver.name, Driver.store_id).where(
                Driver.store_id.in_(store_ids),
                Driver.verification_status == "approved",
                Driver.is_online == True,  # noqa: E712 - mssql's IS operator only accepts NULL, not boolean literals
            )
        ).all()
        for did, name, store_id in driver_rows:
            slug = store_slugs.get(store_id)
            if slug:
                eligible_drivers_by_slug.setdefault(slug, []).append({"id": did, "name": name})

    # Latest DeliveryAssignment per order, if any - lazily expired/
    # reassigned here too (not just the background loop), so the queue
    # always reflects current truth the moment staff load the page.
    all_orders = list(active) + list(exceptions)
    assignment_by_order_id: dict[int, DeliveryAssignment] = {}
    if all_orders:
        order_ids = [o.id for o in all_orders]
        candidates = db.scalars(
            select(DeliveryAssignment)
            .where(DeliveryAssignment.order_id.in_(order_ids))
            .order_by(DeliveryAssignment.offered_at.desc())
        ).all()
        for a in candidates:
            assignment_by_order_id.setdefault(a.order_id, a)  # first hit per order_id is the latest, given the ORDER BY above
        for a in assignment_by_order_id.values():
            _expire_and_reassign(db, a)
        db.commit()

    return {
        "items": [_delivery_order_out(o, assignment_by_order_id.get(o.id)) for o in active],
        "exceptions": [_delivery_order_out(o, assignment_by_order_id.get(o.id)) for o in exceptions],
        "eligible_staff_by_store": eligible_by_slug,
        "eligible_drivers_by_store": eligible_drivers_by_slug,
    }


@router.post("/delivery/{order_id}/offer-to-driver")
def offer_to_driver(
    order_id: int,
    body: OfferToDriverRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["delivery"])),
):
    """
    Driver App Stage 3 - the real counterpart to assign_delivery below,
    additive rather than a replacement (see this stage's plan for why
    assign_delivery itself stays untouched). Creates a real offer a
    driver has to accept, rather than writing a name onto the order.
    """
    order = _get_delivery_order(db, order_id, staff)
    driver = db.get(Driver, body.driver_id)
    if not driver or driver.store_id != order.store_id or driver.verification_status != "approved" or not driver.is_online:
        raise HTTPException(status_code=422, detail="Not an eligible driver for this store")

    existing = db.scalar(
        select(DeliveryAssignment).where(
            DeliveryAssignment.order_id == order.id, DeliveryAssignment.status.in_(("offered", "accepted"))
        )
    )
    if existing:
        raise HTTPException(status_code=409, detail="This order already has an active driver assignment")

    distance_km, payout_amount = _compute_distance_and_payout(db, order)
    assignment = DeliveryAssignment(
        order_id=order.id,
        driver_id=driver.id,
        status="offered",
        expires_at=utcnow() + timedelta(seconds=OFFER_TIMEOUT_SECONDS),
        distance_km=distance_km,
        payout_amount=payout_amount,
    )
    db.add(assignment)
    log_audit(db, staff.name, "Offered delivery to driver", f"{order.order_number} -> {driver.name}")
    db.commit()
    db.refresh(assignment)
    send_driver_push(
        db,
        driver_id=driver.id,
        title="New delivery offer",
        body=f"{order.order_number} - respond within {OFFER_TIMEOUT_SECONDS} seconds",
    )
    return _delivery_order_out(order, assignment)


@router.patch("/delivery/{order_id}/assign")
def assign_delivery(
    order_id: int,
    body: AssignDeliveryRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["delivery"])),
):
    order = _get_delivery_order(db, order_id, staff)
    assignee = db.get(StaffUser, body.staff_id)
    if not assignee or assignee.status != "active" or assignee.store_id != order.store_id:
        raise HTTPException(status_code=422, detail="Not an eligible employee for this store")

    order.delivery_driver = assignee.name
    log_audit(db, staff.name, "Assigned delivery", f"{order.order_number} -> {assignee.name}")
    db.commit()
    return _delivery_order_out(order)


@router.patch("/delivery/{order_id}/advance")
def advance_delivery(
    order_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["delivery"])),
):
    order = _get_delivery_order(db, order_id, staff)
    advance_order_status(order)
    log_audit(db, staff.name, "Closed out delivery" if order.status == "delivered" else "Advanced delivery status", order.order_number)
    # order.user_id can be null for a phone order not yet linked to an
    # account via the in-store QR flow (see models.py's Order docstring) -
    # nothing to notify in that case.
    if order.user_id:
        notify(
            db,
            user_id=order.user_id,
            type="order_update",
            title="Order update",
            body=f"{order.order_number} is now {STATUS_LABELS.get(order.status, order.status)}",
        )
    db.commit()
    return {"id": order.id, "status": order.status}


@router.post("/delivery/{order_id}/fail")
def fail_delivery(
    order_id: int,
    body: FailDeliveryRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["delivery"])),
):
    """A failed *attempt*, not a cancellation - the order immediately
    becomes a return-to-store task (see DELIVERY_EXCEPTION_STATUSES),
    matching the spec's "failed attempt creates an immediate same-day
    return task" and "cannot close until same-store return is
    reconciled" rules."""
    order = _get_delivery_order(db, order_id, staff)
    if order.status != "out_for_delivery":
        raise HTTPException(status_code=400, detail="Only an order that's actually out for delivery can fail")

    order.status = "return_pending"
    detail = f"{order.order_number}" + (f" - {body.reason}" if body.reason else "")
    log_audit(db, staff.name, "Recorded failed delivery attempt", detail)
    if order.user_id:
        notify(
            db,
            user_id=order.user_id,
            type="order_update",
            title="Delivery attempt failed",
            body=f"We couldn't complete delivery for {order.order_number}. It's being returned to the store - contact support for next steps.",
        )
    db.commit()
    return _delivery_order_out(order)


@router.post("/delivery/{order_id}/return-received")
def confirm_delivery_return(
    order_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["delivery"])),
):
    order = _get_delivery_order(db, order_id, staff)
    if order.status != "return_pending":
        raise HTTPException(status_code=400, detail="No pending return to reconcile for this order")

    order.status = "returned"
    log_audit(db, staff.name, "Reconciled delivery return", order.order_number)
    db.commit()
    return _delivery_order_out(order)


# ── Data quality ─────────────────────────────────────────────────────────
# Brought closer to the UX/UI Wireframe Specification's "Data Quality and
# Source Operations" (section 8.6) with two real additions beyond the
# original product-integrity checks below: source health (derived from
# ScrapeJob history that app/scraping.py already writes on every run - see
# that model's docstring) and a real match queue for unmatched competitor
# listings (CompetitorPrice.product_id is NULL - see that column's own
# docstring on why that's an honest, common state, not an error). What's
# still not real: schema-drift detection and per-field source-vs-source
# conflict comparison - this app has exactly one live pricing source and
# one catalogue source, so there's no second source to disagree with yet.

SOURCE_JOB_TYPES = [
    ("ocs_import", "OCS catalogue import"),
    ("competitor_pricing", "Competitor pricing (bestbangforyourbud)"),
    ("direct_site_pricing", "Direct site pricing"),
]
# Same concept/magnitude as admin_market.py's PRICE_EVIDENCE_STALE_HOURS -
# a source that hasn't succeeded within this window reads as degraded even
# if its most recent attempt technically succeeded further back.
SOURCE_STALE_HOURS = 48


def _source_health(db: Session) -> list[dict]:
    rows = []
    for job_type, label in SOURCE_JOB_TYPES:
        recent = db.scalars(
            select(ScrapeJob).where(ScrapeJob.job_type == job_type).order_by(ScrapeJob.created_at.desc()).limit(5)
        ).all()
        last_run = recent[0] if recent else None
        last_success = next((j for j in recent if j.status == "succeeded"), None)
        recent_failures = sum(1 for j in recent if j.status == "failed")

        if not last_run:
            state = "never_run"
        elif last_run.status == "failed" or not last_success:
            state = "failed"
        else:
            hours_since = (utcnow() - last_success.finished_at).total_seconds() / 3600 if last_success.finished_at else None
            state = "degraded" if (hours_since is None or hours_since > SOURCE_STALE_HOURS or recent_failures > 0) else "healthy"

        rows.append(
            {
                "job_type": job_type,
                "label": label,
                "state": state,
                "last_run_status": last_run.status if last_run else None,
                "last_run_at": last_run.created_at if last_run else None,
                "last_success_at": last_success.finished_at if last_success else None,
                "recent_failures": recent_failures,
                # The spec's own "source run table" - individual runs, not
                # just the derived state above. Same rows ScrapeJob already
                # tracks for the Scraping controls tab's history view;
                # surfaced here too since a run's outcome is *why* a source
                # reads healthy/degraded/failed, not a separate fact.
                "recent_runs": [
                    {
                        "id": j.id,
                        "status": j.status,
                        "triggered_by": j.triggered_by,
                        "started_at": j.started_at,
                        "finished_at": j.finished_at,
                    }
                    for j in recent
                ],
            }
        )
    return rows


@router.get("/dataquality")
def data_quality(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["dataquality"])),
):
    base = select(Product).where(Product.is_delisted == False)

    # An impossible percentage (outside 0-100) or an inverted range (min >
    # max) on either side - the two bug classes the scraper's
    # _clean_percent_pair now guards against going forward
    # (mk-scraper/sources/ocs_catalogue.py), but a stale row from an older
    # catalogue drop that's no longer in the current file (never
    # updated/deleted by the upsert) can still carry one, so this stays a
    # live check rather than a one-time cleanup.
    def _bad_range(min_col, max_col):
        return or_(
            max_col > 100,
            min_col > 100,
            and_(min_col.isnot(None), max_col.isnot(None), min_col > max_col),
        )

    negative_price = base.where(Product.retail_price_cad < 0)
    invalid_thc_range = base.where(_bad_range(Product.thc_min, Product.thc_max))
    invalid_cbd_range = base.where(_bad_range(Product.cbd_min, Product.cbd_max))

    missing_price = db.scalars(base.where(Product.retail_price_cad.is_(None)).limit(50)).all()
    missing_image = db.scalars(base.where(or_(Product.image_url.is_(None), Product.image_url == "")).limit(50)).all()
    missing_description = db.scalars(
        base.where(or_(Product.short_description.is_(None), Product.short_description == "")).limit(50)
    ).all()
    negative_price_rows = db.scalars(negative_price.limit(50)).all()
    invalid_thc_rows = db.scalars(invalid_thc_range.limit(50)).all()
    invalid_cbd_rows = db.scalars(invalid_cbd_range.limit(50)).all()

    def _count(stmt):
        return db.scalar(select(func.count()).select_from(stmt.subquery()))

    def _sample(rows):
        return [{"id": p.id, "product_name": p.product_name} for p in rows[:10]]

    unmatched_stmt = select(CompetitorPrice).where(CompetitorPrice.product_id.is_(None))
    unmatched_count = _count(unmatched_stmt)
    unmatched_rows = db.scalars(unmatched_stmt.order_by(CompetitorPrice.scraped_at.desc()).limit(20)).all()

    return {
        "counts": {
            "missing_price": _count(base.where(Product.retail_price_cad.is_(None))),
            "missing_image": _count(base.where(or_(Product.image_url.is_(None), Product.image_url == ""))),
            "missing_description": _count(base.where(or_(Product.short_description.is_(None), Product.short_description == ""))),
            "negative_price": _count(negative_price),
            "invalid_thc_range": _count(invalid_thc_range),
            "invalid_cbd_range": _count(invalid_cbd_range),
        },
        "missing_price_sample": _sample(missing_price),
        "missing_image_sample": _sample(missing_image),
        "missing_description_sample": _sample(missing_description),
        "negative_price_sample": _sample(negative_price_rows),
        "invalid_thc_range_sample": _sample(invalid_thc_rows),
        "invalid_cbd_range_sample": _sample(invalid_cbd_rows),
        "source_health": _source_health(db),
        "match_queue": {
            "unmatched_count": unmatched_count,
            "sample": [
                {
                    "id": c.id,
                    "product_name_raw": c.product_name_raw,
                    "brand_raw": c.brand_raw,
                    "size_raw": c.size_raw,
                    "price": c.price,
                    "source": c.source,
                    "scraped_at": c.scraped_at,
                }
                for c in unmatched_rows
            ],
        },
    }


@router.patch("/dataquality/match/{competitor_price_id}")
def match_competitor_price(
    competitor_price_id: int,
    body: MatchCompetitorPriceRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["dataquality"])),
):
    """Manual resolution for the match queue above - the scraper's own
    name/brand matching (scraper-service's _match_products) runs
    unattended and doesn't always find a confident match; this is the real
    "assign/resolve" action the spec's match/conflict queues call for."""
    row = db.get(CompetitorPrice, competitor_price_id)
    if not row:
        raise HTTPException(status_code=404, detail="Competitor price row not found")
    product = db.get(Product, body.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    row.product_id = product.id
    log_audit(db, staff.name, "Manually matched competitor listing", f"{row.product_name_raw} -> {product.product_name}")
    db.commit()
    return {"id": row.id, "product_id": row.product_id}


@router.get("/dataquality/aliases", response_model=list[ValueAliasPublic])
def list_value_aliases(
    field: str,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["dataquality"])),
):
    """
    Current brand/category/sub_category alias rows for one field (see
    models.ValueAlias, app/value_alias_seed.py) - what GET /products/facets
    is actually displaying as canonical today, auto-seeded and manual rows
    together (see ValueAliasPublic.source).
    """
    return db.scalars(
        select(ValueAlias).where(ValueAlias.field == field).order_by(ValueAlias.raw_value)
    ).all()


@router.post("/dataquality/aliases", response_model=ValueAliasPublic)
def upsert_value_alias(
    body: UpsertValueAliasRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["dataquality"])),
):
    """
    Sets (field, raw_value) -> canonical_value, always as source="manual" -
    the only way a genuinely different spelling (not just casing), e.g.
    "Jay's" -> "Jays", gets merged, and the only way an auto-seeded label
    gets corrected. A "manual" row is never touched by value_alias_seed.py's
    reseeding, on this or any later raw_value in the same casing group.
    """
    row = db.scalar(
        select(ValueAlias).where(ValueAlias.field == body.field, ValueAlias.raw_value == body.raw_value)
    )
    if row:
        row.canonical_value = body.canonical_value
        row.source = "manual"
    else:
        row = ValueAlias(
            field=body.field, raw_value=body.raw_value, canonical_value=body.canonical_value, source="manual"
        )
        db.add(row)
    log_audit(db, staff.name, "Set value alias", f"{body.field}: {body.raw_value} -> {body.canonical_value}")
    db.commit()
    db.refresh(row)
    return row


# ── Reports ──────────────────────────────────────────────────────────────


@router.get("/reports")
def reports(
    type: str = Query("sales", pattern="^(sales|orders|inventory|delivery)$"),
    range: str = Query("last_30d", pattern=RANGE_PATTERN),
    range_start: date | None = Query(None, description="Required when range=custom"),
    range_end: date | None = Query(None, description="Required when range=custom"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["reports"])),
):
    # Dispatchers only get the delivery report - matches selectReportType()'s
    # `allowed = staffRole!=='dispatcher' || type==='delivery'` in the source.
    if staff.role == "dispatcher" and type != "delivery":
        raise HTTPException(status_code=403, detail="Not permitted for this role")

    since, until = resolve_range(range, range_start, range_end)
    orders = db.scalars(select(Order).where(Order.placed_at >= since, Order.placed_at < until)).all()

    if type == "sales":
        rows = [{"label": "Revenue", "value": f"${sum((o.total for o in orders), Decimal('0'))}"},
                {"label": "Orders", "value": str(len(orders))},
                {"label": "Avg order value", "value": f"${(sum((o.total for o in orders), Decimal('0')) / len(orders)) if orders else 0}"}]
    elif type == "orders":
        counts: dict[str, int] = {}
        for o in orders:
            counts[o.status] = counts.get(o.status, 0) + 1
        rows = [{"label": k, "value": str(v)} for k, v in counts.items()]
    elif type == "delivery":
        delivery_orders = [o for o in orders if o.fulfilment == "delivery"]
        rows = [{"label": "Delivery orders", "value": str(len(delivery_orders))},
                {"label": "Delivered", "value": str(sum(1 for o in delivery_orders if o.status == "delivered"))}]
    else:  # inventory
        counts = db.execute(select(StoreInventory.stock_status, func.count()).group_by(StoreInventory.stock_status)).all()
        rows = [{"label": status or "unknown", "value": str(count)} for status, count in counts]
        if not rows:
            rows = [{"label": "No inventory data yet", "value": "0"}]

    return {"type": type, "range": range, "rows": rows}


@router.get("/reports/export")
def export_report(
    type: str = Query("sales", pattern="^(sales|orders|inventory|delivery)$"),
    range: str = Query("last_30d", pattern=RANGE_PATTERN),
    range_start: date | None = Query(None, description="Required when range=custom"),
    range_end: date | None = Query(None, description="Required when range=custom"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["reports"])),
):
    """A real CSV, not simulated - the source's export button just shows a
    toast; this actually streams the same rows /admin/reports returns."""
    data = reports(type=type, range=range, range_start=range_start, range_end=range_end, db=db, staff=staff)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Metric", "Value"])
    for row in data["rows"]:
        writer.writerow([row["label"], row["value"]])
    buf.seek(0)

    log_audit(db, staff.name, "Exported report", f"{type} · {range}")
    db.commit()

    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={type}_{range}.csv"},
    )


TOP_ITEMS_LIMIT = 20


def _resolve_top_items_scope(
    db: Session, scope: str, store: str | None, city: str | None, radius_km: float
) -> tuple[list[int], list[str]]:
    """
    Returns (store_ids, resolved_store_names) for the requested scope.
    `resolved_store_names` is surfaced in the response so staff can see
    exactly which real MK stores a "city" query matched - an empty list is
    an honest "no MK store within radius," not an error.
    """
    if scope == "global":
        stores = db.scalars(select(Store)).all()
        return [s.id for s in stores], [s.name for s in stores]

    if scope == "store":
        if not store:
            raise HTTPException(status_code=422, detail="store is required when scope=store")
        store_row = db.scalar(select(Store).where(Store.slug == store))
        if not store_row:
            raise HTTPException(status_code=404, detail=f"Unknown store '{store}'")
        return [store_row.id], [store_row.name]

    if scope == "city":
        if not city:
            raise HTTPException(status_code=422, detail="city is required when scope=city")
        key = city.strip().lower()
        cached = db.get(CityGeocode, key)
        if cached:
            lat, lng = float(cached.latitude), float(cached.longitude)
        else:
            try:
                found = nominatim_lookup({"q": city, "country": "Canada"})
            except GeocodingUnavailable as exc:
                raise HTTPException(status_code=502, detail="Couldn't reach the geocoding service - try again shortly") from exc
            if not found:
                raise HTTPException(status_code=404, detail=f"Couldn't locate '{city}'")
            lat, lng = found
            db.add(CityGeocode(city=key, latitude=lat, longitude=lng))
            db.commit()

        stores = db.scalars(select(Store).where(Store.latitude.isnot(None), Store.longitude.isnot(None))).all()
        nearby = [s for s in stores if haversine_km(lat, lng, float(s.latitude), float(s.longitude)) <= radius_km]
        return [s.id for s in nearby], [s.name for s in nearby]

    raise HTTPException(status_code=422, detail="scope must be 'store', 'city', or 'global'")


@router.get("/reports/top-items", response_model=TopOrderedItemsResponse)
def top_ordered_items(
    scope: str = Query("global", pattern="^(store|city|global)$"),
    store: str | None = None,
    city: str | None = None,
    radius_km: float = Query(30, gt=0),
    range: str = Query("all", pattern=TOP_ITEMS_RANGE_PATTERN),
    range_start: date | None = Query(None, description="Required when range=custom"),
    range_end: date | None = Query(None, description="Required when range=custom"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["reports"])),
):
    """
    Real top-20-by-quantity-sold report over actual Order/OrderItem rows -
    no simulated data. `scope=city` reuses the same geocoding + haversine
    approach as the customer-facing postal-code search distance feature
    (see app/geocoding.py), since MK's own Store model only has 2 real
    locations with no separate "city" grouping otherwise.
    """
    store_ids, resolved_names = _resolve_top_items_scope(db, scope, store, city, radius_km)

    if not store_ids:
        return TopOrderedItemsResponse(scope=scope, range=range, resolved_stores=[], rows=[])

    since, until = (None, None) if range == "all" else resolve_range(range, range_start, range_end)

    stmt = (
        select(
            Product.id,
            Product.product_name,
            Product.brand,
            Product.category,
            Product.size,
            func.sum(OrderItem.qty).label("total_qty"),
            func.count(func.distinct(Order.id)).label("order_count"),
            func.sum(OrderItem.qty * OrderItem.unit_price).label("revenue"),
        )
        .select_from(OrderItem)
        .join(Order, Order.id == OrderItem.order_id)
        .join(Product, Product.id == OrderItem.product_id)
        .where(Order.store_id.in_(store_ids))
        .group_by(Product.id, Product.product_name, Product.brand, Product.category, Product.size)
        .order_by(func.sum(OrderItem.qty).desc())
        .limit(TOP_ITEMS_LIMIT)
    )
    if since is not None:
        stmt = stmt.where(Order.placed_at >= since, Order.placed_at < until)

    rows = db.execute(stmt).all()

    return TopOrderedItemsResponse(
        scope=scope,
        range=range,
        resolved_stores=resolved_names,
        rows=[
            TopOrderedItemRow(
                rank=i + 1,
                product_id=r.id,
                product_name=r.product_name,
                brand=r.brand,
                category=r.category,
                size=r.size,
                total_qty=int(r.total_qty),
                order_count=r.order_count,
                revenue=r.revenue,
            )
            for i, r in enumerate(rows)
        ],
    )


@router.get("/reports/top-items/export")
def export_top_ordered_items(
    scope: str = Query("global", pattern="^(store|city|global)$"),
    store: str | None = None,
    city: str | None = None,
    radius_km: float = Query(30, gt=0),
    range: str = Query("all", pattern=TOP_ITEMS_RANGE_PATTERN),
    range_start: date | None = Query(None, description="Required when range=custom"),
    range_end: date | None = Query(None, description="Required when range=custom"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["reports"])),
):
    """A real CSV of the same rows /admin/reports/top-items returns - same
    csv/io/StreamingResponse pattern as export_report above."""
    data = top_ordered_items(
        scope=scope, store=store, city=city, radius_km=radius_km, range=range, range_start=range_start, range_end=range_end, db=db, staff=staff
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Rank", "Product", "Brand", "Category", "Size", "Total Qty Sold", "Orders", "Revenue (CAD)"])
    for row in data.rows:
        writer.writerow([row.rank, row.product_name, row.brand, row.category, row.size, row.total_qty, row.order_count, row.revenue])
    buf.seek(0)

    scope_label = store or city or "global"
    log_audit(db, staff.name, "Exported top ordered items report", f"{scope}:{scope_label} · {range}")
    db.commit()

    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=top_items_{scope}_{range}.csv"},
    )


# ── Staff & roles ────────────────────────────────────────────────────────


@router.get("/staff", response_model=StaffListResponse)
def list_staff(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["staffroles"])),
):
    total = db.scalar(select(func.count()).select_from(StaffUser))
    items = db.scalars(select(StaffUser).order_by(StaffUser.name).limit(limit).offset(offset)).all()
    return StaffListResponse(items=items, total=total)


@router.post("/staff")
def invite_staff(
    body: InviteStaffRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["staffroles"])),
):
    # require_staff_role above only checks *this tab's* access (any
    # "manager" gets in) - it doesn't stop a manager from minting a brand
    # new super-admin account, which would bypass every other tab's role
    # check in the system. Granting "admin" is deliberately restricted to
    # callers who are already "admin", same as update_staff_role below.
    if body.role == "admin" and staff.role != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can grant the admin role")

    email = body.email.strip().lower()
    if db.scalar(select(StaffUser).where(func.lower(StaffUser.email) == email)):
        raise HTTPException(status_code=400, detail="A staff account with that email already exists")

    store = db.scalar(select(Store).where(Store.slug == body.store))
    if not store:
        raise HTTPException(status_code=404, detail=f"Unknown store '{body.store}'")

    # No email provider is wired up (see mk-backend/README.md), so there's
    # no invite email to send - the temp password is returned once here for
    # the manager to share directly, rather than silently doing nothing.
    temp_password = secrets.token_urlsafe(9)
    new_staff = StaffUser(
        name=body.name,
        email=email,
        password_hash=hash_password(temp_password),
        role=body.role,
        store_id=store.id,
        status="active",
    )
    db.add(new_staff)
    log_audit(db, staff.name, "Invited new staff member", body.name)
    try:
        db.commit()
    except IntegrityError:
        # Same race as auth.py's signup: the pre-check above can't close
        # two near-simultaneous invites for differently-cased versions of
        # the same email. The functional unique index on lower(email) (see
        # migrations.py) is what actually stops the second one.
        db.rollback()
        raise HTTPException(status_code=400, detail="A staff account with that email already exists")
    db.refresh(new_staff)

    return {"staff": StaffPublic.model_validate(new_staff), "temp_password": temp_password}


@router.patch("/staff/{staff_id}/role", response_model=StaffPublic)
def update_staff_role(
    staff_id: int,
    body: UpdateStaffRoleRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["staffroles"])),
):
    target = db.get(StaffUser, staff_id)
    if not target:
        raise HTTPException(status_code=404, detail="Staff member not found")

    # Same restriction as invite_staff above, in both directions: a manager
    # can't promote anyone (including themselves) to admin, and can't demote
    # an existing admin either - only an admin can touch the admin role at
    # all, otherwise "manager" is effectively unrestricted.
    if (body.role == "admin" or target.role == "admin") and staff.role != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can grant or change the admin role")

    target.role = body.role
    log_audit(db, staff.name, f"Changed role to {body.role}", target.name)
    db.commit()
    db.refresh(target)
    return target


@router.post("/staff/{staff_id}/toggle-suspend", response_model=StaffPublic)
def toggle_suspend(
    staff_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["staffroles"])),
):
    target = db.get(StaffUser, staff_id)
    if not target:
        raise HTTPException(status_code=404, detail="Staff member not found")

    # Same restriction as invite_staff/update_staff_role above - only an
    # admin can touch an admin account, otherwise "manager" (the only role
    # with staffroles access) could lock out a super-admin.
    if target.role == "admin" and staff.role != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can suspend or reactivate an admin account")

    target.status = "suspended" if target.status == "active" else "active"
    log_audit(db, staff.name, "Suspended staff account" if target.status == "suspended" else "Reactivated staff account", target.name)
    db.commit()
    db.refresh(target)
    return target


@router.delete("/staff/{staff_id}")
def delete_staff(
    staff_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["staffroles"])),
):
    target = db.get(StaffUser, staff_id)
    if not target:
        raise HTTPException(status_code=404, detail="Staff member not found")

    # Same restriction as invite_staff/update_staff_role/toggle_suspend
    # above - only an admin can touch an admin account.
    if target.role == "admin" and staff.role != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can delete an admin account")
    if target.id == staff.id:
        raise HTTPException(status_code=400, detail="You can't delete your own account")

    # Unlike suspend (fully reversible), a hard delete would silently erase
    # this staff member's name from any brand-edit they've approved/rejected
    # (BrandProductEditRequest.reviewed_by is a real FK, not just a display
    # string) - blocked rather than cascaded, so that review history (who
    # approved what, and when) never quietly disappears. Suspend is the
    # right tool once a staff member has real history; delete is for a
    # mis-invited account that was never actually used.
    has_review_history = db.scalar(
        select(func.count()).select_from(BrandProductEditRequest).where(BrandProductEditRequest.reviewed_by == staff_id)
    )
    if has_review_history:
        raise HTTPException(
            status_code=409,
            detail="This staff member has brand-edit review history on file - suspend the account instead of deleting it.",
        )

    log_audit(db, staff.name, "Deleted staff account", target.name)
    db.delete(target)
    db.commit()
    return {"status": "ok"}


# ── Audit log ────────────────────────────────────────────────────────────


@router.get("/audit-log", response_model=AuditLogResponse)
def audit_log(
    q: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["auditlog"])),
):
    stmt = select(AuditLogEntry)
    if q:
        like = f"%{escape_like(q)}%"
        stmt = stmt.where(
            or_(
                AuditLogEntry.actor.ilike(like, escape="\\"),
                AuditLogEntry.action.ilike(like, escape="\\"),
                AuditLogEntry.target.ilike(like, escape="\\"),
            )
        )
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    entries = db.scalars(stmt.order_by(AuditLogEntry.created_at.desc()).limit(limit).offset(offset)).all()
    return AuditLogResponse(items=entries, total=total)


# ── Login activity ───────────────────────────────────────────────────────
# Separate from the audit log above: this is every sign-in *attempt*
# (customer or staff, success or failure) with IP/device info, not staff-
# mutating admin actions after sign-in. Same role gate as the audit log -
# reuses ADMIN_TAB_ROLES["auditlog"] rather than adding a brand-new tab key,
# since it's surfaced as a section on the existing Audit log page.


@router.get("/login-events", response_model=LoginEventResponse)
def login_events(
    actor_type: str | None = Query(None, pattern="^(customer|staff)$"),
    q: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["auditlog"])),
):
    stmt = select(LoginEvent)
    if actor_type:
        stmt = stmt.where(LoginEvent.actor_type == actor_type)
    if q:
        stmt = stmt.where(LoginEvent.email.ilike(f"%{escape_like(q)}%", escape="\\"))
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    entries = db.scalars(stmt.order_by(LoginEvent.created_at.desc()).limit(limit).offset(offset)).all()
    return LoginEventResponse(items=entries, total=total)
