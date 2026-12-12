from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.routers.auth import require_user
from app.schemas import ChangePasswordRequest, UpdateProfileRequest, UserPublic
from app.security import hash_password, validate_password_policy, verify_password

router = APIRouter(prefix="/account", tags=["account"])


@router.patch("/profile", response_model=UserPublic)
def update_profile(body: UpdateProfileRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name can't be empty")
    user.name = name
    db.commit()
    db.refresh(user)
    return user


@router.post("/change-password")
def change_password(body: ChangePasswordRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    # Same validate_password_policy as routers/auth.py's signup - a changed
    # password deserves the exact same policy as a new one, not a looser check.
    policy_error = validate_password_policy(body.new_password)
    if policy_error:
        raise HTTPException(status_code=400, detail=policy_error)

    user.password_hash = hash_password(body.new_password)
    db.commit()
    return {"status": "ok"}
