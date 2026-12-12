from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import JournalEntry, Product, User
from app.routers.auth import require_user
from app.schemas import AddJournalEntryRequest, JournalListResponse

router = APIRouter(prefix="/journal", tags=["journal"])


def _serialize(db: Session, user: User) -> JournalListResponse:
    # selectinload avoids one query per entry for e.product below - same
    # pattern as routers/watches.py.
    entries = db.scalars(
        select(JournalEntry)
        .options(selectinload(JournalEntry.product))
        .where(JournalEntry.user_id == user.id)
        .order_by(JournalEntry.created_at.desc())
    ).all()
    return JournalListResponse(
        items=[
            {
                "id": e.id,
                "product": e.product,
                "strain_name": e.strain_name,
                "effects": e.effects,
                "rating": e.rating,
                "notes": e.notes,
                "created_at": e.created_at,
            }
            for e in entries
        ]
    )


@router.get("", response_model=JournalListResponse)
def list_journal(db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _serialize(db, user)


@router.post("", response_model=JournalListResponse)
def add_journal_entry(body: AddJournalEntryRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not body.product_id and not (body.strain_name and body.strain_name.strip()):
        raise HTTPException(status_code=400, detail="Pick a product or enter a strain name")

    if body.product_id and not db.get(Product, body.product_id):
        raise HTTPException(status_code=404, detail="Product not found")

    db.add(
        JournalEntry(
            user_id=user.id,
            product_id=body.product_id,
            strain_name=body.strain_name,
            effects=body.effects,
            rating=body.rating,
            notes=body.notes,
        )
    )
    db.commit()
    return _serialize(db, user)


@router.delete("/{entry_id}", response_model=JournalListResponse)
def remove_journal_entry(entry_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    entry = db.get(JournalEntry, entry_id)
    if entry and entry.user_id == user.id:
        db.delete(entry)
        db.commit()
    return _serialize(db, user)
