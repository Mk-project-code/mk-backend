"""
Business analytics for staff - deeper aggregates than /admin/executive's
top-line KPIs, computed entirely from data that already exists (orders,
rewards accounts, order line items). This *is* a real, built endpoint
backing the "Analytics & usability" admin tab - see admin.py's module
docstring, which corrects an earlier stale claim that the tab was
unimplemented. What this endpoint deliberately does NOT add is any
page-view/usage tracking (clicks, session duration, funnel drop-off) - a
real gap, but a separate, much bigger piece of infrastructure than
computing aggregates from orders/rewards/line-items that already exist.

A new router file, same reasoning as admin_users.py/admin_items.py.
"""

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.date_ranges import RANGE_PATTERN, resolve_range
from app.models import Order, OrderItem, Product, RewardsAccount, StaffUser
from app.routers.rewards import tier_for
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role

router = APIRouter(prefix="/admin", tags=["admin-analytics"])


@router.get("/analytics")
def analytics(
    range: str = Query("last_90d", pattern=RANGE_PATTERN),
    range_start: date | None = Query(None, description="Required when range=custom"),
    range_end: date | None = Query(None, description="Required when range=custom"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["analytics"])),
):
    since, until = resolve_range(range, range_start, range_end)

    # Repeat-purchase rate: of customers with at least one order (any time,
    # not just this range - "have they ever come back" is the real
    # question), what fraction have more than one.
    order_counts = db.execute(
        select(Order.user_id, func.count()).where(Order.user_id.isnot(None)).group_by(Order.user_id)
    ).all()
    customers_with_orders = len(order_counts)
    repeat_customers = sum(1 for _, count in order_counts if count > 1)
    repeat_purchase_rate_pct = (repeat_customers / customers_with_orders * 100) if customers_with_orders else None

    # Rewards-tier distribution across every account - reuses the exact
    # same tier_for() the customer-facing /rewards endpoint uses, so this
    # can never drift from what a customer actually sees as their tier.
    balances = db.scalars(select(RewardsAccount.points_balance)).all()
    tier_distribution: dict[str, int] = {}
    for balance in balances:
        name = tier_for(balance)["name"]
        tier_distribution[name] = tier_distribution.get(name, 0) + 1

    # Category revenue trend, month by month within the range - shaped as
    # one row per month with a key per category, which is exactly what
    # recharts wants for a multi-series chart (see
    # components/account/PurchaseInsights.js's existing pattern). Grouped
    # in Python rather than SQL's date_trunc(), which is Postgres-only and
    # raised a 500 on every call against this app's real MSSQL database
    # (`'date_trunc' is not a recognized built-in function name`) - same
    # "aggregate in Python, not DB-specific SQL" approach already used for
    # /admin/executive's daily sales_trend.
    rows = db.execute(
        select(Order.placed_at, Product.category, OrderItem.unit_price, OrderItem.qty)
        .select_from(OrderItem)
        .join(Order, OrderItem.order_id == Order.id)
        .join(Product, OrderItem.product_id == Product.id)
        .where(Order.placed_at >= since, Order.placed_at < until)
    ).all()
    trend: dict[str, dict[str, float]] = {}
    for placed_at, category, unit_price, qty in rows:
        key = placed_at.strftime("%Y-%m")
        bucket = trend.setdefault(key, {})
        label = category or "Uncategorized"
        bucket[label] = bucket.get(label, 0.0) + float(unit_price * qty)

    return {
        "range": range,
        "customers_with_orders": customers_with_orders,
        "repeat_customers": repeat_customers,
        "repeat_purchase_rate_pct": repeat_purchase_rate_pct,
        "rewards_tier_distribution": tier_distribution,
        "category_revenue_trend": [{"month": month, **categories} for month, categories in sorted(trend.items())],
    }
