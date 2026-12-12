"""
Customer (User) management for staff. Previously there was no admin
visibility into customer accounts at all - /admin/staff (see admin.py)
only ever managed StaffUser rows. Read/search plus a status toggle
(active/disabled) mirroring StaffUser's suspend/reactivate flow, backed by
the users.status column added in app/migrations.py alongside this feature.

A new router file rather than folding into admin.py, which already covers
8 tabs at ~430 lines - kept separate per new admin tab, same reasoning as
admin_scraping.py.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import Order, RewardsAccount, StaffUser, User, WishlistItem
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.schemas import (
    UpdateUserStatusRequest,
    UserAdminDetail,
    UserAdminListResponse,
    UserAdminPublic,
)
from app.search_utils import escape_like

router = APIRouter(prefix="/admin/users", tags=["admin-users"])


def _counts_for_many(db: Session, user_ids: list[int]) -> dict[int, dict]:
    """
    One aggregate query per metric, scoped to the current page's user ids,
    instead of _counts_for's old per-user 3-query loop (~600 queries on a
    200-row page). Missing rows (a user with zero orders, e.g.) just aren't
    keys in the resulting dict, so callers default with .get(id, 0).
    """
    if not user_ids:
        return {}
    order_counts = dict(
        db.execute(select(Order.user_id, func.count()).where(Order.user_id.in_(user_ids)).group_by(Order.user_id)).all()
    )
    points_balances = dict(
        db.execute(select(RewardsAccount.user_id, RewardsAccount.points_balance).where(RewardsAccount.user_id.in_(user_ids))).all()
    )
    wishlist_counts = dict(
        db.execute(
            select(WishlistItem.user_id, func.count()).where(WishlistItem.user_id.in_(user_ids)).group_by(WishlistItem.user_id)
        ).all()
    )
    return {
        uid: {
            "order_count": order_counts.get(uid, 0),
            "points_balance": points_balances.get(uid, 0),
            "wishlist_count": wishlist_counts.get(uid, 0),
        }
        for uid in user_ids
    }


def _to_public(user: User, counts: dict) -> UserAdminPublic:
    return UserAdminPublic(
        id=user.id,
        name=user.name,
        email=user.email,
        status=user.status,
        created_at=user.created_at,
        signed_in_with_google=user.google_sub is not None,
        **counts,
    )


@router.get("", response_model=UserAdminListResponse)
def list_users(
    q: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["users"])),
):
    stmt = select(User)
    if q:
        like = f"%{escape_like(q)}%"
        stmt = stmt.where(or_(User.name.ilike(like, escape="\\"), User.email.ilike(like, escape="\\")))
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    users = db.scalars(stmt.order_by(User.created_at.desc()).limit(limit).offset(offset)).all()
    counts_by_id = _counts_for_many(db, [u.id for u in users])
    return UserAdminListResponse(items=[_to_public(u, counts_by_id[u.id]) for u in users], total=total)


@router.get("/{user_id}", response_model=UserAdminDetail)
def get_user(
    user_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["users"])),
):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Customer not found")

    recent_orders = db.scalars(
        select(Order).where(Order.user_id == user_id).order_by(Order.placed_at.desc()).limit(10)
    ).all()

    return UserAdminDetail(
        **_to_public(user, _counts_for_many(db, [user_id])[user_id]).model_dump(),
        recent_orders=[
            {"id": o.id, "order_number": o.order_number, "status": o.status, "total": o.total, "placed_at": o.placed_at}
            for o in recent_orders
        ],
    )


@router.patch("/{user_id}/status", response_model=UserAdminPublic)
def update_user_status(
    user_id: int,
    body: UpdateUserStatusRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["users"])),
):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Customer not found")

    user.status = body.status
    log_audit(db, staff.name, "Disabled customer account" if body.status == "disabled" else "Reactivated customer account", user.email)
    db.commit()
    db.refresh(user)
    return _to_public(user, _counts_for_many(db, [user_id])[user_id])
