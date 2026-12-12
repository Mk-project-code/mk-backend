from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.routers.auth import require_user
from app.schemas import ReferralPublic

router = APIRouter(prefix="/referrals", tags=["referrals"])


@router.get("/me", response_model=ReferralPublic)
def get_my_referral(db: Session = Depends(get_db), user: User = Depends(require_user)):
    # Every account has a referral_code from signup onward (see
    # routers/auth.py's signup, and migrations.py's backfill for accounts
    # created before this feature existed) - never null in practice, but
    # generate one on the spot rather than 500ing if an edge case ever
    # leaves it unset.
    if not user.referral_code:
        from app.security import generate_referral_code

        user.referral_code = generate_referral_code()
        db.commit()
        db.refresh(user)

    referred_count = db.scalar(select(func.count()).select_from(User).where(User.referred_by_user_id == user.id)) or 0
    return ReferralPublic(code=user.referral_code, referred_count=referred_count)
