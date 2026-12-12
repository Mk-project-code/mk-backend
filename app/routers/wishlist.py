from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import Product, User, WishlistItem
from app.routers.auth import require_user
from app.schemas import AddWishlistItemRequest, WishlistResponse

router = APIRouter(prefix="/wishlist", tags=["wishlist"])


@router.get("", response_model=WishlistResponse)
def list_wishlist(db: Session = Depends(get_db), user: User = Depends(require_user)):
    # selectinload avoids one query per item for i.product below.
    items = db.scalars(
        select(WishlistItem)
        .options(selectinload(WishlistItem.product))
        .where(WishlistItem.user_id == user.id)
        .order_by(WishlistItem.created_at.desc())
    ).all()
    return WishlistResponse(items=[{"product": i.product, "created_at": i.created_at} for i in items])


@router.post("", response_model=WishlistResponse)
def add_to_wishlist(body: AddWishlistItemRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    product = db.get(Product, body.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    existing = db.scalar(
        select(WishlistItem).where(WishlistItem.user_id == user.id, WishlistItem.product_id == body.product_id)
    )
    if not existing:
        db.add(WishlistItem(user_id=user.id, product_id=body.product_id))
        db.commit()

    return list_wishlist(db, user)


@router.delete("/{product_id}", response_model=WishlistResponse)
def remove_from_wishlist(product_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    existing = db.scalar(
        select(WishlistItem).where(WishlistItem.user_id == user.id, WishlistItem.product_id == product_id)
    )
    if existing:
        db.delete(existing)
        db.commit()

    return list_wishlist(db, user)
