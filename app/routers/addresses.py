from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.delivery import validate_delivery_radius
from app.models import SavedAddress, User
from app.routers.auth import require_user
from app.schemas import AddAddressRequest, AddressListResponse, UpdateAddressRequest

router = APIRouter(prefix="/addresses", tags=["addresses"])


def _serialize(db: Session, user: User) -> AddressListResponse:
    addresses = db.scalars(
        select(SavedAddress).where(SavedAddress.user_id == user.id).order_by(SavedAddress.created_at.desc())
    ).all()
    return AddressListResponse(
        items=[
            {
                "id": a.id,
                "label": a.label,
                "address": a.address,
                "postal_code": a.postal_code,
                "unit_number": a.unit_number,
                "buzzer_code": a.buzzer_code,
                "is_default": a.is_default,
                "created_at": a.created_at,
            }
            for a in addresses
        ]
    )


def _clear_other_defaults(db: Session, user_id: int, keep_id: int | None) -> None:
    # Only one address can be "default" at a time - clearing every other
    # row's flag in the same transaction as setting the new one keeps that
    # invariant without a DB-level constraint (a partial unique index would
    # work too, but this mirrors PriceWatch/WishlistItem's app-level
    # uniqueness handling elsewhere in this file's sibling routers).
    others = db.scalars(
        select(SavedAddress).where(SavedAddress.user_id == user_id, SavedAddress.id != keep_id, SavedAddress.is_default == True)
    ).all()
    for a in others:
        a.is_default = False


@router.get("", response_model=AddressListResponse)
def list_addresses(db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _serialize(db, user)


@router.post("", response_model=AddressListResponse)
def add_address(body: AddAddressRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    validate_delivery_radius(db, body.postal_code)
    address = SavedAddress(
        user_id=user.id,
        label=body.label,
        address=body.address,
        postal_code=body.postal_code,
        unit_number=body.unit_number,
        buzzer_code=body.buzzer_code,
        is_default=body.is_default,
    )
    db.add(address)
    db.flush()  # assigns address.id so _clear_other_defaults can exclude it
    if body.is_default:
        _clear_other_defaults(db, user.id, address.id)
    db.commit()
    return _serialize(db, user)


@router.patch("/{address_id}", response_model=AddressListResponse)
def update_address(address_id: int, body: UpdateAddressRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    address = db.get(SavedAddress, address_id)
    if not address or address.user_id != user.id:
        raise HTTPException(status_code=404, detail="Address not found")

    updates = body.model_dump(exclude_unset=True)
    if updates.get("postal_code"):
        validate_delivery_radius(db, updates["postal_code"])
    for field, value in updates.items():
        setattr(address, field, value)
    if updates.get("is_default"):
        _clear_other_defaults(db, user.id, address.id)
    db.commit()
    return _serialize(db, user)


@router.delete("/{address_id}", response_model=AddressListResponse)
def remove_address(address_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    address = db.get(SavedAddress, address_id)
    if address and address.user_id == user.id:
        db.delete(address)
        db.commit()
    return _serialize(db, user)
