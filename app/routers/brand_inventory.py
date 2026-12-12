"""
Brand-facing inventory view - per-store stock STATUS for the brand's own
products (StoreInventory only ever stores a status enum, never a real
on-hand quantity or batch/lot code - see StoreInventory's model docstring
and admin.py's own "no fabricated numbers" comment on the same limit).
Strain/cannabinoid details come straight from the Product catalogue row,
which is real - "batch" in the nav label is aspirational, not backed by a
batch-tracking table this schema doesn't have.
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import BrandUser, Product, Store, StoreInventory
from app.routers.brand_auth import require_brand
from app.schemas import BrandInventoryProduct, BrandInventoryResponse, BrandStoreStock

router = APIRouter(prefix="/brand", tags=["brand"])


@router.get("/inventory", response_model=BrandInventoryResponse)
def get_brand_inventory(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    brand: BrandUser = Depends(require_brand),
):
    stmt = select(Product).where(Product.brand == brand.brand_name, Product.is_delisted == False)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    products = db.scalars(stmt.order_by(Product.product_name).offset(offset).limit(limit)).all()

    stores = db.scalars(select(Store).order_by(Store.name)).all()

    status_by_key: dict[tuple[int, int], str] = {}
    product_ids = [p.id for p in products]
    if product_ids:
        rows = db.execute(
            select(StoreInventory.product_id, StoreInventory.store_id, StoreInventory.stock_status).where(
                StoreInventory.product_id.in_(product_ids)
            )
        ).all()
        status_by_key = {(r.product_id, r.store_id): r.stock_status for r in rows}

    items = [
        BrandInventoryProduct(
            product_id=p.id,
            product_name=p.product_name,
            image_url=p.image_url,
            size=p.size,
            plant_type=p.plant_type,
            thc_min=p.thc_min,
            thc_max=p.thc_max,
            cbd_min=p.cbd_min,
            cbd_max=p.cbd_max,
            stock_by_store=[
                BrandStoreStock(store_name=s.name, stock_status=status_by_key.get((p.id, s.id), "unknown")) for s in stores
            ],
        )
        for p in products
    ]

    return BrandInventoryResponse(total=total, limit=limit, offset=offset, items=items)
