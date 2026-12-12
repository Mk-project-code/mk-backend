"""
Minimal transactional-email sender, currently used only for the
password-reset OTP (routers/auth.py's request_password_reset). Two
delivery paths, tried in order:

  1. SendGrid's v3 HTTP API, if SENDGRID_API_KEY is set - preferred, since
     it's a plain HTTPS POST (no outbound SMTP port to worry about behind
     whatever's hosting this).
  2. A generic SMTP relay (stdlib smtplib, no extra dependency), if
     SMTP_HOST is set instead - kept for anyone without a SendGrid account
     who just wants to point this at any ordinary mail server.

Neither configured -> logs the message instead of sending it, so local
dev keeps working without real credentials.
"""

import logging
import smtplib
from email.message import EmailMessage

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

SENDGRID_SEND_URL = "https://api.sendgrid.com/v3/mail/send"


def _send_via_sendgrid(*, to: str, subject: str, body: str) -> None:
    response = httpx.post(
        SENDGRID_SEND_URL,
        headers={"Authorization": f"Bearer {settings.sendgrid_api_key}", "Content-Type": "application/json"},
        json={
            "personalizations": [{"to": [{"email": to}]}],
            "from": {"email": settings.smtp_from_email},
            "subject": subject,
            "content": [{"type": "text/plain", "value": body}],
        },
        timeout=10,
    )
    # SendGrid returns 202 with no body on success - anything else means
    # the request itself was rejected (bad key, unverified sender, etc.),
    # which the caller should see rather than have silently swallowed.
    response.raise_for_status()


def _send_via_smtp(*, to: str, subject: str, body: str) -> None:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.smtp_from_email
    message["To"] = to
    message.set_content(body)

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
        if settings.smtp_use_tls:
            smtp.starttls()
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(message)


def send_email(*, to: str, subject: str, body: str) -> None:
    if settings.sendgrid_api_key:
        _send_via_sendgrid(to=to, subject=subject, body=body)
    elif settings.smtp_host:
        _send_via_smtp(to=to, subject=subject, body=body)
    else:
        logger.warning("No email provider configured - would have sent email to %s: %s\n%s", to, subject, body)
