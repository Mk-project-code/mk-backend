"""
FCM push to the driver app's native notification tray - Driver App
Stage 4. Separate from app/push.py (that one's Web Push/VAPID for the
brand portal's browser notifications - a different protocol and a
different audience entirely, not something to extend for a native
mobile app).

No `firebase_service_account_json` configured -> logs and no-ops, same
"missing config visible, never crashes the action it rides along with"
rule as app/push.py's send_brand_push and app/email_utils.py's
send_email.
"""

import json
import logging

import firebase_admin
from firebase_admin import credentials, messaging
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Driver

logger = logging.getLogger(__name__)

_app: firebase_admin.App | None = None
_app_init_failed = False


def _get_app() -> firebase_admin.App | None:
    global _app, _app_init_failed
    if _app is not None or _app_init_failed:
        return _app
    if not settings.firebase_service_account_json:
        _app_init_failed = True
        return None
    try:
        cred = credentials.Certificate(json.loads(settings.firebase_service_account_json))
        _app = firebase_admin.initialize_app(cred)
    except Exception:
        logger.exception("fcm: failed to initialize firebase_admin from firebase_service_account_json")
        _app_init_failed = True
        return None
    return _app


def send_driver_push(db: Session, *, driver_id: int, title: str, body: str, data: dict[str, str] | None = None) -> None:
    app = _get_app()
    if app is None:
        logger.info("Push not configured - would have pushed to driver %s: %s", driver_id, title)
        return

    driver = db.get(Driver, driver_id)
    if not driver or not driver.fcm_token:
        return

    message = messaging.Message(
        notification=messaging.Notification(title=title, body=body),
        data=data or {},
        token=driver.fcm_token,
    )
    try:
        messaging.send(message, app=app)
    except messaging.UnregisteredError:
        # The app was uninstalled, or the token otherwise went stale -
        # this token will never succeed again, so clear it rather than
        # retrying it on every future offer.
        driver.fcm_token = None
        db.commit()
    except Exception:
        logger.exception("fcm: send failed for driver %s", driver_id)
