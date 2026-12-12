from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import RewardsAccount, RewardsLedgerEntry, RewardsRedemption, User
from app.routers.auth import require_user
from app.routers.notifications import notify
from app.schemas import RedeemRequest, RewardsPublic

router = APIRouter(prefix="/rewards", tags=["rewards"])

# Ported verbatim from MontKailash.dc.html's TIERS/TIER_BENEFITS/REDEMPTION_CATALOG.
TIERS = [
    {"name": "Bronze", "icon": "🥉", "min": 0},
    {"name": "Silver", "icon": "🥈", "min": 500},
    {"name": "Gold", "icon": "🥇", "min": 1500},
    {"name": "Diamond", "icon": "💎", "min": 5000},
]

TIER_BENEFITS = {
    "Bronze": ["Earn 1 point per $1 spent", "Birthday reward"],
    "Silver": ["Everything in Bronze", "Early access to new arrivals", "Free delivery over $50"],
    "Gold": ["Everything in Silver", "Quarterly bonus points", "Priority support"],
    "Diamond": ["Everything in Gold", "Free delivery on every order", "Exclusive drops"],
}

# Earn rate stays 1 point per $1 spent (100 pts = $1, i.e. 1% back - see
# points_value below); redemption is a flat $1.50-per-150-points block
# rather than the old fixed bundles. Named constants (not inlined into
# REDEMPTION_CATALOG below) so routers/orders.py's checkout redemption
# uses the exact same rate.
REDEMPTION_BLOCK_POINTS = 150
REDEMPTION_BLOCK_VALUE = Decimal("1.50")

REDEMPTION_CATALOG = [
    # Repeatable - a customer with 450 points redeems this 3 times for
    # $4.50 off, same "click it as many times as you can afford" flow the
    # old multi-item catalog already had.
    {"id": "cash_1_50", "label": "$1.50 off your next order", "cost": REDEMPTION_BLOCK_POINTS},
]


def tier_for(points: int) -> dict:
    """Ported from tierFor() in MontKailash.dc.html."""
    idx = 0
    for i, t in enumerate(TIERS):
        if points >= t["min"]:
            idx = i
    tier = TIERS[idx]
    nxt = TIERS[idx + 1] if idx + 1 < len(TIERS) else None
    if nxt:
        pct = min(100, round(((points - tier["min"]) / (nxt["min"] - tier["min"])) * 100))
        to_next = max(0, nxt["min"] - points)
        next_name = nxt["name"]
    else:
        pct = 100
        to_next = 0
        next_name = tier["name"]
    return {
        "name": tier["name"],
        "icon": tier["icon"],
        "pct": pct,
        "to_next": to_next,
        "next_name": next_name,
        "is_max_tier": nxt is None,
    }


def _get_or_create_account(db: Session, user: User) -> RewardsAccount:
    account = db.get(RewardsAccount, user.id)
    if not account:
        account = RewardsAccount(user_id=user.id, points_balance=0)
        db.add(account)
        db.commit()
        db.refresh(account)
    return account


def _serialize(db: Session, user: User) -> RewardsPublic:
    account = _get_or_create_account(db, user)
    tier = tier_for(account.points_balance)
    history = db.scalars(
        select(RewardsLedgerEntry)
        .where(RewardsLedgerEntry.user_id == user.id)
        .order_by(RewardsLedgerEntry.created_at.desc())
        .limit(20)
    ).all()
    catalog = [
        {
            "id": item["id"],
            "label": item["label"],
            "cost": item["cost"],
            "affordable": account.points_balance >= item["cost"],
        }
        for item in REDEMPTION_CATALOG
    ]
    return RewardsPublic(
        points_balance=account.points_balance,
        points_value=Decimal(account.points_balance) / Decimal(100),  # 100 pts = $1, matching pointsApplyAmount in the source
        tier=tier,
        benefits=TIER_BENEFITS[tier["name"]],
        catalog=catalog,
        history=[{"id": h.id, "points": h.points, "reason": h.reason, "created_at": h.created_at} for h in history],
    )


def award_points(db: Session, user_id: int, points: int, reason: str) -> None:
    """
    Called from routers/orders.py after a signed-in checkout completes -
    "Earn 1 point per $1 spent" per TIER_BENEFITS.Bronze. Does not commit;
    caller is expected to commit as part of its own transaction.
    """
    if points <= 0:
        return
    account = db.get(RewardsAccount, user_id)
    if not account:
        account = RewardsAccount(user_id=user_id, points_balance=0)
        db.add(account)
        db.flush()
    account.points_balance += points
    db.add(RewardsLedgerEntry(user_id=user_id, points=points, reason=reason))
    notify(db, user_id=user_id, type="points_earned", title="Points earned", body=f"+{points} pts — {reason}")


@router.get("", response_model=RewardsPublic)
def get_rewards(db: Session = Depends(get_db), user: User = Depends(require_user)):
    return _serialize(db, user)


@router.post("/redeem", response_model=RewardsPublic)
def redeem(body: RedeemRequest, db: Session = Depends(get_db), user: User = Depends(require_user)):
    item = next((i for i in REDEMPTION_CATALOG if i["id"] == body.catalog_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Unknown redemption")

    # Ensures the row exists first (may itself commit - see
    # _get_or_create_account) - then re-fetched below WITH FOR UPDATE so
    # the balance check and the decrement are atomic. Without the lock,
    # two concurrent redemptions could both read a sufficient balance
    # before either commits, redeeming more points than the account has.
    _get_or_create_account(db, user)
    account = db.scalar(select(RewardsAccount).where(RewardsAccount.user_id == user.id).with_for_update())
    if account.points_balance < item["cost"]:
        raise HTTPException(status_code=400, detail="Not enough points")

    account.points_balance -= item["cost"]
    db.add(RewardsRedemption(user_id=user.id, catalog_id=item["id"], cost=item["cost"]))
    db.add(RewardsLedgerEntry(user_id=user.id, points=-item["cost"], reason=f"Redeemed: {item['label']}"))
    notify(db, user_id=user.id, type="points_redeemed", title="Points redeemed", body=f"{item['label']} — -{item['cost']} pts")
    db.commit()
    return _serialize(db, user)
