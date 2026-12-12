"""
Market & Pricing desk - the one admin tab explicitly never built in the
original conversion (see admin.py's module docstring), because it needed
competitor-price data that only exists now via scraper-service. Surfaces
MK's own stores + competitor stores (with real lat/long where the source
provides it - AGCO does, bestbangforyourbud.com doesn't, see
CompetitorStore's docstring) for the map, plus honest aggregate stats
computed from real joins only - same "no fabricated numbers" discipline
`/products/{id}/market` already follows.
"""

import statistics
from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import CompetitorPrice, CompetitorStore, Product, ProductInternalPricing, ProductPriceChange, StaffUser, Store
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import MarketDeskResponse, MarketDeskSummary
from app.search_utils import escape_like
from app.security import utcnow

router = APIRouter(prefix="/admin/market", tags=["admin-market"])

# Same 10% floor Wireframe 17 and the Executive "Attention required" panel
# both use (see admin.py's MARGIN_FLOOR_PCT) - not redefined identically in
# two files on purpose; a pricing desk and an executive dashboard flagging
# a *different* floor for the same product would be a real trust bug.
MARGIN_FLOOR_PCT = Decimal("0.10")

# Competitor evidence older than this isn't used to drive a recommendation -
# matches the spec's own "Stale market data" rule (section 3's product
# status language table: "not used for lowest-price calculation"). Longer
# than Executive's 24h competitor-data-age warning threshold because a
# price recommendation is a heavier action than a dashboard flag, and
# scrape cadence here is real-world infrequent (see that panel's own
# comment on this app's actual scrape history).
PRICE_EVIDENCE_STALE_HOURS = 48


def _price_floor(cost: Decimal) -> Decimal:
    return cost / (Decimal("1") - MARGIN_FLOOR_PCT)


@router.get("", response_model=MarketDeskResponse)
def market_desk(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["market"])),
):
    mk_stores = db.scalars(select(Store).order_by(Store.name)).all()
    competitor_stores = db.scalars(select(CompetitorStore).order_by(CompetitorStore.name)).all()

    matched_products = db.scalar(
        select(func.count(func.distinct(CompetitorPrice.product_id))).where(CompetitorPrice.product_id.isnot(None))
    ) or 0
    unmatched_listings = db.scalar(
        select(func.count()).select_from(CompetitorPrice).where(CompetitorPrice.product_id.is_(None))
    ) or 0

    priced_rows = db.execute(
        select(CompetitorPrice.price, Product.retail_price_cad)
        .join(Product, CompetitorPrice.product_id == Product.id)
        .where(CompetitorPrice.product_id.isnot(None), Product.retail_price_cad.isnot(None))
    ).all()
    deltas = [float((competitor_price - mk_price) / mk_price * 100) for competitor_price, mk_price in priced_rows if mk_price]

    return MarketDeskResponse(
        mk_stores=mk_stores,
        competitor_stores=competitor_stores,
        summary=MarketDeskSummary(
            matched_products=matched_products,
            unmatched_listings=unmatched_listings,
            avg_price_delta_pct=statistics.mean(deltas) if deltas else None,
        ),
    )


# ── Pricing queue ────────────────────────────────────────────────────────
# Wireframe 17's pricing terminal, scoped to what's real here: a safe
# recommended target (current price, or the lowest *fresh* matched
# competitor price, whichever is higher, never below the margin floor) and
# a one-click apply that's the *same* mutation Items already exposes
# (PATCH /admin/products/{id}) - not a parallel pricing-write path. There
# is no separate POS/publish step to model: this app's own database is the
# live storefront price, so "publish" and "reconcile" don't apply the way
# the spec's wireframe (written for a store with an external POS) assumes;
# omitted rather than faked. "Rollback" is real, though - it restores the
# price from the most recent genuine ProductPriceChange row.


def _pricing_evidence(db: Session, q: str | None):
    """One set-based aggregate over every matched product - not a Python
    loop over full Product ORM rows (see admin.py's inventory_status
    comment on why that was slow), and not an IN(...) over thousands of
    ids (see that same endpoint's comment on MSSQL's ~2100 param cap).
    Every column here is either aggregated or functionally dependent on
    product_id, so including them in GROUP BY is safe."""
    cutoff = utcnow() - timedelta(hours=PRICE_EVIDENCE_STALE_HOURS)
    fresh_price = case((CompetitorPrice.scraped_at >= cutoff, CompetitorPrice.price))
    stmt = (
        select(
            Product.id,
            Product.product_name,
            Product.brand,
            Product.category,
            Product.retail_price_cad,
            ProductInternalPricing.ocs_unit_price,
            func.min(fresh_price).label("fresh_low"),
            func.count(fresh_price).label("fresh_count"),
            func.count(CompetitorPrice.price).label("total_count"),
            func.max(CompetitorPrice.scraped_at).label("latest_scrape"),
        )
        .select_from(CompetitorPrice)
        .join(Product, Product.id == CompetitorPrice.product_id)
        .join(ProductInternalPricing, ProductInternalPricing.product_id == Product.id)
        .where(CompetitorPrice.product_id.isnot(None), Product.is_delisted == False, Product.retail_price_cad.isnot(None))
        .group_by(Product.id, Product.product_name, Product.brand, Product.category, Product.retail_price_cad, ProductInternalPricing.ocs_unit_price)
    )
    if q:
        like = f"%{escape_like(q)}%"
        stmt = stmt.where(or_(Product.product_name.ilike(like, escape="\\"), Product.brand.ilike(like, escape="\\")))
    return db.execute(stmt).all()


def _classify_row(row):
    """Returns (status, recommended_price) for one _pricing_evidence row.
    status is one of: stale (no fresh evidence at all), hold (recommended
    price equals current - no action needed), suggest (a safe decrease to
    match/beat the competitor is available), blocked (the floor caps the
    recommendation - either the competitor is priced below what margin
    allows, or the current price is *already* below the floor regardless
    of any competitor; either way the floor, not the competitor, is
    driving the number)."""
    if row.fresh_count == 0:
        return "stale", None

    current = row.retail_price_cad
    floor = _price_floor(row.ocs_unit_price) if row.ocs_unit_price and row.ocs_unit_price > 0 else None
    target = min(current, row.fresh_low)
    floor_capped = floor is not None and target < floor
    recommended = floor if floor_capped else target

    if recommended == current:
        return "hold", current
    return ("blocked" if floor_capped else "suggest"), recommended


@router.get("/pricing-queue")
def pricing_queue(
    q: str | None = None,
    status: str = Query("all", pattern="^(all|suggest|blocked|hold|stale)$"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["market"])),
):
    evidence = _pricing_evidence(db, q)

    # Stale rows stay in `classified` (filterable via status=stale, e.g. an
    # "excluded from recommendations" tab) rather than being dropped - the
    # spec's own "Stale excluded" count implies staff can see *which* SKUs
    # that is, not just how many.
    classified = []
    eligible = 0
    price_wins = 0
    at_floor = 0
    stale_excluded = 0
    for row in evidence:
        row_status, recommended = _classify_row(row)
        if row_status == "stale":
            stale_excluded += 1
        else:
            eligible += 1
            if row.retail_price_cad <= row.fresh_low:
                price_wins += 1
            if row_status == "blocked":
                at_floor += 1
        classified.append((row, row_status, recommended))

    if status != "all":
        classified = [c for c in classified if c[1] == status]
    total = len(classified)
    page = classified[offset : offset + limit]

    # Most recent real price change per product on this page only - cheap
    # because the page is at most `limit` (<=100) ids, unlike the
    # evidence-wide aggregate above.
    page_ids = [row.id for row, _status, _rec in page]
    last_change_by_product: dict[int, ProductPriceChange] = {}
    if page_ids:
        for change in db.scalars(
            select(ProductPriceChange).where(ProductPriceChange.product_id.in_(page_ids)).order_by(ProductPriceChange.created_at.desc())
        ):
            last_change_by_product.setdefault(change.product_id, change)

    def _row_out(row, row_status, recommended):
        cost = row.ocs_unit_price
        margin_pct = float((row.retail_price_cad - cost) / row.retail_price_cad) if cost and row.retail_price_cad else None
        change = last_change_by_product.get(row.id)
        return {
            "product_id": row.id,
            "product_name": row.product_name,
            "brand": row.brand,
            "category": row.category,
            "our_price": row.retail_price_cad,
            "cost": cost,
            "margin_pct": margin_pct,
            "competitor_low": row.fresh_low,
            "competitor_offer_count": row.fresh_count,
            "competitor_excluded_count": row.total_count - row.fresh_count,
            "latest_scrape": row.latest_scrape,
            "recommended_price": recommended,
            "status": row_status,
            "last_change": {"old_price": change.old_price, "new_price": change.new_price, "created_at": change.created_at} if change else None,
        }

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "summary": {
            "eligible_skus": eligible,
            "price_wins_pct": round(price_wins / eligible * 100, 1) if eligible else None,
            "at_floor_count": at_floor,
            "stale_excluded_count": stale_excluded,
            "stale_threshold_hours": PRICE_EVIDENCE_STALE_HOURS,
        },
        "rows": [_row_out(row, row_status, recommended) for row, row_status, recommended in page],
    }


@router.post("/pricing-queue/{product_id}/revert")
def revert_last_price_change(
    product_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["market"])),
):
    """Restores retail_price_cad to the value it held before the most
    recent real ProductPriceChange - the honest version of Wireframe 17's
    "rollback", built from actual price history rather than a snapshot/
    versioning system this schema doesn't have."""
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    last_change = db.scalar(
        select(ProductPriceChange).where(ProductPriceChange.product_id == product_id).order_by(ProductPriceChange.created_at.desc())
    )
    if not last_change:
        raise HTTPException(status_code=409, detail="No price change history to revert")
    if product.retail_price_cad != last_change.new_price:
        raise HTTPException(status_code=409, detail="Price has changed again since that record - revert would be ambiguous")

    restored = last_change.old_price
    # Same guard update_product applies to every other retail_price_cad
    # write (see admin_items.py) - a stray negative/zero value from old
    # seed/import data is a real possibility in old_price and must not
    # become live storefront price just because it came from history.
    if restored is None or restored <= 0:
        raise HTTPException(status_code=409, detail="Prior price on record isn't a valid price to revert to")

    db.add(ProductPriceChange(product_id=product.id, old_price=product.retail_price_cad, new_price=restored))
    product.retail_price_cad = restored
    log_audit(db, staff.name, "Reverted price", f"{product.product_name} -> {restored}")
    db.commit()
    db.refresh(product)
    return {"product_id": product.id, "retail_price_cad": product.retail_price_cad}
