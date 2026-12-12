"""
Auth for brand/vendor portal logins (BrandUser) - a third account type
alongside customer (routers/auth.py) and staff (routers/staff_auth.py)
auth, same "never double as another login" rule, same shared JWT/bcrypt
machinery from app/security.py (only the "typ" claim differs: "brand").

See routers/brand_products.py for what a signed-in brand user can actually
do (list/edit their own products), and routers/admin_brand.py for how
brand accounts get created (staff-invited, no self-signup) and how their
proposed edits get approved.
"""

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import BrandUser, LoginEvent
from app.schemas import BrandAuthPublic, BrandPublic, BrandSigninRequest
from app.security import create_access_token, decode_access_token, get_client_ip, too_many_recent_failures, verify_password

router = APIRouter(prefix="/brand", tags=["brand"])


def get_current_brand(request: Request, db: Session = Depends(get_db)) -> BrandUser | None:
    """Mirrors get_current_staff in staff_auth.py - status re-checked from
    the DB on every call, not baked into the token, so suspending a brand
    account takes effect on their very next request."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    try:
        claims = decode_access_token(auth_header[7:])
    except jwt.PyJWTError:
        return None
    if claims.get("typ") != "brand":
        return None
    brand = db.get(BrandUser, int(claims["sub"]))
    if not brand or brand.status == "suspended":
        return None
    return brand


def require_brand(brand: BrandUser | None = Depends(get_current_brand)) -> BrandUser:
    if not brand:
        raise HTTPException(status_code=401, detail="Brand sign-in required")
    return brand


def _log_login(db: Session, request: Request, *, email: str, success: bool, failure_reason: str | None) -> None:
    db.add(
        LoginEvent(
            actor_type="brand",
            email=email,
            success=success,
            failure_reason=failure_reason,
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )


@router.post("/signin", response_model=BrandAuthPublic)
def brand_signin(body: BrandSigninRequest, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if too_many_recent_failures(db, email=email, actor_type="brand", ip=get_client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many failed sign-in attempts. Try again in a few minutes.")

    brand = db.scalar(select(BrandUser).where(func.lower(BrandUser.email) == email))
    if not brand or not verify_password(body.password, brand.password_hash):
        _log_login(db, request, email=email, success=False, failure_reason="Incorrect email or password")
        db.commit()
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    if brand.status == "suspended":
        _log_login(db, request, email=email, success=False, failure_reason="Account suspended")
        db.commit()
        raise HTTPException(status_code=403, detail="This account has been suspended.")

    _log_login(db, request, email=email, success=True, failure_reason=None)
    db.commit()

    token = create_access_token(subject_id=brand.id, subject_type="brand")
    return BrandAuthPublic(**BrandPublic.model_validate(brand).model_dump(), access_token=token)


@router.post("/signout")
def brand_signout():
    # Stateless tokens - see routers/auth.py's signout for the same note.
    return {"status": "ok"}


@router.get("/me", response_model=BrandPublic)
def brand_me(brand: BrandUser = Depends(require_brand)):
    return brand
