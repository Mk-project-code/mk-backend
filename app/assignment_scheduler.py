"""
Background loop that expires unanswered driver job offers and auto-
reassigns them to the next eligible driver - Driver App Stage 3. Mirrors
app/scrape_scheduler.py's own shape exactly: a plain asyncio loop rather
than a task-queue library, since this app already runs as a single
uvicorn process (see that file's docstring) - no reason for a second,
different scheduling mechanism just because the thing being scheduled is
different.

Without this, an offer would only ever expire lazily, when a driver or
staff member happens to poll/load a page after the deadline passes - that
doesn't match the Driver App proposal's own "an unanswered countdown
sends the offer to the next driver automatically," which has to happen
even if nobody's actively looking at anything.
"""

import asyncio
import logging

from sqlalchemy import select

from app.database import SessionLocal
from app.models import DeliveryAssignment
from app.routers.driver_assignments import _expire_and_reassign

logger = logging.getLogger(__name__)

# Fine-grained against a 90-second default offer timeout without
# hammering the DB - tune alongside OFFER_TIMEOUT_SECONDS if that changes.
CHECK_INTERVAL_SECONDS = 15


async def run_assignment_scheduler() -> None:
    """Started once from app/main.py's startup event via
    asyncio.create_task - runs for the lifetime of the process."""
    while True:
        try:
            db = SessionLocal()
            try:
                offered = db.scalars(select(DeliveryAssignment).where(DeliveryAssignment.status == "offered")).all()
                for assignment in offered:
                    _expire_and_reassign(db, assignment)
                if offered:
                    db.commit()
            finally:
                db.close()
        except Exception:
            logger.exception("assignment_scheduler: tick failed")

        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
