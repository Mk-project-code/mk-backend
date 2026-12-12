"""
Brand-facing product browsing + edit submission - what a signed-in
BrandUser can actually do (see routers/brand_auth.py for sign-in). Scoped
tightly to `Product.brand == brand.brand_name` on every query here, so a
brand account can never see or touch another brand's products.

Edits never touch the Product row directly - see BrandProductEditRequest's
model docstring. That's routers/admin_brand.py's job, after a manager/
analyst staff member approves.
"""

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.blob_storage import upload_brand_image
from app.database import get_db
from app.models import BrandProductEditRequest, BrandUser, Product
from app.routers.brand_auth import require_brand
from app.schemas import (
    BRAND_EDITABLE_FIELDS,
    BrandProductEditPublic,
    BrandProductListResponse,
    BrandProductPublic,
    SubmitBrandEditRequest,
    UploadBrandImageResponse,
)

router = APIRouter(prefix="/brand", tags=["brand"])


@router.get("/products", response_model=BrandProductListResponse)
def list_brand_products(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    brand: BrandUser = Depends(require_brand),
):
    stmt = select(Product).where(Product.brand == brand.brand_name, Product.is_delisted == False)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    products = db.scalars(stmt.order_by(Product.product_name).offset(offset).limit(limit)).all()

    pending_ids: set[int] = set()
    if products:
        rows = db.execute(
            select(BrandProductEditRequest.product_id)
            .where(
                BrandProductEditRequest.product_id.in_([p.id for p in products]),
                BrandProductEditRequest.status == "pending",
            )
            .distinct()
        ).all()
        pending_ids = {r[0] for r in rows}

    return BrandProductListResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[
            BrandProductPublic(**BrandProductPublic.model_validate(p).model_dump(exclude={"has_pending_edit"}), has_pending_edit=p.id in pending_ids)
            for p in products
        ],
    )


def _get_own_product(db: Session, brand: BrandUser, product_id: int) -> Product:
    product = db.get(Product, product_id)
    if not product or product.brand != brand.brand_name:
        # 404, not 403 - doesn't reveal whether a product id belongs to
        # another brand at all.
        raise HTTPException(status_code=404, detail="Product not found")
    return product


@router.get("/products/{product_id}", response_model=BrandProductPublic)
def get_brand_product(product_id: int, db: Session = Depends(get_db), brand: BrandUser = Depends(require_brand)):
    product = _get_own_product(db, brand, product_id)
    has_pending = db.scalar(
        select(func.count())
        .select_from(BrandProductEditRequest)
        .where(BrandProductEditRequest.product_id == product.id, BrandProductEditRequest.status == "pending")
    )
    return BrandProductPublic(**BrandProductPublic.model_validate(product).model_dump(exclude={"has_pending_edit"}), has_pending_edit=bool(has_pending))


@router.get("/products/{product_id}/edits", response_model=list[BrandProductEditPublic])
def list_product_edits(product_id: int, db: Session = Depends(get_db), brand: BrandUser = Depends(require_brand)):
    _get_own_product(db, brand, product_id)
    return db.scalars(
        select(BrandProductEditRequest)
        .where(BrandProductEditRequest.product_id == product_id, BrandProductEditRequest.brand_user_id == brand.id)
        .order_by(BrandProductEditRequest.created_at.desc())
    ).all()


@router.post("/products/{product_id}/edits", response_model=list[BrandProductEditPublic])
def submit_product_edits(
    product_id: int,
    body: SubmitBrandEditRequest,
    db: Session = Depends(get_db),
    brand: BrandUser = Depends(require_brand),
):
    product = _get_own_product(db, brand, product_id)

    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided")

    # Per-field range (0-100) is enforced by SubmitBrandEditRequest's own
    # validators - this catches the other half: min > max, which a single
    # field's range check can't see. A submission may only touch one half
    # of a pair (e.g. just thc_min), so the *other* half falls back to the
    # product's current stored value for the comparison.
    for min_field, max_field in (("thc_min", "thc_max"), ("cbd_min", "cbd_max")):
        effective_min = updates.get(min_field, getattr(product, min_field))
        effective_max = updates.get(max_field, getattr(product, max_field))
        if effective_min is not None and effective_max is not None and effective_min > effective_max:
            raise HTTPException(status_code=400, detail=f"{min_field} can't be greater than {max_field}")

    created: list[BrandProductEditRequest] = []
    for field, new_value in updates.items():
        if field not in BRAND_EDITABLE_FIELDS:
            continue
        old_value = getattr(product, field)
        edit = BrandProductEditRequest(
            product_id=product.id,
            brand_user_id=brand.id,
            field=field,
            old_value=str(old_value) if old_value is not None else None,
            new_value=str(new_value) if new_value is not None else None,
            status="pending",
        )
        db.add(edit)
        created.append(edit)

    if not created:
        raise HTTPException(status_code=400, detail="No editable fields provided")

    db.commit()
    for edit in created:
        db.refresh(edit)
    return created


@router.post("/products/{product_id}/upload-image", response_model=UploadBrandImageResponse)
async def upload_product_image(
    product_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    brand: BrandUser = Depends(require_brand),
):
    """
    Uploads a photo to Azure Blob Storage (app/blob_storage.py) and hands
    back its URL - doesn't create a BrandProductEditRequest itself. The
    brand's own UI takes the returned url and submits it through
    submit_product_edits above like any other image_url value, so upload
    vs. pasting a link both end up going through the exact same
    pending-approval path.

    Ownership checked the same way as every other endpoint here (404, not
    403, on a product that isn't this brand's) even though the upload
    itself isn't yet attached to the product - no reason to let a brand
    account probe product ids it doesn't own via this endpoint either.
    """
    _get_own_product(db, brand, product_id)

    file_bytes = await file.read()
    url = upload_brand_image(file_bytes=file_bytes, content_type=file.content_type or "")
    return UploadBrandImageResponse(url=url)
