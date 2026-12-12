"""
Scraping controls for staff - trigger scraper-service's OCS catalogue
import and competitor-pricing sync from the admin dashboard, see job
history/status, and upload a new OCS catalogue workbook directly (which
forwards it to mk-scraper and immediately triggers an import - no
separate "now click run" step). Previously scraper-service was pure CLI
with no API-level visibility or control at all (see its README's own note
on this being a real gap, not an oversight).

A new router file, same reasoning as admin_users.py/admin_items.py.
"""

import io
import re
import zipfile
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import log_audit
from app.database import get_db
from app.models import ScrapeJob, ScrapeSchedule, StaffUser
from app.routers.staff_auth import ADMIN_TAB_ROLES, require_staff_role
from app.scraping import ENDPOINT_BY_JOB_TYPE, run_scrape_job, run_scrape_job_with_upload
from app.schemas import (
    ScrapeJobListResponse,
    ScrapeJobPublic,
    ScrapeScheduleListResponse,
    ScrapeSchedulePublic,
    TriggerScrapeJobRequest,
    UpdateScrapeScheduleRequest,
)

JOB_ALREADY_ACTIVE_DETAIL = "A scraping job is already queued or running - wait for it to finish"

router = APIRouter(prefix="/admin/scraping", tags=["admin-scraping"])

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25MB - the real OCS workbook is a few MB; generous but not unbounded


def _active_job(db: Session) -> ScrapeJob | None:
    return db.scalar(select(ScrapeJob).where(ScrapeJob.status.in_(["queued", "running"])))


def _commit_new_job(db: Session, job: ScrapeJob) -> None:
    """Commits a newly-added, still-queued ScrapeJob - the `_active_job`
    check above is a plain SELECT with no lock, so two near-simultaneous
    triggers can both pass it before either commits. The single-active
    partial unique index (see app/migrations.py) makes the loser's INSERT
    fail here instead of silently launching a second overlapping job;
    translate that into the same 409 a caller who lost the SELECT race
    would have gotten."""
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=JOB_ALREADY_ACTIVE_DETAIL) from None


@router.get("/jobs", response_model=ScrapeJobListResponse)
def list_jobs(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["scraping"])),
):
    jobs = db.scalars(select(ScrapeJob).order_by(ScrapeJob.created_at.desc()).limit(50)).all()
    return ScrapeJobListResponse(items=jobs)


@router.post("/jobs", response_model=ScrapeJobPublic)
def trigger_job(
    body: TriggerScrapeJobRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["scraping"])),
):
    if _active_job(db):
        raise HTTPException(status_code=409, detail=JOB_ALREADY_ACTIVE_DETAIL)

    job = ScrapeJob(job_type=body.job_type, status="queued", triggered_by=staff.name)
    db.add(job)
    log_audit(db, staff.name, "Triggered scraping job", body.job_type)
    _commit_new_job(db, job)
    db.refresh(job)

    background_tasks.add_task(run_scrape_job, job.id, job.job_type)
    return job


@router.get("/schedule", response_model=ScrapeScheduleListResponse)
def list_schedules(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["scraping"])),
):
    """Always returns one row per ENDPOINT_BY_JOB_TYPE entry (see
    app/scraping.py), synthesizing a disabled default for a job_type that's
    never been configured - the admin UI always has both toggles to show,
    not just whichever happens to already have a row."""
    existing = {s.job_type: s for s in db.scalars(select(ScrapeSchedule)).all()}
    items = [
        existing.get(job_type) or ScrapeSchedule(job_type=job_type, enabled=False, interval_hours=None)
        for job_type in ENDPOINT_BY_JOB_TYPE
    ]
    return ScrapeScheduleListResponse(items=items)


@router.put("/schedule/{job_type}", response_model=ScrapeSchedulePublic)
def update_schedule(
    job_type: str,
    body: UpdateScrapeScheduleRequest,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["scraping"])),
):
    if job_type not in ENDPOINT_BY_JOB_TYPE:
        raise HTTPException(status_code=404, detail="Unknown job type")
    if body.enabled and not body.interval_hours:
        raise HTTPException(status_code=400, detail="An interval is required to enable auto-run")

    sched = db.get(ScrapeSchedule, job_type)
    if not sched:
        sched = ScrapeSchedule(job_type=job_type)
        db.add(sched)

    sched.enabled = body.enabled
    sched.interval_hours = body.interval_hours if body.enabled else None
    sched.updated_by = staff.name

    log_audit(
        db,
        staff.name,
        "Updated scraping auto-run schedule",
        f"{job_type}: {'every ' + str(body.interval_hours) + 'h' if body.enabled else 'disabled'}",
    )
    db.commit()
    db.refresh(sched)
    return sched


def _safe_filename(name: str) -> str:
    """Strips directory separators and anything else that isn't a plain
    filename character, so an uploaded filename can never be used to write
    outside mk-scraper's uploads dir or overwrite something unexpected."""
    base = Path(name).name
    return re.sub(r"[^A-Za-z0-9._-]", "_", base) or "upload.xlsx"


@router.post("/upload", response_model=ScrapeJobPublic)
async def upload_catalogue(
    file: UploadFile,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(require_staff_role(*ADMIN_TAB_ROLES["scraping"])),
):
    if not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Only .xlsx catalogue workbooks are accepted")
    if _active_job(db):
        raise HTTPException(status_code=409, detail=JOB_ALREADY_ACTIVE_DETAIL)

    # Bounded read - was `await file.read()` with no size argument, which
    # buffers the entire multipart body into memory *before* the size check
    # below ever runs. Reading MAX_UPLOAD_BYTES+1 caps how much a caller can
    # force into memory regardless of how large the real upload is.
    contents = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="File is too large")
    # .xlsx files are zip archives - this catches a file that merely has the
    # right extension but isn't a real workbook, before it ever reaches the
    # importer's openpyxl parser. Filename traversal is already handled
    # separately by _safe_filename below (that's about the *name*, this is
    # about the *bytes*).
    if not zipfile.is_zipfile(io.BytesIO(contents)):
        raise HTTPException(status_code=400, detail="File isn't a valid .xlsx workbook")

    # No local write here - the bytes go straight to mk-scraper as part of
    # the job request (see run_scrape_job_with_upload); mk-scraper owns
    # persisting/naming the file it actually imports from (see its
    # service.py's _save_upload). safe_name is just what's recorded here
    # for the admin UI's job-history column.
    safe_name = _safe_filename(file.filename)

    job = ScrapeJob(job_type="ocs_import", status="queued", triggered_by=staff.name, source_file=safe_name)
    db.add(job)
    log_audit(db, staff.name, "Uploaded catalogue sheet", safe_name)
    _commit_new_job(db, job)
    db.refresh(job)

    background_tasks.add_task(run_scrape_job_with_upload, job.id, safe_name, contents)
    return job
