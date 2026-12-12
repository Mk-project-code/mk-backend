"""
Web Push subscription management for the brand portal - see
app/models.py's BrandPushSubscription and app/push.py's send_brand_push
for how a saved subscription actually gets used.
"""

import hashlib

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import BrandPushSubscription, BrandUser
from app.routers.brand_auth import require_brand
from app.schemas import SubscribeBrandPushRequest, UnsubscribeBrandPushRequest, VapidPublicKeyResponse

router = APIRouter(prefix="/brand", tags=["brand"])


def _hash_endpoint(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


@router.get("/push/vapid-public-key", response_model=VapidPublicKeyResponse)
def get_vapid_public_key():
    # No auth required - this is public by design (the whole point of the
    # VAPID *public* key is that the browser needs it before subscribing,
    # i.e. before there's necessarily a signed-in brand session to gate
    # behind). Empty string if push isn't configured yet - the frontend
    # treats that as "don't show the enable-push option" rather than an
    # error.
    return VapidPublicKeyResponse(public_key=settings.vapid_public_key)


@router.post("/push/subscribe")
def subscribe_brand_push(
    body: SubscribeBrandPushRequest,
    db: Session = Depends(get_db),
    brand: BrandUser = Depends(require_brand),
):
    endpoint_hash = _hash_endpoint(body.endpoint)
    existing = db.scalar(select(BrandPushSubscription).where(BrandPushSubscription.endpoint_hash == endpoint_hash))
    if existing:
        # Same browser subscribing again (e.g. re-enabling after having
        # disabled it) - update in place rather than erroring on the
        # unique constraint, and re-point it at whichever brand account is
        # currently signed in on this device.
        existing.brand_user_id = brand.id
        existing.p256dh = body.keys.p256dh
        existing.auth = body.keys.auth
        existing.endpoint = body.endpoint
    else:
        db.add(
            BrandPushSubscription(
                brand_user_id=brand.id,
                endpoint=body.endpoint,
                endpoint_hash=endpoint_hash,
                p256dh=body.keys.p256dh,
                auth=body.keys.auth,
            )
        )
    db.commit()
    return {"status": "ok"}


@router.post("/push/unsubscribe")
def unsubscribe_brand_push(
    body: UnsubscribeBrandPushRequest,
    db: Session = Depends(get_db),
    brand: BrandUser = Depends(require_brand),
):
    endpoint_hash = _hash_endpoint(body.endpoint)
    sub = db.scalar(
        select(BrandPushSubscription).where(
            BrandPushSubscription.endpoint_hash == endpoint_hash, BrandPushSubscription.brand_user_id == brand.id
        )
    )
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    db.delete(sub)
    db.commit()
    return {"status": "ok"}
