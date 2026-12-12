"""
Background loop that auto-triggers scraper-service runs on a staff-
configured interval (see ScrapeSchedule in models.py and the "Auto-run"
panel on the admin Scraping controls tab, backed by the schedule endpoints
in routers/admin_scraping.py). Runs alongside - not instead of - the
existing manual "Run job now" / upload-triggered paths in app/scraping.py:
a due schedule just queues a ScrapeJob the same way those do, with
triggered_by="scheduler" so it's distinguishable in job history, and is
still blocked by the same single-job-at-a-time rule.

A plain asyncio loop rather than a task-queue library (APScheduler etc) -
this app already runs as a single uvicorn process (see
host-app-ngrok.sh), so an in-process loop checked every
CHECK_INTERVAL_SECONDS is enough. Nothing here needs to survive a restart
beyond what's already in Postgres: a missed interval while the process was
down simply fires on the first check after it's back up, it doesn't queue
a backlog of missed runs.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.database import SessionLocal
from app.models import ScrapeJob, ScrapeSchedule
from app.scraping import run_scrape_job

logger = logging.getLogger(__name__)

# Fine-grained enough against hour-scale intervals without hammering the DB.
CHECK_INTERVAL_SECONDS = 300


def _due_job_type(db) -> str | None:
    """Returns the job_type of the first enabled+due schedule found, or
    None if nothing's due right now. Mirrors admin_scraping.py's own
    _active_job check - a job already queued/running (manual,
    upload-triggered, or a previous scheduler tick) blocks a new one from
    being queued here too."""
    if db.scalar(select(ScrapeJob).where(ScrapeJob.status.in_(["queued", "running"]))):
        return None

    now = datetime.now(timezone.utc)
    schedules = db.scalars(select(ScrapeSchedule).where(ScrapeSchedule.enabled == True)).all()
    for sched in schedules:
        if not sched.interval_hours:
            continue
        last = db.scalar(
            select(ScrapeJob)
            .where(ScrapeJob.job_type == sched.job_type)
            .order_by(ScrapeJob.created_at.desc())
        )
        # Never having run counts as "due immediately" once a schedule is
        # turned on, rather than waiting a full interval from when it was
        # saved - a fresh enable shouldn't feel like it silently did nothing.
        if last is None:
            return sched.job_type
        due_at = last.created_at + timedelta(hours=float(sched.interval_hours))
        if now >= due_at:
            return sched.job_type
    return None


async def run_scrape_scheduler() -> None:
    """Started once from app/main.py's startup event via
    asyncio.create_task - runs for the lifetime of the process."""
    while True:
        try:
            db = SessionLocal()
            try:
                job_type = _due_job_type(db)
                if job_type:
                    job = ScrapeJob(job_type=job_type, status="queued", triggered_by="scheduler")
                    db.add(job)
                    db.commit()
                    db.refresh(job)
                    job_id = job.id
                    logger.info("scrape_scheduler: queued %s job #%s (interval elapsed)", job_type, job_id)
                else:
                    job_id = None
            finally:
                db.close()

            if job_id is not None:
                # Off the event loop - run_scrape_job's start-then-poll
                # loop against mk-scraper's HTTP service blocks for as
                # long as the actual scrape takes (see its
                # scraper_job_timeout_seconds), same as when
                # BackgroundTasks runs it for a manual trigger.
                await asyncio.to_thread(run_scrape_job, job_id, job_type)
        except Exception:
            logger.exception("scrape_scheduler: tick failed")

        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
