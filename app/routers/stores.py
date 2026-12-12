from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Store
from app.schemas import StoreListResponse, StorePublic

router = APIRouter(prefix="/stores", tags=["stores"])


@router.get("", response_model=StoreListResponse)
def list_stores(db: Session = Depends(get_db)):
    items = db.scalars(select(Store).order_by(Store.name)).all()
    return StoreListResponse(items=items)


@router.get("/{slug}", response_model=StorePublic)
def get_store(slug: str, db: Session = Depends(get_db)):
    store = db.scalar(select(Store).where(Store.slug == slug))
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    return store
