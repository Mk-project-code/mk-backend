"""
Customer-facing product claims (see models.Claim's own docstring for the
full design rationale). Launch scope, per direct instruction: Vapes only,
within 48 hours of the order's placed_at - enforced here server-side, not
just hidden/disabled in the UI, since a client-side-only rule is trivial
to bypass with a raw request.

CLAIM_REASON_CODES is deliberately a short, plain list for now (just what
was requested at launch) - more will be added as a one-line change here,
no migration, no frontend change (both web and mobile read this list from
GET /claims/reason-codes rather than hardcoding it themselves).
"""

from datetime import timedelta

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.blob_storage import upload_claim_photo
from app.database import get_db
from app.models import Claim, ClaimPhoto, Order, OrderItem, Product, User
from app.routers.auth import require_user
from app.routers.notifications import notify
from app.schemas import (
    ClaimEligibleItemPublic,
    ClaimEligibleItemsResponse,
    ClaimListItemPublic,
    ClaimListResponse,
    ClaimPhotoPublic,
    ClaimPublic,
    CreateClaimRequest,
    UploadClaimPhotoResponse,
)
from app.security import utcnow

router = APIRouter(prefix="/claims", tags=["claims"])

CLAIM_ELIGIBLE_CATEGORY = "Vapes"
CLAIM_WINDOW_HOURS = 48
CLAIM_ACTIVE_STATUSES = ("submitted", "approved")
CLAIM_REASON_CODES = ["Air Flow/No Vapor", "Other"]
REQUIRED_PHOTO_TYPES = {"product", "packaging"}


@router.get("/reason-codes", response_model=list[str])
def list_reason_codes():
    return CLAIM_REASON_CODES


def _to_claim_public(claim: Claim) -> ClaimPublic:
    return ClaimPublic(
        id=claim.id,
        claim_number=claim.claim_number,
        status=claim.status,
        product_name=claim.product_name,
        brand=claim.brand,
        category=claim.category,
        sku=claim.sku,
        gtin=claim.gtin,
        size=claim.size,
        reason_code=claim.reason_code,
        units=claim.units,
        lot_number=claim.lot_number,
        additional_comments=claim.additional_comments,
        order_id=claim.order_id,
        order_number=claim.order.order_number,
        store_name=claim.store.name,
        store_address=claim.store.address,
        resolution_notes=claim.resolution_notes,
        resolved_at=claim.resolved_at,
        created_at=claim.created_at,
        photos=[ClaimPhotoPublic(id=p.id, photo_type=p.photo_type, url=p.url) for p in claim.photos],
    )


@router.get("/eligible-items", response_model=ClaimEligibleItemsResponse)
def eligible_items(db: Session = Depends(get_db), user: User = Depends(require_user)):
    since = utcnow() - timedelta(hours=CLAIM_WINDOW_HOURS)

    active_claim_exists = (
        select(Claim.id)
        .where(Claim.order_item_id == OrderItem.id, Claim.status.in_(CLAIM_ACTIVE_STATUSES))
        .correlate(OrderItem)
        .exists()
    )

    rows = db.execute(
        select(OrderItem, Order, Product)
        .join(Order, OrderItem.order_id == Order.id)
        .join(Product, OrderItem.product_id == Product.id)
        .where(
            Order.user_id == user.id,
            Order.placed_at >= since,
            Product.category == CLAIM_ELIGIBLE_CATEGORY,
            ~active_claim_exists,
        )
        .order_by(Order.placed_at.desc())
    ).all()

    return ClaimEligibleItemsResponse(
        items=[
            ClaimEligibleItemPublic(
                order_item_id=item.id,
                order_id=order.id,
                order_number=order.order_number,
                placed_at=order.placed_at,
                product_id=product.id,
                product_name=product.product_name,
                brand=product.brand,
                image_url=product.image_url,
                sku=product.ocs_item_number,
                gtin=product.gtin,
                size=product.size,
                qty=item.qty,
            )
            for item, order, product in rows
        ]
    )


@router.post("/upload-photo", response_model=UploadClaimPhotoResponse)
async def upload_photo(file: UploadFile = File(...), user: User = Depends(require_user)):
    file_bytes = await file.read()
    url = upload_claim_photo(file_bytes=file_bytes, content_type=file.content_type or "")
    return UploadClaimPhotoResponse(url=url)


@router.post("", response_model=ClaimPublic)
def create_claim(body: CreateClaimRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    item = db.get(OrderItem, body.order_item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Order item not found")
    order = db.get(Order, item.order_id)
    if not order or order.user_id != user.id:
        raise HTTPException(status_code=404, detail="Order item not found")
    product = db.get(Product, item.product_id)

    # Re-validated here, not trusted from the client - see module docstring.
    since = utcnow() - timedelta(hours=CLAIM_WINDOW_HOURS)
    if product.category != CLAIM_ELIGIBLE_CATEGORY:
        raise HTTPException(status_code=422, detail="Claims are only available for Vapes products right now.")
    if order.placed_at < since:
        raise HTTPException(
            status_code=422, detail=f"Claims must be filed within {CLAIM_WINDOW_HOURS} hours of purchase."
        )

    existing = db.scalar(
        select(Claim).where(Claim.order_item_id == item.id, Claim.status.in_(CLAIM_ACTIVE_STATUSES))
    )
    if existing:
        raise HTTPException(status_code=409, detail="A claim is already in progress for this item.")

    photo_types = {p.photo_type for p in body.photos}
    if not REQUIRED_PHOTO_TYPES.issubset(photo_types):
        raise HTTPException(
            status_code=422, detail="A photo of the product and a photo of the packaging (showing the lot code) are both required."
        )

    claim = Claim(
        claim_number="",  # filled in below, once we have an id - same two-step as Order.order_number
        user_id=user.id,
        order_id=order.id,
        order_item_id=item.id,
        store_id=order.store_id,
        product_name=product.product_name,
        brand=product.brand,
        category=product.category,
        sku=product.ocs_item_number,
        gtin=product.gtin,
        size=product.size,
        reason_code=body.reason_code,
        units=body.units,
        lot_number=body.lot_number,
        additional_comments=body.additional_comments,
    )
    db.add(claim)
    db.flush()  # assigns claim.id without committing
    claim.claim_number = f"CLM-{10000 + claim.id}"

    for photo in body.photos:
        db.add(ClaimPhoto(claim_id=claim.id, photo_type=photo.photo_type, url=photo.url))

    notify(
        db,
        user_id=user.id,
        type="claim_submitted",
        title="Claim submitted",
        body=f"{claim.claim_number}: {product.product_name}",
    )
    db.commit()
    db.refresh(claim)
    return _to_claim_public(claim)


@router.get("", response_model=ClaimListResponse)
def list_claims(db: Session = Depends(get_db), user: User = Depends(require_user)):
    claims = db.scalars(select(Claim).where(Claim.user_id == user.id).order_by(Claim.created_at.desc())).all()
    return ClaimListResponse(
        items=[
            ClaimListItemPublic(
                id=c.id,
                claim_number=c.claim_number,
                status=c.status,
                product_name=c.product_name,
                reason_code=c.reason_code,
                created_at=c.created_at,
            )
            for c in claims
        ]
    )


@router.get("/{claim_id}", response_model=ClaimPublic)
def get_claim(claim_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    claim = db.get(Claim, claim_id)
    if not claim or claim.user_id != user.id:
        raise HTTPException(status_code=404, detail="Claim not found")
    return _to_claim_public(claim)
