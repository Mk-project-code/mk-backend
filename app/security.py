"""
Password hashing + auth-token helpers shared by customer auth
(routers/auth.py) and staff auth (routers/staff_auth.py).

Auth is bearer-token based (JWT, see create_access_token/decode_access_token
below) rather than DB-session-lookup cookies. The raw token is delivered to
the browser only via an httponly cookie set by the Next.js server
(mk-frontend/lib/tokenCookie.js) - the backend itself never sees a cookie,
only an `Authorization: Bearer <token>` header (see
mk-frontend/lib/serverApiProxy.js) - so this doesn't weaken the existing
"backend is never reachable from the browser" property.

Tokens are stateless and carry identity + type only (not role/status), so a
staff suspension or customer disable takes effect on the very next request
rather than waiting for the token to expire - see get_current_user/
get_current_staff in the two auth routers, which re-check status from the
DB on every call. `UserSession`/`StaffSession` (app/models.py) are no
longer written to by anything - left in place rather than dropped, since
nothing depends on removing them.
"""

import secrets
from datetime import datetime, timedelta, timezone

import jwt
from passlib.context import CryptContext
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

SESSION_TTL = timedelta(days=30)  # vestigial - see UserSession/StaffSession note above

# Neither /auth/signin nor /staff/signin had any brute-force protection -
# LoginEvent already recorded every attempt (for the admin login-activity
# view) but nothing ever read it back to slow down repeated failures.
# DB-backed rather than in-memory/Redis, matching the rest of this stack
# (no cache layer exists) - one indexed COUNT per signin attempt, cheap next
# to the bcrypt verify it's guarding.
LOGIN_LOCKOUT_WINDOW = timedelta(minutes=15)

# A lockout keyed purely on email (no IP factor) meant anyone who merely
# knew a victim's email - customer or staff - could lock them out of
# sign-in for LOGIN_LOCKOUT_WINDOW by POSTing 5 wrong passwords from
# anywhere, without needing to guess anything about the attacker's own
# footprint. Now two independent thresholds apply:
#  - PER_SOURCE: failed attempts for this (email, requesting IP) pair. Low,
#    so a single attacking source gets shut down fast - but it only blocks
#    *that* source, so the real accountholder signing in from their own
#    device/network is unaffected even while under attack from elsewhere.
#  - GLOBAL: failed attempts for this email across ANY IP. Higher, so
#    normal mistyped-password mistakes from one person don't trip it
#    quickly, but sustained credential stuffing that rotates IPs to dodge
#    the per-source threshold still gets caught eventually.
LOGIN_LOCKOUT_THRESHOLD_PER_SOURCE = 5  # failed attempts from the same (email, ip) pair within the window
LOGIN_LOCKOUT_THRESHOLD_GLOBAL = 20  # failed attempts for the same email across any ip within the window


def too_many_recent_failures(db: Session, *, email: str, actor_type: str, ip: str | None) -> bool:
    """True if `email` (customer or staff) should be locked out of signing in
    right now - see the two thresholds above. Callers should reject the
    request with 429 *before* verifying the password, so a lockout can't be
    bypassed by finally guessing right."""
    from app.models import LoginEvent  # local import - avoids a models->security->models cycle at module load

    cutoff = datetime.now(timezone.utc) - LOGIN_LOCKOUT_WINDOW
    base_stmt = select(func.count()).select_from(LoginEvent).where(
        LoginEvent.actor_type == actor_type,
        LoginEvent.email == email,
        LoginEvent.success == False,
        LoginEvent.created_at >= cutoff,
    )

    global_count = db.scalar(base_stmt) or 0
    if global_count >= LOGIN_LOCKOUT_THRESHOLD_GLOBAL:
        return True

    if ip:
        per_source_count = db.scalar(base_stmt.where(LoginEvent.ip_address == ip)) or 0
        if per_source_count >= LOGIN_LOCKOUT_THRESHOLD_PER_SOURCE:
            return True

    return False


# Single source of truth for the password policy - previously duplicated
# ad-hoc (min-length only) across routers/auth.py's signup and
# routers/account.py's change_password. 72 bytes is bcrypt's own hard
# truncation limit, not a stylistic choice - passwords past that are
# silently truncated by the hash itself, so rejecting them up front is
# more honest than accepting a password whose extra characters do nothing.
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_BYTES = 72


def validate_password_policy(password: str) -> str | None:
    """Returns a human-readable rejection reason, or None if `password`
    satisfies the policy. Doesn't raise itself so callers (HTTP routes,
    plain scripts) can each decide how to surface the message."""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"Password must be at least {PASSWORD_MIN_LENGTH} characters"
    if len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        return f"Password must be {PASSWORD_MAX_BYTES} bytes or less (most passwords: {PASSWORD_MAX_BYTES} characters)"
    if not any(c.islower() for c in password):
        return "Password must include at least one lowercase letter"
    if not any(c.isupper() for c in password):
        return "Password must include at least one uppercase letter"
    if not any(c.isdigit() for c in password):
        return "Password must include at least one number"
    return None


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    return pwd_context.verify(password, password_hash)


def new_session_token() -> str:
    return secrets.token_hex(32)


# Excludes visually-ambiguous characters (0/O, 1/I/L) since this code gets
# read aloud/typed by hand when shared, not just pasted from a link -
# secrets.choice (not random.choice) because it's still effectively a
# credential (redeeming it links two accounts and eventually pays out
# rewards points, see routers/orders.py's referral-bonus check).
_REFERRAL_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def generate_referral_code(length: int = 7) -> str:
    return "".join(secrets.choice(_REFERRAL_CODE_ALPHABET) for _ in range(length))


def new_otp_code() -> str:
    """A 6-digit numeric OTP for the password-reset email - short enough to
    type by hand, generated with `secrets` (not `random`) since it's a
    genuine credential for a few minutes."""
    return f"{secrets.randbelow(1_000_000):06d}"


def session_expiry() -> datetime:
    return datetime.now(timezone.utc) + SESSION_TTL


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def create_access_token(*, subject_id: int, subject_type: str) -> str:
    """subject_type is "customer" or "staff" - keeps a customer's token from
    ever being usable against a staff-only endpoint or vice versa, since the
    two auth dependencies each check this claim."""
    now = utcnow()
    payload = {
        "sub": str(subject_id),
        "typ": subject_type,
        "iat": now,
        "exp": now + timedelta(minutes=settings.jwt_ttl_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict:
    """Raises jwt.PyJWTError (expired, bad signature, malformed) - callers
    treat any failure the same as "not signed in", never a 500. Rejects a
    purpose-scoped token (see create_purpose_token below) even though it's
    otherwise a validly-signed "customer" token - a session dependency
    should never accept a narrow-purpose token standing in for a real
    session."""
    claims = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    if claims.get("purpose"):
        raise jwt.InvalidTokenError("purpose-scoped token used where a session token is required")
    return claims


def create_purpose_token(*, subject_id: int, purpose: str, ttl_minutes: int) -> str:
    """
    A short-lived, narrowly-scoped token distinct from create_access_token's
    2-hour session token - e.g. the customer's in-store QR code (see
    routers/auth.py's create_instore_token / routers/instore.py). The
    `purpose` claim is what keeps it from ever being usable as a real
    session (decode_access_token above explicitly rejects any token
    carrying one) or for a different purpose than it was minted for
    (decode_purpose_token below checks the claim matches).
    """
    now = utcnow()
    payload = {
        "sub": str(subject_id),
        "typ": "customer",
        "purpose": purpose,
        "iat": now,
        "exp": now + timedelta(minutes=ttl_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_purpose_token(token: str, expected_purpose: str) -> dict:
    """Raises jwt.PyJWTError for expired/bad-signature/malformed tokens
    (same convention as decode_access_token) and also for a token whose
    `purpose` claim doesn't match - so an in-store-link code can't be
    replayed against a different narrow-purpose endpoint, and a real
    session token (no `purpose` claim at all) is rejected here too."""
    claims = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    if claims.get("purpose") != expected_purpose:
        raise jwt.InvalidTokenError("purpose mismatch")
    return claims


def get_client_ip(request) -> str | None:
    """Prefers X-Forwarded-For (the app sits behind ngrok/a reverse proxy in
    every real deployment - see host-app-ngrok.sh) over the direct socket
    address, which would otherwise always read as the proxy's own IP."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None
