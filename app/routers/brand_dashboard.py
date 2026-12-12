"""
Brand-facing Home dashboard aggregate - mirrors admin.py's executive_summary
aggregation pattern (item-level rows for a date range + the same-length
previous window, Python-side grouping since MSSQL has no date_trunc) but
scoped to one brand's own products, with a second unscoped query alongside
it for the market-wide totals market_share_pct needs as a denominator.
"""

from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.date_ranges import RANGE_PATTERN, previous_window, resolve_range
from app.models import BrandUser, Order, OrderItem, Product
from app.routers.brand_auth import require_brand
from app.schemas import (
    BrandCategoryPerformance,
    BrandDashboardResponse,
    BrandDashboardStat,
    BrandIncompleteProduct,
    BrandRevenuePoint,
    BrandTopProduct,
)

router = APIRouter(prefix="/brand", tags=["brand"])

# Products this thin categorized into their own bar before everything else
# collapses into "Other" - matches the mock's 7-row category list.
MAX_CATEGORY_ROWS = 7
TOP_PRODUCT_LIMIT = 5


def _item_rows(db: Session, since, until, brand_name: str | None):
    stmt = (
        select(OrderItem.product_id, OrderItem.qty, OrderItem.unit_price, Order.placed_at, Product.category, Product.product_name, Product.ocs_item_number, Product.image_url)
        .join(Order, OrderItem.order_id == Order.id)
        .join(Product, OrderItem.product_id == Product.id)
        .where(Order.placed_at >= since, Order.placed_at < until)
    )
    if brand_name is not None:
        stmt = stmt.where(Product.brand == brand_name)
    return db.execute(stmt).all()


def _revenue(rows) -> Decimal:
    return sum((r.unit_price * r.qty for r in rows), Decimal("0"))


def _units(rows) -> int:
    return sum(r.qty for r in rows)


def _week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


@router.get("/dashboard", response_model=BrandDashboardResponse)
def get_brand_dashboard(
    range: str = Query("last_30d", pattern=RANGE_PATTERN),
    range_start: date | None = Query(None, description="Required when range=custom"),
    range_end: date | None = Query(None, description="Required when range=custom"),
    weeks: int = Query(12, ge=4, le=26, description="Weeks back for the sales trend chart"),
    db: Session = Depends(get_db),
    brand: BrandUser = Depends(require_brand),
):
    since, until = resolve_range(range, range_start, range_end)
    previous_since, previous_until = previous_window(since, until)

    own_rows = _item_rows(db, since, until, brand.brand_name)
    previous_own_rows = _item_rows(db, previous_since, previous_until, brand.brand_name)
    market_rows = _item_rows(db, since, until, None)
    previous_market_rows = _item_rows(db, previous_since, previous_until, None)

    total_sales = BrandDashboardStat(current=_revenue(own_rows), previous=_revenue(previous_own_rows))
    units_sold = BrandDashboardStat(current=_units(own_rows), previous=_units(previous_own_rows))

    active_skus = BrandDashboardStat(
        current=len({r.product_id for r in own_rows}),
        previous=len({r.product_id for r in previous_own_rows}),
    )

    market_revenue = _revenue(market_rows)
    previous_market_revenue = _revenue(previous_market_rows)
    market_share_pct = BrandDashboardStat(
        current=(total_sales.current / market_revenue * 100) if market_revenue else Decimal("0"),
        previous=(total_sales.previous / previous_market_revenue * 100) if previous_market_revenue else Decimal("0"),
    )

    category_revenue: dict[str, Decimal] = {}
    for r in own_rows:
        category = r.category or "Other"
        category_revenue[category] = category_revenue.get(category, Decimal("0")) + r.unit_price * r.qty

    ranked_categories = sorted(category_revenue.items(), key=lambda kv: kv[1], reverse=True)
    top_categories = ranked_categories[:MAX_CATEGORY_ROWS]
    other_revenue = sum((rev for _cat, rev in ranked_categories[MAX_CATEGORY_ROWS:]), Decimal("0"))
    if other_revenue > 0:
        top_categories = top_categories + [("Other", other_revenue)]

    category_performance = [
        BrandCategoryPerformance(
            category=category,
            revenue=revenue,
            pct_of_total=(revenue / total_sales.current * 100) if total_sales.current else Decimal("0"),
        )
        for category, revenue in top_categories
    ]

    def _product_agg(rows):
        agg: dict[int, dict] = {}
        for r in rows:
            entry = agg.setdefault(
                r.product_id,
                {"product_name": r.product_name, "sku": r.ocs_item_number, "image_url": r.image_url, "qty": 0},
            )
            entry["qty"] += r.qty
        return agg

    current_by_product = _product_agg(own_rows)
    previous_by_product = _product_agg(previous_own_rows)

    ranked_products = sorted(current_by_product.items(), key=lambda kv: kv[1]["qty"], reverse=True)
    top_products = [
        BrandTopProduct(
            product_id=pid,
            product_name=info["product_name"],
            sku=info["sku"],
            image_url=info["image_url"],
            qty=info["qty"],
            previous_qty=previous_by_product.get(pid, {}).get("qty", 0),
        )
        for pid, info in ranked_products[:TOP_PRODUCT_LIMIT]
    ]
    slowest_products = [
        BrandTopProduct(
            product_id=pid,
            product_name=info["product_name"],
            sku=info["sku"],
            image_url=info["image_url"],
            qty=info["qty"],
            previous_qty=previous_by_product.get(pid, {}).get("qty", 0),
        )
        for pid, info in list(reversed(ranked_products))[:TOP_PRODUCT_LIMIT]
    ]

    trend_until = until
    trend_since = trend_until - timedelta(weeks=weeks)
    trend_own_rows = _item_rows(db, trend_since, trend_until, brand.brand_name)
    trend_market_rows = _item_rows(db, trend_since, trend_until, None)

    weekly: dict[date, dict] = {}
    for r in trend_own_rows:
        wk = _week_start(r.placed_at.date())
        bucket = weekly.setdefault(wk, {"brand_revenue": Decimal("0"), "market_revenue": Decimal("0")})
        bucket["brand_revenue"] += r.unit_price * r.qty
    for r in trend_market_rows:
        wk = _week_start(r.placed_at.date())
        bucket = weekly.setdefault(wk, {"brand_revenue": Decimal("0"), "market_revenue": Decimal("0")})
        bucket["market_revenue"] += r.unit_price * r.qty

    sales_trend = [
        BrandRevenuePoint(
            week_start=wk.isoformat(),
            label=wk.strftime("%b %d"),
            brand_revenue=bucket["brand_revenue"],
            market_revenue=bucket["market_revenue"],
        )
        for wk, bucket in sorted(weekly.items())
    ]

    incomplete_products: list[BrandIncompleteProduct] = []
    brand_products = db.scalars(
        select(Product).where(Product.brand == brand.brand_name, Product.is_delisted == False)
    ).all()
    for p in brand_products:
        missing = []
        if not p.image_url:
            missing.append("Photo")
        if not p.short_description:
            missing.append("Description")
        if not p.terpenes:
            missing.append("Terpene profile")
        if p.thc_min is None or p.thc_max is None:
            missing.append("THC/CBD levels")
        if missing:
            incomplete_products.append(BrandIncompleteProduct(product_id=p.id, product_name=p.product_name, missing_fields=missing))
        if len(incomplete_products) >= 5:
            break

    return BrandDashboardResponse(
        range=range,
        total_sales=total_sales,
        units_sold=units_sold,
        market_share_pct=market_share_pct,
        active_skus=active_skus,
        category_performance=category_performance,
        top_products=top_products,
        slowest_products=slowest_products,
        sales_trend=sales_trend,
        incomplete_products=incomplete_products,
    )
