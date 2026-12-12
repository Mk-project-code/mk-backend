"""
Brand-portal notification bell - mirrors routers/notifications.py's
customer-facing version exactly, scoped to BrandUser instead of User. See
BrandNotification's model docstring for the "real events only" rule and
the exact four call sites this is written from (all in
routers/admin_brand.py).
"""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import BrandNotification, BrandUser
from app.routers.brand_auth import require_brand
from app.schemas import BrandNotificationListResponse

router = APIRouter(prefix="/brand", tags=["brand"])

LIST_LIMIT = 30

# Auto-cleanup backstop, not a strict retention policy - a brand can always
# delete a notification themselves before this (see delete_brand_notification
# below); this just keeps the list from growing forever for anyone who
# never manually clears anything. Only ever touches already-*read*
# notifications - an unread one staying around indefinitely is the actual
# point of a notification, not a bug to clean up.
AUTO_DELETE_READ_AFTER_DAYS = 30


def _cleanup_old_read(db: Session, brand_user_id: int) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=AUTO_DELETE_READ_AFTER_DAYS)
    db.execute(
        delete(BrandNotification).where(
            BrandNotification.brand_user_id == brand_user_id,
            BrandNotification.read_at.isnot(None),
            BrandNotification.read_at < cutoff,
        )
    )
    db.commit()


def notify_brand(db: Session, *, brand_user_id: int, type: str, title: str, body: str) -> None:
    """Records one real notification. Does not commit - same convention as
    routers/notifications.py's notify: caller commits as part of its own
    transaction, so a notification never gets written for a mutation that
    itself rolls back."""
    db.add(BrandNotification(brand_user_id=brand_user_id, type=type, title=title, body=body))


def _serialize(db: Session, brand: BrandUser) -> BrandNotificationListResponse:
    items = db.scalars(
        select(BrandNotification)
        .where(BrandNotification.brand_user_id == brand.id)
        .order_by(BrandNotification.created_at.desc())
        .limit(LIST_LIMIT)
    ).all()
    unread_count = sum(1 for n in items if n.read_at is None)
    return BrandNotificationListResponse(
        items=[
            {"id": n.id, "type": n.type, "title": n.title, "body": n.body, "created_at": n.created_at, "read_at": n.read_at}
            for n in items
        ],
        unread_count=unread_count,
    )


@router.get("/notifications", response_model=BrandNotificationListResponse)
def list_brand_notifications(db: Session = Depends(get_db), brand: BrandUser = Depends(require_brand)):
    _cleanup_old_read(db, brand.id)
    return _serialize(db, brand)


@router.post("/notifications/{notification_id}/read", response_model=BrandNotificationListResponse)
def mark_brand_notification_read(notification_id: int, db: Session = Depends(get_db), brand: BrandUser = Depends(require_brand)):
    notification = db.get(BrandNotification, notification_id)
    if not notification or notification.brand_user_id != brand.id:
        raise HTTPException(status_code=404, detail="Notification not found")
    if notification.read_at is None:
        notification.read_at = datetime.now(timezone.utc)
        db.commit()
    return _serialize(db, brand)


@router.post("/notifications/read-all", response_model=BrandNotificationListResponse)
def mark_all_brand_notifications_read(db: Session = Depends(get_db), brand: BrandUser = Depends(require_brand)):
    now = datetime.now(timezone.utc)
    unread = db.scalars(
        select(BrandNotification).where(BrandNotification.brand_user_id == brand.id, BrandNotification.read_at.is_(None))
    ).all()
    for n in unread:
        n.read_at = now
    if unread:
        db.commit()
    return _serialize(db, brand)


@router.delete("/notifications/{notification_id}", response_model=BrandNotificationListResponse)
def delete_brand_notification(notification_id: int, db: Session = Depends(get_db), brand: BrandUser = Depends(require_brand)):
    notification = db.get(BrandNotification, notification_id)
    if not notification or notification.brand_user_id != brand.id:
        raise HTTPException(status_code=404, detail="Notification not found")
    db.delete(notification)
    db.commit()
    return _serialize(db, brand)
