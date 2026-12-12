"""
Staff-side half of the brand portal: inviting brand accounts (no
self-signup - same reasoning as staff invites, see admin.py's invite_staff)
and reviewing the edits they submit (routers/brand_products.py).

A new router file rather than folding into admin.py, same reasoning as
admin_items.py/admin_users.py.
"""

import logging
import secrets

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import BrandProductEditRequest, BrandUser, Product, StaffUser
from app.push import send_brand_push
from app.routers.brand_notifications import notify_brand
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import (
    BrandListResponse,
    BrandProductEditPublic,
    BrandProductEditQueueRow,
    BrandPublic,
    InviteBrandRequest,
)
from app.security import hash_password, utcnow

logger = logging.getLogger(__name__)


def _push_best_effort(db: Session, **kwargs) -> None:
    """A failed push must never surface as a failure of the approve/
    reject/suspend action it rides along with - the DB state (the actual
    approval/rejection/suspension) is already committed by the time this
    runs; this is purely a best-effort side effect on top of it."""
    try:
        send_brand_push(db, **kwargs)
    except Exception:
        logger.exception("send_brand_push failed (non-fatal)")

router = APIRouter(prefix="/admin", tags=["admin-brand"])


@router.get("/brands", response_model=BrandListResponse)
def list_brands(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role("manager")),
):
    total = db.scalar(select(func.count()).select_from(BrandUser)) or 0
    items = db.scalars(select(BrandUser).order_by(BrandUser.brand_name).offset(offset).limit(limit)).all()
    return BrandListResponse(items=items, total=total)


@router.post("/brands")
def invite_brand(
    body: InviteBrandRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role("manager")),
):
    email = body.email.strip().lower()
    if db.scalar(select(BrandUser).where(func.lower(BrandUser.email) == email)):
        raise HTTPException(status_code=400, detail="A brand account with that email already exists")

    # No email provider is wired up (see mk-backend/README.md), so there's
    # no invite email to send - the temp password is returned once here for
    # the manager to share directly, same as invite_staff in admin.py.
    temp_password = secrets.token_urlsafe(9)
    new_brand = BrandUser(
        name=body.name,
        email=email,
        password_hash=hash_password(temp_password),
        brand_name=body.brand_name,
        status="active",
    )
    db.add(new_brand)
    log_audit(db, staff.name, "Invited new brand account", body.brand_name)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="A brand account with that email already exists")
    db.refresh(new_brand)

    return {"brand": BrandPublic.model_validate(new_brand), "temp_password": temp_password}


@router.post("/brands/{brand_id}/toggle-suspend", response_model=BrandPublic)
def toggle_suspend_brand(
    brand_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role("manager")),
):
    """Mirrors admin.py's toggle_suspend for staff - blocks sign-in
    immediately (see brand_auth.py's get_current_brand re-checking status
    on every request) without touching the account's history."""
    target = db.get(BrandUser, brand_id)
    if not target:
        raise HTTPException(status_code=404, detail="Brand account not found")

    target.status = "suspended" if target.status == "active" else "active"
    suspended = target.status == "suspended"
    log_audit(db, staff.name, "Suspended brand account" if suspended else "Reactivated brand account", target.brand_name)
    notify_brand(
        db,
        brand_user_id=target.id,
        type="account_suspended" if suspended else "account_reactivated",
        title="Your account has been suspended" if suspended else "Your account has been reactivated",
        body=(
            "Contact MontKailash staff if you believe this is a mistake."
            if suspended
            else "You can sign back in to the brand portal now."
        ),
    )
    db.commit()
    db.refresh(target)

    _push_best_effort(
        db,
        brand_user_id=target.id,
        type="account_suspended" if suspended else "account_reactivated",
        title="Your account has been suspended" if suspended else "Your account has been reactivated",
        body=(
            "Contact MontKailash staff if you believe this is a mistake."
            if suspended
            else "You can sign back in to the brand portal now."
        ),
    )
    return target


@router.delete("/brands/{brand_id}")
def delete_brand(
    brand_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role("manager")),
):
    target = db.get(BrandUser, brand_id)
    if not target:
        raise HTTPException(status_code=404, detail="Brand account not found")

    # Same reasoning as admin.py's delete_staff - a hard delete would
    # cascade-delete every BrandProductEditRequest this brand ever
    # submitted (brand_user_id is ON DELETE CASCADE, see models.py), wiping
    # out real approved/rejected edit history. Blocked rather than allowed
    # to cascade once there's any history - suspend is the right tool at
    # that point; delete is for a mis-invited account that was never used.
    has_edit_history = db.scalar(
        select(func.count()).select_from(BrandProductEditRequest).where(BrandProductEditRequest.brand_user_id == brand_id)
    )
    if has_edit_history:
        raise HTTPException(
            status_code=409,
            detail="This brand account has submitted edits on file - suspend the account instead of deleting it.",
        )

    log_audit(db, staff.name, "Deleted brand account", target.brand_name)
    db.delete(target)
    db.commit()
    return {"status": "ok"}


@router.get("/brand-edits", response_model=list[BrandProductEditQueueRow])
def list_brand_edits(
    status: str = "pending",
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["brandedits"])),
):
    rows = db.execute(
        select(BrandProductEditRequest, Product.product_name, BrandUser.brand_name)
        .join(Product, BrandProductEditRequest.product_id == Product.id)
        .join(BrandUser, BrandProductEditRequest.brand_user_id == BrandUser.id)
        .where(BrandProductEditRequest.status == status)
        .order_by(BrandProductEditRequest.created_at)
    ).all()
    return [
        BrandProductEditQueueRow(
            **BrandProductEditPublic.model_validate(edit).model_dump(),
            product_name=product_name,
            brand_name=brand_name,
        )
        for edit, product_name, brand_name in rows
    ]


def _get_pending_edit(db: Session, edit_id: int) -> BrandProductEditRequest:
    edit = db.get(BrandProductEditRequest, edit_id)
    if not edit:
        raise HTTPException(status_code=404, detail="Edit request not found")
    if edit.status != "pending":
        raise HTTPException(status_code=409, detail=f"Edit request is already {edit.status}")
    return edit


@router.post("/brand-edits/{edit_id}/approve", response_model=BrandProductEditQueueRow)
def approve_brand_edit(
    edit_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["brandedits"])),
):
    edit = _get_pending_edit(db, edit_id)
    product = db.get(Product, edit.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    # Mirrors admin_items.py's update_product - a direct setattr of the one
    # approved field. Numeric fields (thc_min/max, cbd_min/max) were
    # stringified on submission (see brand_products.py's submit_product_edits)
    # so they're cast back here rather than trusting the column's Python
    # type to coerce a raw string.
    value = edit.new_value
    if edit.field in ("thc_min", "thc_max", "cbd_min", "cbd_max") and value is not None:
        value = float(value)
    setattr(product, edit.field, value)

    edit.status = "approved"
    edit.reviewed_by = staff.id
    edit.reviewed_at = utcnow()
    log_audit(db, staff.name, f"Approved brand edit ({edit.field})", product.product_name)
    field_label = edit.field.replace("_", " ")
    notify_brand(
        db,
        brand_user_id=edit.brand_user_id,
        type="edit_approved",
        title=f"Your {field_label} edit was approved",
        body=f"{product.product_name}: {field_label} is now live.",
    )
    db.commit()
    db.refresh(edit)

    _push_best_effort(
        db,
        brand_user_id=edit.brand_user_id,
        type="edit_approved",
        title=f"Your {field_label} edit was approved",
        body=f"{product.product_name}: {field_label} is now live.",
    )

    return BrandProductEditQueueRow(
        **BrandProductEditPublic.model_validate(edit).model_dump(),
        product_name=product.product_name,
        brand_name=product.brand or "",
    )


@router.post("/brand-edits/{edit_id}/reject", response_model=BrandProductEditQueueRow)
def reject_brand_edit(
    edit_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["brandedits"])),
):
    edit = _get_pending_edit(db, edit_id)
    product = db.get(Product, edit.product_id)

    edit.status = "rejected"
    edit.reviewed_by = staff.id
    edit.reviewed_at = utcnow()
    log_audit(db, staff.name, f"Rejected brand edit ({edit.field})", product.product_name if product else str(edit.product_id))
    field_label = edit.field.replace("_", " ")
    product_name = product.product_name if product else "this product"
    notify_brand(
        db,
        brand_user_id=edit.brand_user_id,
        type="edit_rejected",
        title=f"Your {field_label} edit was rejected",
        body=f"{product_name}: this change wasn't approved. Contact staff for details.",
    )
    db.commit()
    db.refresh(edit)

    _push_best_effort(
        db,
        brand_user_id=edit.brand_user_id,
        type="edit_rejected",
        title=f"Your {field_label} edit was rejected",
        body=f"{product_name}: this change wasn't approved. Contact staff for details.",
    )

    return BrandProductEditQueueRow(
        **BrandProductEditPublic.model_validate(edit).model_dump(),
        product_name=product.product_name if product else "",
        brand_name=product.brand if product else "",
    )
