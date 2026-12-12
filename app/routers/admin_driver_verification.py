"""
Staff-side review of driver registrations (app/routers/driver_documents.py) -
Driver App Stage 2. Mirrors admin_brand.py's approve/reject queue shape
(_get_pending_edit's 404/409 guard, log_audit) rather than inventing a
new convention.

No notify()/push to the driver here - that channel doesn't exist yet (see
the Stage 2 plan: notify() is hard-typed to customer user_id, and a real
driver notification channel is explicitly Stage 4 work). A driver just
sees their updated verification_status next time they open the app.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.audit import log_audit
from app.database import get_db
from app.models import Driver, DriverPayoutRate, StaffUser
from app.routers.driver_assignments import _get_or_create_payout_rate
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import (
    ApproveRejectDriverRequest,
    DriverPayoutRatePublic,
    DriverVerificationQueueRow,
    UpdateDriverPayoutRateRequest,
)
from app.security import utcnow

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/driver-verification", response_model=list[DriverVerificationQueueRow])
def list_driver_verifications(
    status: str = Query("pending", pattern="^(pending|approved|rejected)$"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["driververification"])),
):
    drivers = db.scalars(
        select(Driver)
        .options(selectinload(Driver.documents))
        .where(Driver.verification_status == status)
        .order_by(Driver.created_at)
    ).all()
    return drivers


def _get_pending_driver(db: Session, driver_id: int) -> Driver:
    driver = db.get(Driver, driver_id)
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")
    if driver.verification_status != "pending":
        raise HTTPException(status_code=409, detail=f"Driver is already {driver.verification_status}")
    return driver


@router.post("/driver-verification/{driver_id}/approve", response_model=DriverVerificationQueueRow)
def approve_driver(
    driver_id: int,
    body: ApproveRejectDriverRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["driververification"])),
):
    driver = _get_pending_driver(db, driver_id)
    driver.verification_status = "approved"
    driver.verified_by = staff.id
    driver.verified_at = utcnow()
    driver.verification_notes = body.notes
    log_audit(db, staff.name, "Approved driver", driver.name)
    db.commit()
    db.refresh(driver)
    return driver


@router.post("/driver-verification/{driver_id}/reject", response_model=DriverVerificationQueueRow)
def reject_driver(
    driver_id: int,
    body: ApproveRejectDriverRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["driververification"])),
):
    driver = _get_pending_driver(db, driver_id)
    driver.verification_status = "rejected"
    driver.verified_by = staff.id
    driver.verified_at = utcnow()
    driver.verification_notes = body.notes
    log_audit(db, staff.name, "Rejected driver", driver.name)
    db.commit()
    db.refresh(driver)
    return driver


@router.get("/driver-payout-rate", response_model=DriverPayoutRatePublic)
def get_driver_payout_rate(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["driververification"])),
):
    """
    The one admin-editable setting in this codebase - see
    app/models.py's DriverPayoutRate docstring. Reuses
    _get_or_create_payout_rate so the first-ever read (no row yet) and a
    normal read return the exact same row, not a separately-computed
    default that could drift from what actually gets persisted.
    """
    _get_or_create_payout_rate(db)
    db.commit()
    rate = db.scalar(select(DriverPayoutRate).order_by(DriverPayoutRate.id))
    return rate


@router.patch("/driver-payout-rate", response_model=DriverPayoutRatePublic)
def update_driver_payout_rate(
    body: UpdateDriverPayoutRateRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["driververification"])),
):
    _get_or_create_payout_rate(db)
    rate = db.scalar(select(DriverPayoutRate).order_by(DriverPayoutRate.id))
    rate.rate_per_km = body.rate_per_km
    rate.updated_by = staff.id
    log_audit(db, staff.name, "Updated driver payout rate", f"${body.rate_per_km}/km")
    db.commit()
    db.refresh(rate)
    return rate
