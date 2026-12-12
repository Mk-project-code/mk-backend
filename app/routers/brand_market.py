"""
Brand-facing market insights - real competitor prices (scraped by
scraper-service, linked via CompetitorPrice.product_id) for the brand's own
products, compared to MK's own retail price. Same "no fabricated numbers"
discipline as products.py's public get_product_market and admin_market.py's
market_desk - and same boundary admin_market.py's pricing queue draws
around ProductInternalPricing: wholesale cost/margin is staff-only and
never surfaced here, only price-vs-price.
"""

from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import BrandUser, CompetitorPrice, Product
from app.routers.brand_auth import require_brand
from app.schemas import BrandMarketInsightsResponse, BrandMarketProduct

router = APIRouter(prefix="/brand", tags=["brand"])


def _median(sorted_values: list[Decimal]) -> Decimal:
    """Decimal-only median - avoids the float round-trip statistics.median()
    would otherwise force (e.g. "125.61500000000001" for two exact-cent
    competitor prices averaged)."""
    n = len(sorted_values)
    mid = n // 2
    if n % 2:
        return sorted_values[mid]
    return (sorted_values[mid - 1] + sorted_values[mid]) / 2


@router.get("/market-insights", response_model=BrandMarketInsightsResponse)
def get_brand_market_insights(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    brand: BrandUser = Depends(require_brand),
):
    brand_products = db.scalars(
        select(Product).where(Product.brand == brand.brand_name, Product.is_delisted == False)
    ).all()
    product_ids = [p.id for p in brand_products]

    prices_by_product: dict[int, list[Decimal]] = {}
    if product_ids:
        price_rows = db.execute(
            select(CompetitorPrice.product_id, CompetitorPrice.price).where(CompetitorPrice.product_id.in_(product_ids))
        ).all()
        for r in price_rows:
            prices_by_product.setdefault(r.product_id, []).append(r.price)

    rows: list[BrandMarketProduct] = []
    deltas: list[Decimal] = []
    for p in brand_products:
        prices = prices_by_product.get(p.id)
        if not prices:
            continue
        sorted_prices = sorted(prices)
        median = _median(sorted_prices)
        delta = None
        if p.retail_price_cad and median:
            delta = (p.retail_price_cad - median) / median * 100
            deltas.append(delta)
        rows.append(
            BrandMarketProduct(
                product_id=p.id,
                product_name=p.product_name,
                image_url=p.image_url,
                our_price=p.retail_price_cad,
                competitor_low=sorted_prices[0],
                competitor_median=median,
                competitor_high=sorted_prices[-1],
                offer_count=len(prices),
                price_delta_pct=delta,
            )
        )

    # Biggest price disadvantage (we're priced above the competitor median)
    # first - that's the actionable end of the list, matching admin_market's
    # own "suggest a decrease" framing but read-only here.
    rows.sort(key=lambda r: (r.price_delta_pct is None, -(r.price_delta_pct or Decimal("0"))))

    total = len(rows)
    page = rows[offset : offset + limit]
    matched_products = len(prices_by_product)
    unmatched_products = len(product_ids) - matched_products

    return BrandMarketInsightsResponse(
        total=total,
        limit=limit,
        offset=offset,
        matched_products=matched_products,
        unmatched_products=unmatched_products,
        avg_price_delta_pct=(sum(deltas) / len(deltas)) if deltas else None,
        items=page,
    )
