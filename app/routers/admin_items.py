"""
Catalog ("Items") management for staff - a searchable, sitewide product
browser with real edit/delist controls. Previously the only catalog view
in the admin dashboard was /admin/inventory (store-scoped stock levels)
and /admin/product360/{id} (single-SKU deep dive, read-only) - neither is a
general "browse and manage every product" surface, and there was no
mutation endpoint anywhere for retail_price_cad/description/category/
delist despite the frontend seeming to imply one (see seed_defaults.py's
"Set price" comment).

A new router file rather than folding into admin.py, same reasoning as
admin_users.py/admin_scraping.py.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import PriceWatch, Product, ProductBadge, ProductBadgeAssignment, ProductPriceChange, StaffUser
from app.routers.notifications import notify
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import ItemAdminListResponse, ItemAdminPublic, ProductPublic, UpdateProductRequest
from app.search_utils import escape_like

router = APIRouter(prefix="/admin", tags=["admin-items"])


@router.get("/items", response_model=ItemAdminListResponse)
def list_items(
    q: str | None = None,
    category: str | None = None,
    missing_price: bool = False,
    include_delisted: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["items"])),
):
    stmt = select(Product)
    if not include_delisted:
        stmt = stmt.where(Product.is_delisted == False)
    if q:
        like = f"%{escape_like(q)}%"
        stmt = stmt.where(or_(Product.product_name.ilike(like, escape="\\"), Product.brand.ilike(like, escape="\\")))
    if category:
        stmt = stmt.where(Product.category == category)
    if missing_price:
        stmt = stmt.where(Product.retail_price_cad.is_(None))

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    products = db.scalars(stmt.order_by(Product.product_name).offset(offset).limit(limit)).all()

    # One batched query for the whole page's badges - same "never N+1"
    # discipline as products.py's _attach_badges, which this mirrors (that
    # one can't be reused directly since it sets a transient attribute on
    # ORM Product instances, but ItemAdminPublic is built by hand here).
    badges_by_product: dict[int, list[ProductBadge]] = {}
    if products:
        rows = db.execute(
            select(ProductBadgeAssignment.product_id, ProductBadge)
            .join(ProductBadge, ProductBadgeAssignment.badge_id == ProductBadge.id)
            .where(ProductBadgeAssignment.product_id.in_([p.id for p in products]))
            .order_by(ProductBadge.sort_order)
        ).all()
        for product_id, badge in rows:
            badges_by_product.setdefault(product_id, []).append(badge)

    return ItemAdminListResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[
            ItemAdminPublic(
                id=p.id,
                product_name=p.product_name,
                brand=p.brand,
                category=p.category,
                sub_category=p.sub_category,
                retail_price_cad=p.retail_price_cad,
                is_delisted=p.is_delisted,
                has_image=bool(p.image_url),
                badges=badges_by_product.get(p.id, []),
            )
            for p in products
        ],
    )


@router.get("/items/categories")
def list_item_categories(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["items"])),
):
    rows = db.execute(select(Product.category).where(Product.category.isnot(None)).distinct().order_by(Product.category)).all()
    return {"items": [r[0] for r in rows]}


@router.patch("/products/{product_id}", response_model=ProductPublic)
def update_product(
    product_id: int,
    body: UpdateProductRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["items"])),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    updates = body.model_dump(exclude_unset=True)

    if "retail_price_cad" in updates and updates["retail_price_cad"] is not None and updates["retail_price_cad"] < 0:
        raise HTTPException(status_code=400, detail="Price can't be negative")

    # Log a real price-change row whenever retail_price_cad actually moves -
    # this is the only place that column is ever mutated, and it's what
    # makes the "Price Changes" nav item (GET /products?sort=price_drop)
    # honest instead of fabricated. A product's *first* price (old value
    # None) isn't a "drop", so it's still logged for history but never
    # surfaces there (sort=price_drop only counts new_price < old_price).
    if "retail_price_cad" in updates and updates["retail_price_cad"] != product.retail_price_cad:
        old_price = product.retail_price_cad
        new_price = updates["retail_price_cad"]
        db.add(ProductPriceChange(product_id=product.id, old_price=old_price, new_price=new_price))

        # Same choke point as the ProductPriceChange row above - this is the
        # only place retail_price_cad ever moves, so it's the only place a
        # PriceWatch can honestly fire from. Two real conditions: a
        # threshold watch whose target price is now met, or a restock watch
        # (threshold is None) whose product just went from unpriced/unavailable
        # to priced.
        if new_price is not None:
            watches = db.scalars(select(PriceWatch).where(PriceWatch.product_id == product.id)).all()
            for w in watches:
                if w.threshold is not None and new_price <= w.threshold:
                    notify(db, user_id=w.user_id, type="price_alert", title="Price alert", body=f"{product.product_name} is now ${new_price}")
                elif w.threshold is None and old_price is None:
                    notify(db, user_id=w.user_id, type="restock", title="Back in stock", body=f"{product.product_name} is now available — ${new_price}")

    for field, value in updates.items():
        setattr(product, field, value)

    if updates:
        log_audit(db, staff.name, "Updated product", product.product_name)
        db.commit()
        db.refresh(product)
    return product


@router.post("/products/{product_id}/delist", response_model=ProductPublic)
def delist_product(
    product_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["items"])),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    product.is_delisted = True
    log_audit(db, staff.name, "Delisted product", product.product_name)
    db.commit()
    db.refresh(product)
    return product


@router.post("/products/{product_id}/relist", response_model=ProductPublic)
def relist_product(
    product_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["items"])),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    product.is_delisted = False
    log_audit(db, staff.name, "Relisted product", product.product_name)
    db.commit()
    db.refresh(product)
    return product
