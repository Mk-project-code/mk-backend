from datetime import datetime, timedelta, timezone

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.email_utils import send_email
from app.models import LoginEvent, PasswordResetCode, User
from app.schemas import (
    GoogleSigninRequest,
    InstoreTokenResponse,
    PasswordResetRequest,
    PasswordResetVerifyRequest,
    SigninRequest,
    SignupRequest,
    UserAuthPublic,
    UserPublic,
)
from app.security import (
    create_access_token,
    create_purpose_token,
    decode_access_token,
    generate_referral_code,
    get_client_ip,
    hash_password,
    new_otp_code,
    too_many_recent_failures,
    validate_password_policy,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])

INSTORE_TOKEN_TTL_MINUTES = 5  # long enough to walk to the counter, short enough a screenshot goes stale fast
OTP_TTL_MINUTES = 10  # long enough to check email and come back, short enough a leaked/guessed code doesn't stay live

# Reused across every /auth/google call (google-auth's own recommendation -
# an HTTP transport object, not per-request state) so Google's signing-key
# fetch is connection-pooled/cached instead of a fresh TLS handshake every
# sign-in.
_google_request = google_requests.Request()


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    """Optional auth dependency - returns None for guests instead of 401ing.

    Bearer-token based (see app/security.py's module docstring) - the raw
    JWT arrives via Authorization header, forwarded by
    mk-frontend/lib/serverApiProxy.js from an httponly cookie the browser
    never reads. Role/status is re-checked from the DB on every call (not
    baked into the token) so a disabled account is locked out on its very
    next request, not just after the token expires.
    """
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    try:
        claims = decode_access_token(auth_header[7:])
    except jwt.PyJWTError:
        return None
    if claims.get("typ") != "customer":
        return None
    user = db.get(User, int(claims["sub"]))
    if not user or user.status == "disabled":
        return None
    return user


def require_user(user: User | None = Depends(get_current_user)) -> User:
    if not user:
        raise HTTPException(status_code=401, detail="Sign in required")
    return user


def _log_login(db: Session, request: Request, *, email: str, success: bool, failure_reason: str | None) -> None:
    db.add(
        LoginEvent(
            actor_type="customer",
            email=email,
            success=success,
            failure_reason=failure_reason,
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )


@router.post("/signup", response_model=UserAuthPublic)
def signup(body: SignupRequest, request: Request, db: Session = Depends(get_db)):
    # Lower-cased/stripped once, used everywhere below - EmailStr (see
    # schemas.py) validates the shape but doesn't normalize case, so
    # "User@x.com" and "user@x.com" would otherwise pass the duplicate
    # check as two different accounts and then confusingly fail to sign
    # in with "the other" casing.
    email = body.email.strip().lower()
    policy_error = validate_password_policy(body.password)
    if policy_error:
        raise HTTPException(status_code=400, detail=policy_error)
    if db.scalar(select(User).where(func.lower(User.email) == email)):
        raise HTTPException(status_code=400, detail="An account with that email already exists")

    # A bad/unknown code is silently ignored rather than rejecting the
    # signup over it - the referral program (routers/referrals.py) is a
    # bonus, not a gate on account creation. Never let a user refer
    # themselves via their own code, in case it ever gets echoed back.
    referred_by = None
    if body.referral_code:
        referred_by = db.scalar(select(User).where(User.referral_code == body.referral_code.strip().upper()))

    user = User(
        name=body.name,
        email=email,
        password_hash=hash_password(body.password),
        referral_code=generate_referral_code(),
        referred_by_user_id=referred_by.id if referred_by else None,
    )
    db.add(user)
    try:
        db.flush()  # assigns user.id without committing
    except IntegrityError:
        # The pre-check above is a fast, friendly error for the common
        # case, but can't close a genuine race: two near-simultaneous
        # signups with differently-cased versions of the same email
        # (A@x.com / a@x.com) can both pass it and both reach this INSERT.
        # The functional unique index on lower(email) (see migrations.py)
        # is what actually stops the second one - caught here and turned
        # into the same friendly response instead of a raw 500.
        db.rollback()
        raise HTTPException(status_code=400, detail="An account with that email already exists")

    _log_login(db, request, email=email, success=True, failure_reason=None)
    db.commit()
    db.refresh(user)

    token = create_access_token(subject_id=user.id, subject_type="customer")
    return UserAuthPublic(**UserPublic.model_validate(user).model_dump(), access_token=token)


@router.post("/signin", response_model=UserAuthPublic)
def signin(body: SigninRequest, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if too_many_recent_failures(db, email=email, actor_type="customer", ip=get_client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many failed sign-in attempts. Try again in a few minutes.")

    user = db.scalar(select(User).where(func.lower(User.email) == email))
    if not user or not verify_password(body.password, user.password_hash):
        _log_login(db, request, email=email, success=False, failure_reason="Incorrect email or password")
        db.commit()
        raise HTTPException(status_code=401, detail="Incorrect email or password")
    if user.status == "disabled":
        _log_login(db, request, email=email, success=False, failure_reason="Account disabled")
        db.commit()
        raise HTTPException(status_code=403, detail="This account has been disabled")

    _log_login(db, request, email=email, success=True, failure_reason=None)
    db.commit()

    token = create_access_token(subject_id=user.id, subject_type="customer")
    return UserAuthPublic(**UserPublic.model_validate(user).model_dump(), access_token=token)


@router.post("/google", response_model=UserAuthPublic)
def google_signin(body: GoogleSigninRequest, request: Request, db: Session = Depends(get_db)):
    """
    One endpoint for every platform (web, iOS, Android) - each verifies its
    ID token was issued for the same Web client (settings.google_client_id
    as the audience; see that setting's own comment on why iOS/Android use
    it too as their serverClientId rather than their own platform client
    ID), so this check is identical regardless of where the sign-in
    happened.

    Account matching, in order: existing google_sub (fastest, most
    stable - a Google account's sub never changes) -> existing password
    account with the same verified email (linked by setting google_sub on
    it, password_hash untouched - a customer who signed up with a
    password shouldn't end up with two separate accounts just because they
    later click "Sign in with Google") -> brand-new account.
    """
    if not settings.google_client_id:
        raise HTTPException(status_code=503, detail="Google sign-in isn't configured yet")

    try:
        claims = google_id_token.verify_oauth2_token(body.id_token, _google_request, settings.google_client_id)
    except ValueError:
        # Covers every failure mode the library raises as ValueError:
        # malformed, expired, bad signature, or audience/issuer mismatch -
        # none of these are the caller's business to distinguish, same
        # "any failure = not signed in" convention as decode_access_token.
        raise HTTPException(status_code=401, detail="Invalid Google sign-in token")

    google_sub = claims["sub"]
    email = (claims.get("email") or "").strip().lower()
    if not email or not claims.get("email_verified"):
        # Google *can* return an unverified email (e.g. a non-Google-hosted
        # address added to the account but never confirmed) - trusting it
        # would let someone sign in as an email they don't actually
        # control.
        raise HTTPException(status_code=400, detail="Your Google account's email must be verified")
    name = claims.get("name") or email.split("@")[0]

    user = db.scalar(select(User).where(User.google_sub == google_sub))
    if not user:
        user = db.scalar(select(User).where(func.lower(User.email) == email))
        if user:
            user.google_sub = google_sub
        else:
            referred_by = None
            if body.referral_code:
                referred_by = db.scalar(select(User).where(User.referral_code == body.referral_code.strip().upper()))
            user = User(
                name=name,
                email=email,
                password_hash=None,
                google_sub=google_sub,
                referral_code=generate_referral_code(),
                referred_by_user_id=referred_by.id if referred_by else None,
            )
            db.add(user)
            try:
                db.flush()
            except IntegrityError:
                # Same race as signup() above - two near-simultaneous first
                # Google sign-ins for the same email/sub.
                db.rollback()
                raise HTTPException(status_code=400, detail="An account with that email already exists")

    if user.status == "disabled":
        _log_login(db, request, email=email, success=False, failure_reason="Account disabled")
        db.commit()
        raise HTTPException(status_code=403, detail="This account has been disabled")

    _log_login(db, request, email=email, success=True, failure_reason=None)
    db.commit()
    db.refresh(user)

    token = create_access_token(subject_id=user.id, subject_type="customer")
    return UserAuthPublic(**UserPublic.model_validate(user).model_dump(), access_token=token)


@router.post("/signout")
def signout():
    # Stateless tokens - there's nothing server-side to revoke before
    # expiry. Signing out is the Next.js layer clearing the httponly cookie
    # (see mk-frontend/pages/api/auth/signout.js) so the browser simply
    # stops sending a token; this endpoint is kept only so that flow has
    # something to call.
    return {"status": "ok"}


@router.get("/me", response_model=UserPublic)
def me(user: User = Depends(require_user)):
    return user


@router.post("/instore-token", response_model=InstoreTokenResponse)
def create_instore_token(user: User = Depends(require_user)):
    """
    Mints the short-lived, purpose-scoped token shown as a QR code on
    pages/account/qr.js - scanned by staff (see routers/instore.py) to
    identify the customer before an in-store checkout, or to attach a
    phone order to their account. Deliberately NOT the 2-hour session
    token: create_purpose_token stamps a `purpose` claim that
    decode_access_token refuses to accept as a real session (app/
    security.py), and this token expires in minutes, not hours.

    This is the one deliberate exception to "the raw JWT never reaches
    client JS" (see security.py's module docstring / lib/tokenCookie.js on
    the frontend) - safe here specifically because the token can only be
    used for this one narrow action and goes stale within minutes.
    """
    token = create_purpose_token(subject_id=user.id, purpose="instore_link", ttl_minutes=INSTORE_TOKEN_TTL_MINUTES)
    return InstoreTokenResponse(token=token, expires_in_seconds=INSTORE_TOKEN_TTL_MINUTES * 60)


@router.post("/request-password-reset")
def request_password_reset(body: PasswordResetRequest, db: Session = Depends(get_db)):
    # Deliberately doesn't reveal whether the email has an account -
    # matches AuthPage.dc.html's copy ("If that email has an account, a
    # reset link was sent"), which is non-committal by design. Always
    # returns the same {"status": "ok"} regardless of whether a user was
    # found or an email actually went out, so a caller can't distinguish
    # "no such account" from "account exists, code sent" by timing or
    # response shape.
    email = body.email.strip().lower()
    user = db.scalar(select(User).where(func.lower(User.email) == email))
    if user:
        otp = new_otp_code()
        db.add(
            PasswordResetCode(
                user_id=user.id,
                code_hash=hash_password(otp),
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=OTP_TTL_MINUTES),
            )
        )
        db.commit()
        send_email(
            to=user.email,
            subject="Your MontKailash password reset code",
            body=f"Your password reset code is {otp}. It expires in {OTP_TTL_MINUTES} minutes. If you didn't request this, you can ignore this email.",
        )
    return {"status": "ok"}


@router.post("/reset-password")
def reset_password(body: PasswordResetVerifyRequest, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    generic_error = HTTPException(status_code=400, detail="That code is invalid or has expired. Request a new one.")

    user = db.scalar(select(User).where(func.lower(User.email) == email))
    if not user:
        raise generic_error

    # Most recent still-usable code first - a user who requests a new code
    # after an earlier one should have the earlier one implicitly
    # superseded, not still independently redeemable.
    candidates = db.scalars(
        select(PasswordResetCode)
        .where(
            PasswordResetCode.user_id == user.id,
            PasswordResetCode.consumed_at.is_(None),
            PasswordResetCode.expires_at > datetime.now(timezone.utc),
        )
        .order_by(PasswordResetCode.created_at.desc())
    ).all()
    match = next((c for c in candidates if verify_password(body.otp, c.code_hash)), None)
    if not match:
        raise generic_error

    policy_error = validate_password_policy(body.new_password)
    if policy_error:
        raise HTTPException(status_code=400, detail=policy_error)

    user.password_hash = hash_password(body.new_password)
    match.consumed_at = datetime.now(timezone.utc)
    db.commit()
    return {"status": "ok"}
