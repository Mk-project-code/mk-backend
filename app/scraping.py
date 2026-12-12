"""
Talks to mk-scraper's HTTP service (see mk-scraper/service.py) to run its
pipelines - OCS catalogue import, competitor-pricing sync, and direct-site
pricing scrape - so admin staff can trigger them from the dashboard instead
of SSHing in and running them by hand. mk-scraper is a separate, independently-deployable
service (possibly a different host entirely) reached over HTTP with a
shared-secret bearer token, rather than subprocessed in-tree as it used
to be.

Job start/poll, not one long blocking call: mk-scraper's POST /jobs/*
returns almost immediately (it backgrounds the actual pipeline) and this
module polls GET /jobs/{id} until a terminal status. A single HTTP call
held open for a full run (competitor pricing can take 30+ minutes) would
be fragile against whatever network infra ends up between the two
services once mk-scraper is actually deployed separately - load
balancers/API gateways commonly cap connection duration well under that;
polling never holds one connection open for a run's full duration.

Runs inside a FastAPI BackgroundTask, so the triggering request returns
immediately - status/result land in the ScrapeJob row, polled by the admin
UI (see routers/admin_scraping.py). Only one job at a time is ever
supposed to be running (enforced by admin_scraping.py's queue check before
this is scheduled), so there's no job-vs-job race here - just the
scrape's own DB writes.
"""

import time
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from app.catalogue_corrections import run_catalogue_corrections
from app.config import settings
from app.database import SessionLocal
from app.models import ScrapeJob

ENDPOINT_BY_JOB_TYPE = {
    "ocs_import": "/jobs/ocs-import",
    "competitor_pricing": "/jobs/competitor-pricing",
    "direct_site_pricing": "/jobs/direct-site-pricing",
}

# The start call should return almost instantly (mk-scraper backgrounds
# the actual work) - short timeouts here are a fast-fail against an
# unreachable/misconfigured service, not a budget for the scrape itself.
_START_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)
# Likewise, each individual poll request is short-timeout'd - the
# *overall* per-job budget is enforced by _poll's own deadline loop
# (settings.scraper_job_timeout_seconds), not by one long-lived request.
_POLL_TIMEOUT = httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0)


def _auth_headers() -> dict:
    return {"Authorization": f"Bearer {settings.scraper_api_key}"}


def _start(
    client: httpx.Client,
    job_type: str,
    *,
    file_bytes: bytes | None,
    filename: str | None,
    cities: list[str] | None,
    sources: list[str] | None,
) -> str:
    """POSTs the start-job request to mk-scraper, returns its job id."""
    url = f"{settings.scraper_base_url}{ENDPOINT_BY_JOB_TYPE[job_type]}"
    if job_type == "ocs_import":
        files = (
            {
                "file": (
                    filename,
                    file_bytes,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            }
            if file_bytes
            else None
        )
        resp = client.post(url, headers=_auth_headers(), files=files, timeout=_START_TIMEOUT)
    elif job_type == "direct_site_pricing":
        # No request body - mk-scraper's /jobs/direct-site-pricing takes
        # no parameters (unlike competitor-pricing's optional cities/
        # sources filters), it always runs its one fixed pipeline.
        resp = client.post(url, headers=_auth_headers(), timeout=_START_TIMEOUT)
    else:
        resp = client.post(
            url, headers=_auth_headers(), json={"cities": cities, "sources": sources}, timeout=_START_TIMEOUT
        )
    resp.raise_for_status()
    return resp.json()["id"]


def _poll(client: httpx.Client, remote_id: str) -> dict:
    """Polls mk-scraper's GET /jobs/{id} every scraper_poll_interval_seconds
    until a terminal status or scraper_job_timeout_seconds elapses (a
    time.monotonic() deadline around this *loop* - each individual poll
    request is itself short-timeout'd via _POLL_TIMEOUT). This is what
    keeps the design free of any long-held connection anywhere, per
    module docstring."""
    deadline = time.monotonic() + settings.scraper_job_timeout_seconds
    url = f"{settings.scraper_base_url}/jobs/{remote_id}"
    last: dict | None = None
    while time.monotonic() < deadline:
        time.sleep(settings.scraper_poll_interval_seconds)
        try:
            resp = client.get(url, headers=_auth_headers(), timeout=_POLL_TIMEOUT)
            resp.raise_for_status()
            last = resp.json()
        except httpx.HTTPError:
            # Transient hiccup polling mk-scraper - keep trying rather
            # than failing the whole job on one dropped request; still
            # bounded by the deadline above.
            continue
        if last.get("status") in ("succeeded", "failed"):
            return last
    if last is not None:
        last["_timed_out"] = True
        return last
    return {"status": "failed", "error": "never reached mk-scraper", "_timed_out": True}


def run_scrape_job(job_id: int, job_type: str) -> None:
    """Unchanged signature/call sites - see admin_scraping.py's
    trigger_job and scrape_scheduler.py. No file to forward here;
    mk-scraper reuses its own most-recently-uploaded workbook for
    ocs_import."""
    _run(job_id, job_type, file_bytes=None, filename=None)


def run_scrape_job_with_upload(job_id: int, filename: str, file_bytes: bytes) -> None:
    """Used only by admin_scraping.py's upload_catalogue - forwards the
    just-uploaded workbook's bytes to mk-scraper instead of relying on a
    shared filesystem path. job_type is always ocs_import here."""
    _run(job_id, "ocs_import", file_bytes=file_bytes, filename=filename)


def _run(
    job_id: int,
    job_type: str,
    *,
    file_bytes: bytes | None,
    filename: str | None,
    cities: list[str] | None = None,
    sources: list[str] | None = None,
) -> None:
    """Runs in a BackgroundTask (or asyncio.to_thread from
    scrape_scheduler.py) - opens its own DB session since the request's
    session is already closed by the time this executes."""
    db: Session = SessionLocal()
    try:
        job = db.get(ScrapeJob, job_id)
        if not job:
            return
        job.status = "running"
        job.started_at = datetime.now(timezone.utc)
        db.commit()

        try:
            with httpx.Client() as client:
                remote_id = _start(
                    client, job_type, file_bytes=file_bytes, filename=filename, cities=cities, sources=sources
                )
                result = _poll(client, remote_id)
        except httpx.HTTPError as e:
            # mk-scraper unreachable, or refused the start request - a
            # deployment/config problem, not a scrape failure, but must
            # still be recorded rather than crashing the background task
            # silently.
            job.status = "failed"
            job.stderr = f"Couldn't reach mk-scraper: {e}"
            job.finished_at = datetime.now(timezone.utc)
            db.commit()
            return

        if result.get("_timed_out"):
            job.status = "failed"
            job.stderr = (
                f"Timed out after {settings.scraper_job_timeout_seconds}s waiting for mk-scraper "
                "(the job may still be running there - no cancel request was sent)."
            )
        else:
            job.status = "succeeded" if result.get("status") == "succeeded" else "failed"
            job.summary = result.get("result")
            job.stdout = result.get("log", "")
            job.stderr = result.get("error") or ""

        job.finished_at = datetime.now(timezone.utc)

        # mk-scraper's OCS import MERGE-upserts every mapped column,
        # including category/sub_category, straight from OCS's own raw
        # spreadsheet values (see ocs_catalogue.py's _upsert_products_chunk)
        # - re-running the known corrections here (not just once at backend
        # startup - see app/migrations.py's same-day-only safety net) is
        # what keeps them from quietly regressing on every future import.
        # A successful import is confirmed durably written by mk-scraper's
        # own DB writes by the time _poll() returns "succeeded" here, so
        # this is safe to run immediately, in the same session/commit.
        if job_type == "ocs_import" and job.status == "succeeded":
            run_catalogue_corrections(db)

        db.commit()
    finally:
        db.close()
