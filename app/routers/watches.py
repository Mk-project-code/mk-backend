from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import PriceWatch, Product, User
from app.routers.auth import require_user
from app.schemas import AddWatchRequest, WatchListResponse

router = APIRouter(prefix="/watches", tags=["watches"])


def _serialize(db: Session, user: User) -> WatchListResponse:
    # selectinload avoids one query per watch for w.product below.
    watches = db.scalars(
        select(PriceWatch)
        .options(selectinload(PriceWatch.product))
        .where(PriceWatch.user_id == user.id)
        .order_by(PriceWatch.created_at.desc())
    ).all()
    return WatchListResponse(
        items=[{"id": w.id, "product": w.product, "threshold": w.threshold, "created_at": w.created_at} for w in watches]
    )


@router.get("", response_model=WatchListResponse)
def list_watches(db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _serialize(db, user)


@router.post("", response_model=WatchListResponse)
def add_watch(body: AddWatchRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    product = db.get(Product, body.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    existing = db.scalar(
        select(PriceWatch).where(PriceWatch.user_id == user.id, PriceWatch.product_id == body.product_id)
    )
    if existing:
        existing.threshold = body.threshold
    else:
        db.add(PriceWatch(user_id=user.id, product_id=body.product_id, threshold=body.threshold))
    db.commit()

    return _serialize(db, user)


@router.delete("/{watch_id}", response_model=WatchListResponse)
def remove_watch(watch_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    watch = db.get(PriceWatch, watch_id)
    if watch and watch.user_id == user.id:
        db.delete(watch)
        db.commit()

    return _serialize(db, user)
