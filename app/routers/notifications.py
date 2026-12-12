from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Notification, User
from app.routers.auth import require_user
from app.schemas import NotificationListResponse

router = APIRouter(prefix="/notifications", tags=["notifications"])

# How many rows the bell/list page shows - a customer's own history, not an
# unbounded feed. Matches RewardsAccount's ledger `.limit(20)` convention in
# routers/rewards.py.
LIST_LIMIT = 30


def notify(db: Session, *, user_id: int, type: str, title: str, body: str) -> None:
    """
    Records one real notification. Does not commit - same convention as
    routers/rewards.py's award_points: caller commits as part of its own
    transaction, so a notification never gets written for a mutation that
    itself rolls back.

    Called from exactly four places, each an already-existing mutation
    point (never a synthetic/polling event):
      - routers/orders.py's create_order ("order_placed")
      - routers/admin.py's advance_delivery ("order_update")
      - routers/rewards.py's award_points/redeem ("points_earned"/"points_redeemed")
      - routers/admin_items.py's update_product, for any PriceWatch a price
        change now satisfies ("price_alert"/"restock")
    """
    db.add(Notification(user_id=user_id, type=type, title=title, body=body))


def _serialize(db: Session, user: User) -> NotificationListResponse:
    items = db.scalars(
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc())
        .limit(LIST_LIMIT)
    ).all()
    unread_count = sum(1 for n in items if n.read_at is None)
    return NotificationListResponse(
        items=[
            {"id": n.id, "type": n.type, "title": n.title, "body": n.body, "created_at": n.created_at, "read_at": n.read_at}
            for n in items
        ],
        unread_count=unread_count,
    )


@router.get("", response_model=NotificationListResponse)
def list_notifications(db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _serialize(db, user)


@router.post("/{notification_id}/read", response_model=NotificationListResponse)
def mark_read(notification_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    notification = db.get(Notification, notification_id)
    if not notification or notification.user_id != user.id:
        raise HTTPException(status_code=404, detail="Notification not found")
    if notification.read_at is None:
        notification.read_at = datetime.now(timezone.utc)
        db.commit()
    return _serialize(db, user)


@router.post("/read-all", response_model=NotificationListResponse)
def mark_all_read(db: Session = Depends(get_db), user: User = Depends(require_user)):
    now = datetime.now(timezone.utc)
    unread = db.scalars(
        select(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None))
    ).all()
    for n in unread:
        n.read_at = now
    if unread:
        db.commit()
    return _serialize(db, user)
