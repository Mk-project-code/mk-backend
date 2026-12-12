"""
The delivery progress state machine, pulled out of routers/admin.py so
both the staff side (admin.py's advance_delivery) and the driver side
(routers/driver_delivery.py, Driver App Stage 5) advance the exact same
way - importing admin.py directly from a driver-facing router would
create a circular import (admin.py already imports from
routers/driver_assignments.py, added in Stage 3), so this lives in its
own neutral module instead.

No location-tracking table exists in this schema (no map/live GPS
timeline, no "assigned/arriving" sub-states) - delivery progress is only
ever this same 3-state order status, same as every other part of the app
that reads/writes Order.status for a delivery.
"""

from fastapi import HTTPException

from app.models import Order

DELIVERY_STATUSES = ["preparing", "out_for_delivery", "delivered"]
DELIVERY_EXCEPTION_STATUSES = ["return_pending"]


def advance_order_status(order: Order) -> None:
    """Bumps `order` to the next DELIVERY_STATUSES entry in place - does
    not commit, callers do that as part of their own transaction (same
    convention as app/routers/rewards.py's award_points)."""
    if order.status not in DELIVERY_STATUSES:
        raise HTTPException(status_code=400, detail="Order isn't in an advanceable state")

    idx = DELIVERY_STATUSES.index(order.status)
    if idx + 1 >= len(DELIVERY_STATUSES):
        raise HTTPException(status_code=400, detail="Already delivered")

    order.status = DELIVERY_STATUSES[idx + 1]
