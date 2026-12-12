"""
Product badges ("batches") management for staff - lets managers define a
small, reusable set of merchandising badges (e.g. "New", "Featured", "Staff
Pick", "Clearance") and assign/unassign them per product. Backed by
ProductBadge (the badge *types*) and ProductBadgeAssignment (the
product<->badge join) - see models.py's docstrings for why this is its own
pair of tables rather than Product.attributes (JSONB), which the scraper
fully rebuilds on every OCS catalogue import and would silently wipe any
merchandising tag stored there.

Role-gated the same as admin_items.py's catalog endpoints
(ADMIN_TAB_ROLES["items"], currently manager-only) - this is the same trust
level as editing price/description/category.

A new router file rather than folding into admin_items.py, same reasoning
admin_items.py itself gives for being separate from admin.py.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import Product, ProductBadge, ProductBadgeAssignment, StaffUser
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import (
    AssignBadgeRequest,
    BadgeListResponse,
    BadgePublic,
    CreateBadgeRequest,
    UpdateBadgeRequest,
)

router = APIRouter(prefix="/admin", tags=["admin-badges"])

_require_items_role = require_staff_role(*ADMIN_TAB_ROLES["items"])


@router.get("/badges", response_model=BadgeListResponse)
def list_badges(
    include_inactive: bool = False,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(_require_items_role),
):
    stmt = select(ProductBadge).order_by(ProductBadge.sort_order, ProductBadge.label)
    if not include_inactive:
        stmt = stmt.where(ProductBadge.is_active == True)
    badges = db.scalars(stmt).all()
    return BadgeListResponse(items=badges)


@router.post("/badges", response_model=BadgePublic)
def create_badge(
    body: CreateBadgeRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(_require_items_role),
):
    if db.scalar(select(ProductBadge).where(ProductBadge.key == body.key)):
        raise HTTPException(status_code=400, detail="A badge with that key already exists")

    badge = ProductBadge(
        key=body.key,
        label=body.label,
        bg_color=body.bg_color or "#E3F6F4",
        text_color=body.text_color or "#0F9B8E",
        sort_order=body.sort_order or 0,
    )
    db.add(badge)
    log_audit(db, staff.name, "Created product badge", badge.label)
    db.commit()
    db.refresh(badge)
    return badge


@router.patch("/badges/{badge_id}", response_model=BadgePublic)
def update_badge(
    badge_id: int,
    body: UpdateBadgeRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(_require_items_role),
):
    badge = db.get(ProductBadge, badge_id)
    if not badge:
        raise HTTPException(status_code=404, detail="Badge not found")

    updates = body.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(badge, field, value)

    if updates:
        log_audit(db, staff.name, "Updated product badge", badge.label)
        db.commit()
        db.refresh(badge)
    return badge


@router.delete("/badges/{badge_id}")
def delete_badge(
    badge_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(_require_items_role),
):
    """
    A badge type with any live assignment is deactivated (is_active=False)
    rather than deleted - it disappears from storefront rendering
    immediately (products.py's _attach_badges filters is_active=True) while
    keeping assignment/audit history intact. Only a genuinely-unused badge
    (zero ProductBadgeAssignment rows) is actually removed from the table.
    """
    badge = db.get(ProductBadge, badge_id)
    if not badge:
        raise HTTPException(status_code=404, detail="Badge not found")

    has_assignments = db.scalar(
        select(ProductBadgeAssignment.id).where(ProductBadgeAssignment.badge_id == badge_id).limit(1)
    )
    if has_assignments:
        badge.is_active = False
        log_audit(db, staff.name, "Deactivated product badge", badge.label)
    else:
        db.delete(badge)
        log_audit(db, staff.name, "Deleted product badge", badge.label)
    db.commit()
    return {"ok": True}


@router.get("/products/{product_id}/badges", response_model=BadgeListResponse)
def get_product_badges(
    product_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(_require_items_role),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    badges = db.scalars(
        select(ProductBadge)
        .join(ProductBadgeAssignment, ProductBadgeAssignment.badge_id == ProductBadge.id)
        .where(ProductBadgeAssignment.product_id == product_id)
        .order_by(ProductBadge.sort_order)
    ).all()
    return BadgeListResponse(items=badges)


@router.post("/products/{product_id}/badges", response_model=BadgeListResponse)
def assign_product_badge(
    product_id: int,
    body: AssignBadgeRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(_require_items_role),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    badge = db.get(ProductBadge, body.badge_id)
    if not badge:
        raise HTTPException(status_code=404, detail="Badge not found")

    existing = db.scalar(
        select(ProductBadgeAssignment).where(
            ProductBadgeAssignment.product_id == product_id,
            ProductBadgeAssignment.badge_id == body.badge_id,
        )
    )
    if not existing:
        db.add(ProductBadgeAssignment(product_id=product_id, badge_id=body.badge_id, assigned_by=staff.name))
        log_audit(db, staff.name, f"Assigned badge '{badge.label}' to product", product.product_name)
        db.commit()

    return get_product_badges(product_id, db=db, staff=staff)


@router.delete("/products/{product_id}/badges/{badge_id}", response_model=BadgeListResponse)
def unassign_product_badge(
    product_id: int,
    badge_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(_require_items_role),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    assignment = db.scalar(
        select(ProductBadgeAssignment).where(
            ProductBadgeAssignment.product_id == product_id,
            ProductBadgeAssignment.badge_id == badge_id,
        )
    )
    if assignment:
        badge_label = assignment.badge.label
        db.delete(assignment)
        log_audit(db, staff.name, f"Unassigned badge '{badge_label}' from product", product.product_name)
        db.commit()

    return get_product_badges(product_id, db=db, staff=staff)
