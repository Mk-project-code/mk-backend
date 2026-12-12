"""
Auth for the Driver App (Driver) - a fourth account type alongside
customer (routers/auth.py), staff (routers/staff_auth.py), and brand
(routers/brand_auth.py), same "never double as another login" rule, same
shared JWT/bcrypt machinery from app/security.py (only the "typ" claim
differs: "driver"). Unlike BrandUser (staff-invited only), a driver
self-signs-up - same shape as routers/auth.py's customer signup.

Stage 1 (Foundations) only: signup/signin/signout/me. Document upload,
admin verification queue, and everything past "can a driver sign in and
see their own account" are later, separately-planned stages - see the
Driver model's own docstring for why verification_status/is_online/
store_id/vehicle_make_model already exist on the table even though
nothing here lets a driver change them yet.
"""

import jwt
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.blob_storage import upload_driver_profile_photo
from app.database import get_db
from app.models import Driver, LoginEvent, Store
from app.schemas import (
    DriverAuthPublic,
    DriverPublic,
    DriverSigninRequest,
    DriverSignupRequest,
    SetOnlineRequest,
    UpdateDriverProfileRequest,
)
from app.security import (
    create_access_token,
    decode_access_token,
    get_client_ip,
    hash_password,
    too_many_recent_failures,
    validate_password_policy,
    verify_password,
)

router = APIRouter(prefix="/driver", tags=["driver"])


def get_current_driver(request: Request, db: Session = Depends(get_db)) -> Driver | None:
    """Mirrors get_current_brand in brand_auth.py - status re-checked from
    the DB on every call, not baked into the token, so suspending a driver
    account takes effect on their very next request."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    try:
        claims = decode_access_token(auth_header[7:])
    except jwt.PyJWTError:
        return None
    if claims.get("typ") != "driver":
        return None
    driver = db.get(Driver, int(claims["sub"]))
    if not driver or driver.account_status == "suspended":
        return None
    return driver


def require_driver(driver: Driver | None = Depends(get_current_driver)) -> Driver:
    if not driver:
        raise HTTPException(status_code=401, detail="Driver sign-in required")
    return driver


def _log_login(db: Session, request: Request, *, email: str, success: bool, failure_reason: str | None) -> None:
    db.add(
        LoginEvent(
            actor_type="driver",
            email=email,
            success=success,
            failure_reason=failure_reason,
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )


@router.post("/signup", response_model=DriverAuthPublic)
def driver_signup(body: DriverSignupRequest, request: Request, db: Session = Depends(get_db)):
    # Same normalize-once-use-everywhere and policy-check-before-DB-check
    # order as routers/auth.py's customer signup.
    email = body.email.strip().lower()
    policy_error = validate_password_policy(body.password)
    if policy_error:
        raise HTTPException(status_code=400, detail=policy_error)
    if db.scalar(select(Driver).where(func.lower(Driver.email) == email)):
        raise HTTPException(status_code=400, detail="An account with that email already exists")

    # A bad/unknown slug is silently ignored rather than rejecting the
    # signup over it - same "never fail signup over a non-essential
    # field" stance customer signup's referral_code already takes.
    store = db.scalar(select(Store).where(Store.slug == body.store)) if body.store else None

    driver = Driver(
        name=body.name,
        email=email,
        phone=body.phone,
        password_hash=hash_password(body.password),
        store_id=store.id if store else None,
        # Explicit even though these are also the column defaults - the
        # business rule ("not verified, not online until approved") is
        # worth stating at the call site, not just implied by a schema
        # default someone could change later without noticing it also
        # changes what a brand-new signup starts as.
        account_status="active",
        verification_status="pending",
        is_online=False,
    )
    db.add(driver)
    try:
        db.flush()  # assigns driver.id without committing
    except IntegrityError:
        # Same race the customer/brand signups guard against: two
        # near-simultaneous signups with differently-cased versions of the
        # same email can both pass the pre-check above.
        db.rollback()
        raise HTTPException(status_code=400, detail="An account with that email already exists")

    _log_login(db, request, email=email, success=True, failure_reason=None)
    db.commit()
    db.refresh(driver)

    token = create_access_token(subject_id=driver.id, subject_type="driver")
    return DriverAuthPublic(**DriverPublic.model_validate(driver).model_dump(), access_token=token)


@router.post("/signin", response_model=DriverAuthPublic)
def driver_signin(body: DriverSigninRequest, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if too_many_recent_failures(db, email=email, actor_type="driver", ip=get_client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many failed sign-in attempts. Try again in a few minutes.")

    driver = db.scalar(select(Driver).where(func.lower(Driver.email) == email))
    if not driver or not verify_password(body.password, driver.password_hash):
        _log_login(db, request, email=email, success=False, failure_reason="Incorrect email or password")
        db.commit()
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    if driver.account_status == "suspended":
        _log_login(db, request, email=email, success=False, failure_reason="Account suspended")
        db.commit()
        raise HTTPException(status_code=403, detail="This account has been suspended.")

    _log_login(db, request, email=email, success=True, failure_reason=None)
    db.commit()

    token = create_access_token(subject_id=driver.id, subject_type="driver")
    return DriverAuthPublic(**DriverPublic.model_validate(driver).model_dump(), access_token=token)


@router.post("/signout")
def driver_signout():
    # Stateless tokens - see routers/auth.py's signout for the same note.
    return {"status": "ok"}


@router.get("/me", response_model=DriverPublic)
def driver_me(driver: Driver = Depends(require_driver)):
    return driver


@router.patch("/me/profile", response_model=DriverPublic)
def update_profile(
    body: UpdateDriverProfileRequest,
    db: Session = Depends(get_db),
    driver: Driver = Depends(require_driver),
):
    """Driver App Stage 7 - mirrors routers/account.py's update_profile:
    only sets fields actually present in the request, name can't be
    blanked to empty if provided. Deliberately no email/password here."""
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Name can't be empty")
        driver.name = name
    if body.phone is not None:
        driver.phone = body.phone.strip() or None
    if body.vehicle_make_model is not None:
        driver.vehicle_make_model = body.vehicle_make_model.strip() or None
    db.commit()
    db.refresh(driver)
    return driver


@router.patch("/me/online", response_model=DriverPublic)
def set_online(
    body: SetOnlineRequest,
    db: Session = Depends(get_db),
    driver: Driver = Depends(require_driver),
):
    """
    Driver App Stage 3 - genuinely meaningful now that Stage 2's
    verification queue exists (before that, nothing could ever move
    verification_status off "pending", so a toggle here would have been
    fake interactivity with no real path to "on").
    """
    if body.is_online and driver.verification_status != "approved":
        raise HTTPException(status_code=403, detail="You can't go online until your documents are approved.")
    driver.is_online = body.is_online
    db.commit()
    db.refresh(driver)
    return driver


@router.post("/me/profile-photo", response_model=DriverPublic)
async def upload_profile_photo(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    driver: Driver = Depends(require_driver),
):
    """Single-step (not the documents flow's upload-then-reference two
    step) - a profile photo has no separate record of its own to create,
    it's just a column on Driver, same shape as PATCH /me/profile above."""
    file_bytes = await file.read()
    url = upload_driver_profile_photo(file_bytes=file_bytes, content_type=file.content_type or "")
    driver.profile_photo_url = url
    db.commit()
    db.refresh(driver)
    return driver
