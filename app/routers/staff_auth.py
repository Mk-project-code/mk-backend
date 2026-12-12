import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import LoginEvent, StaffUser
from app.schemas import StaffAuthPublic, StaffPublic, StaffSigninRequest
from app.security import create_access_token, decode_access_token, get_client_ip, too_many_recent_failures, verify_password

router = APIRouter(prefix="/staff", tags=["staff"])

# Ported from ADMIN_TAB_ROLES/ADMIN_DEFAULT_TAB in MontKailash.dc.html, then
# extended with the new tabs this overhaul adds (users/items/scraping/
# market/analytics). The "admin" role isn't listed against any tab here -
# it doesn't need to be, since require_staff_role() below always lets it
# through regardless of the listed roles. Exposed to the frontend via
# GET /staff/admin-nav-config so mk-frontend/lib/staffAuth.js no longer
# keeps its own hand-copied version of this dict.
ADMIN_TAB_ROLES = {
    "executive": ["manager", "analyst", "dispatcher"],
    "inventory": ["manager", "analyst", "dispatcher"],
    "product360": ["manager", "analyst", "dispatcher"],
    "delivery": ["manager", "dispatcher"],
    "dataquality": ["manager", "analyst"],
    "reports": ["manager", "analyst", "dispatcher"],
    "staffroles": ["manager"],
    "auditlog": ["manager", "analyst"],
    "users": ["manager"],
    "items": ["manager"],
    "badges": ["manager"],
    "scraping": ["manager"],
    "market": ["manager", "analyst"],
    "analytics": ["manager", "analyst"],
    "instore": ["manager", "dispatcher"],
    # Brand-portal edit approval (see app/models.py's BrandProductEditRequest)
    # - no dedicated "marketing" role for this; manager/analyst already
    # cover it, same as most other review/moderation tabs above.
    "brandedits": ["manager", "analyst"],
    # Driver App registration review (app/routers/admin_driver_verification.py)
    # - same role set as "delivery", since it's the dispatch-adjacent team
    # deciding who's allowed to go online and carry deliveries.
    "driververification": ["manager", "dispatcher"],
    # Customer product claims (see app/models.py's Claim) - same roles as
    # delivery dispatch, since both are store-facing operational queues a
    # dispatcher works day to day.
    "claims": ["manager", "dispatcher"],
    # Verified-purchase product reviews and Community posts/comments (see
    # app/models.py's ProductReview/CommunityPost) - same moderation-queue
    # shape and day-to-day staff as claims above.
    "reviews": ["manager", "dispatcher"],
    "community": ["manager", "dispatcher"],
}
ADMIN_DEFAULT_TAB = {
    "manager": "executive",
    "analyst": "reports",
    "dispatcher": "delivery",
    "admin": "executive",
}


def get_current_staff(request: Request, db: Session = Depends(get_db)) -> StaffUser | None:
    """Bearer-token based, mirroring get_current_user in routers/auth.py -
    see app/security.py's module docstring for why. `status` is re-checked
    from the DB on every call, not baked into the token, so suspending a
    staff account takes effect on their very next request."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    try:
        claims = decode_access_token(auth_header[7:])
    except jwt.PyJWTError:
        return None
    if claims.get("typ") != "staff":
        return None
    staff = db.get(StaffUser, int(claims["sub"]))
    if not staff or staff.status == "suspended":
        return None
    return staff


def require_staff(staff: StaffUser | None = Depends(get_current_staff)) -> StaffUser:
    if not staff:
        raise HTTPException(status_code=401, detail="Staff sign-in required")
    return staff


def require_staff_role(*roles: str):
    def _dep(staff: StaffUser = Depends(require_staff)) -> StaffUser:
        # "admin" is the super-admin role added alongside this JWT
        # overhaul - unrestricted access to every tab and staff-management
        # action, so it doesn't need hand-adding to every entry in
        # ADMIN_TAB_ROLES above.
        if staff.role != "admin" and staff.role not in roles:
            raise HTTPException(status_code=403, detail="Not permitted for this role")
        return staff

    return _dep


@router.get("/admin-nav-config")
def admin_nav_config(staff: StaffUser = Depends(require_staff)):
    return {"tab_roles": ADMIN_TAB_ROLES, "default_tab": ADMIN_DEFAULT_TAB}


def _log_login(db: Session, request: Request, *, email: str, success: bool, failure_reason: str | None) -> None:
    db.add(
        LoginEvent(
            actor_type="staff",
            email=email,
            success=success,
            failure_reason=failure_reason,
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    )


@router.post("/signin", response_model=StaffAuthPublic)
def staff_signin(body: StaffSigninRequest, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if too_many_recent_failures(db, email=email, actor_type="staff", ip=get_client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many failed sign-in attempts. Try again in a few minutes.")

    staff = db.scalar(select(StaffUser).where(func.lower(StaffUser.email) == email))
    if not staff or not verify_password(body.password, staff.password_hash):
        _log_login(db, request, email=email, success=False, failure_reason="Incorrect email or password")
        db.commit()
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    if staff.status == "suspended":
        _log_login(db, request, email=email, success=False, failure_reason="Account suspended")
        db.commit()
        raise HTTPException(status_code=403, detail="This account has been suspended.")

    _log_login(db, request, email=email, success=True, failure_reason=None)
    db.commit()

    token = create_access_token(subject_id=staff.id, subject_type="staff")
    return StaffAuthPublic(**StaffPublic.model_validate(staff).model_dump(), access_token=token)


@router.post("/signout")
def staff_signout():
    # Stateless tokens - see routers/auth.py's signout for the same note.
    return {"status": "ok"}


@router.get("/me", response_model=StaffPublic)
def staff_me(staff: StaffUser = Depends(require_staff)):
    return staff
