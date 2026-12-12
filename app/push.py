"""
Sends a real Web Push notification to every browser/device a brand user
has subscribed (app/models.py's BrandPushSubscription). Deliberately not
called from every BrandNotification - see send_brand_push's own docstring
below for the "don't push everything" rule KS asked for.

Neither VAPID key configured -> logs and returns, same "missing config
visible, not silent" convention as app/email_utils.py's send_email and
app/blob_storage.py's upload_brand_image - the difference here is a push
send is always best-effort (see the try/except at each call site in
routers/admin_brand.py), so unlike an image upload, an unconfigured/failed
push must never interrupt the approve/reject/suspend action it rides
along with.
"""

import json
import logging

from pywebpush import WebPushException, webpush
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BrandPushSubscription

logger = logging.getLogger(__name__)

# Not every event type is push-worthy - KS was explicit that pushing on
# every notification trains users to ignore (or disable) push entirely.
# All four of this app's real brand-notification event types (see
# BrandNotification's model docstring) happen to be exactly the kind
# "get them to react" events worth interrupting someone for, so this is
# currently a no-op filter - but it's the single place that rule lives,
# so a future lower-signal event type (once one exists) has somewhere
# real to be excluded rather than every call site needing its own check.
PUSHWORTHY_TYPES = {"edit_approved", "edit_rejected", "account_suspended", "account_reactivated"}


def send_brand_push(db: Session, *, brand_user_id: int, type: str, title: str, body: str) -> None:
    if type not in PUSHWORTHY_TYPES:
        return
    if not settings.vapid_public_key or not settings.vapid_private_key:
        logger.info("Push not configured - would have pushed to brand %s: %s", brand_user_id, title)
        return

    subscriptions = db.scalars(
        select(BrandPushSubscription).where(BrandPushSubscription.brand_user_id == brand_user_id)
    ).all()
    if not subscriptions:
        return

    payload = json.dumps({"title": title, "body": body, "type": type})
    stale_ids: list[int] = []
    for sub in subscriptions:
        try:
            webpush(
                subscription_info={
                    "endpoint": sub.endpoint,
                    "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                },
                data=payload,
                vapid_private_key=settings.vapid_private_key,
                vapid_claims={"sub": settings.vapid_subject},
            )
        except WebPushException as e:
            # A 404/410 from the push service means the browser unsubscribed
            # or the subscription simply expired - the subscription itself
            # is stale, not a transient send failure, so it's cleaned up
            # rather than retried forever. Any other status (network hiccup,
            # 5xx from the push service) is logged and left alone - the next
            # real event will just try again.
            status_code = e.response.status_code if e.response is not None else None
            if status_code in (404, 410):
                stale_ids.append(sub.id)
            else:
                logger.warning("Push send failed for brand %s (subscription %s): %s", brand_user_id, sub.id, e)

    if stale_ids:
        db.query(BrandPushSubscription).filter(BrandPushSubscription.id.in_(stale_ids)).delete(synchronize_session=False)
        db.commit()
