"""
Staff-side review queue for customer product claims (see app/models.py's
Claim docstring, app/routers/claims.py for the customer-facing half). A
new router file rather than folding into admin.py, same reasoning as
admin_brand.py/admin_items.py.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import Claim, StaffUser, User
from app.routers.claims import _to_claim_public
from app.routers.notifications import notify
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import AdminClaimListResponse, AdminClaimPublic, ResolveClaimRequest
from app.security import utcnow

router = APIRouter(prefix="/admin", tags=["admin-claims"])


def _claim_store_scope(stmt, staff: StaffUser):
    """Same reasoning as admin.py's _delivery_store_scope - staff tied to
    one store only see that store's claims; a platform admin (store_id is
    null) sees every store."""
    if staff.store_id is not None:
        stmt = stmt.where(Claim.store_id == staff.store_id)
    return stmt


def _to_admin_claim_public(claim: Claim, customer: User) -> AdminClaimPublic:
    base = _to_claim_public(claim)
    return AdminClaimPublic(**base.model_dump(), customer_name=customer.name, customer_email=customer.email)


@router.get("/claims", response_model=AdminClaimListResponse)
def list_claims(
    status: str = "submitted",
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["claims"])),
):
    rows = db.execute(
        _claim_store_scope(
            select(Claim, User).join(User, Claim.user_id == User.id).where(Claim.status == status), staff
        ).order_by(Claim.created_at.desc())
    ).all()
    return AdminClaimListResponse(items=[_to_admin_claim_public(claim, customer) for claim, customer in rows])


def _get_claim_for_staff(db: Session, claim_id: int, staff: StaffUser) -> Claim:
    claim = db.get(Claim, claim_id)
    if not claim or (staff.store_id is not None and claim.store_id != staff.store_id):
        raise HTTPException(status_code=404, detail="Claim not found")
    return claim


@router.get("/claims/{claim_id}", response_model=AdminClaimPublic)
def get_claim(
    claim_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["claims"])),
):
    claim = _get_claim_for_staff(db, claim_id, staff)
    customer = db.get(User, claim.user_id)
    return _to_admin_claim_public(claim, customer)


def _get_submitted_claim(db: Session, claim_id: int, staff: StaffUser) -> Claim:
    claim = _get_claim_for_staff(db, claim_id, staff)
    if claim.status != "submitted":
        raise HTTPException(status_code=409, detail=f"Claim is already {claim.status}")
    return claim


@router.post("/claims/{claim_id}/approve", response_model=AdminClaimPublic)
def approve_claim(
    claim_id: int,
    body: ResolveClaimRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["claims"])),
):
    claim = _get_submitted_claim(db, claim_id, staff)
    claim.status = "approved"
    claim.resolution_notes = body.resolution_notes
    claim.resolved_by = staff.id
    claim.resolved_at = utcnow()
    log_audit(db, staff.name, "Approved claim", claim.claim_number)
    notify(
        db,
        user_id=claim.user_id,
        type="claim_update",
        title="Your claim was approved",
        body=f"{claim.claim_number}: {claim.product_name}",
    )
    db.commit()
    db.refresh(claim)
    customer = db.get(User, claim.user_id)
    return _to_admin_claim_public(claim, customer)


@router.post("/claims/{claim_id}/deny", response_model=AdminClaimPublic)
def deny_claim(
    claim_id: int,
    body: ResolveClaimRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["claims"])),
):
    claim = _get_submitted_claim(db, claim_id, staff)
    claim.status = "denied"
    claim.resolution_notes = body.resolution_notes
    claim.resolved_by = staff.id
    claim.resolved_at = utcnow()
    log_audit(db, staff.name, "Denied claim", claim.claim_number)
    notify(
        db,
        user_id=claim.user_id,
        type="claim_update",
        title="Your claim was denied",
        body=f"{claim.claim_number}: {claim.product_name}" + (f" - {body.resolution_notes}" if body.resolution_notes else ""),
    )
    db.commit()
    db.refresh(claim)
    customer = db.get(User, claim.user_id)
    return _to_admin_claim_public(claim, customer)
