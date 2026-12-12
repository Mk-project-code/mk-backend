"""
One-time bulk import of a Canada Post postal-code -> city/province/lat/long
reference CSV into CanadaPostalCode (see models.py) - same "drop a file
into sftp/, it gets picked up automatically" pattern as the OCS catalogue
import (see app/scraping.py), except triggered from app/main.py's
on_startup rather than a staff-clicked job, since this is one-time
reference-data setup rather than an ongoing per-run pipeline.

Safe to call on every startup: it only ever does real work the first time
- once canada_postal_codes has rows, later calls just clean up a
re-dropped CSV (if any) and return. The CSV itself is deleted right after
a successful import, both because it's ~40MB of one-time-use data with no
reason to keep occupying sftp/ once it's in Postgres, and because that
absence is what makes "already imported" cheap to detect without a query
on every request.
"""

import csv
import logging
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import CanadaPostalCode

logger = logging.getLogger(__name__)

CSV_FILENAME = "canada-postalcode.csv"
# Large enough to make a real dent in ~896k rows without building a
# giant single INSERT - pyodbc (with fast_executemany=True, see
# app/database.py) handles a few thousand rows per executemany batch
# comfortably.
BATCH_SIZE = 5000


def _normalize(postal_code: str) -> str:
    return postal_code.upper().replace(" ", "").strip()


def _flush(db: Session, batch: list[dict]) -> None:
    if batch:
        db.bulk_insert_mappings(CanadaPostalCode, batch)
        batch.clear()


def import_postal_codes_if_needed(db: Session) -> None:
    csv_path = Path(settings.sftp_dir) / CSV_FILENAME
    if not csv_path.exists():
        return  # normal steady state - nothing dropped in, or already imported+removed

    already_imported = db.scalar(select(func.count()).select_from(CanadaPostalCode)) > 0
    if already_imported:
        # A re-dropped file with the table already populated shouldn't
        # silently re-import on every future startup - remove it so it
        # doesn't linger; same end state as a successful import.
        csv_path.unlink(missing_ok=True)
        logger.info("postal_import: canada_postal_codes already populated - removed stray %s", csv_path)
        return

    logger.info("postal_import: importing %s into canada_postal_codes...", csv_path)
    seen: set[str] = set()
    batch: list[dict] = []
    total = 0

    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            code = _normalize(row.get("POSTAL_CODE", ""))
            city = (row.get("CITY") or "").strip()
            province = (row.get("PROVINCE_ABBR") or "").strip().upper()
            if not code or not city or not province or code in seen:
                # Source has ~900 duplicate postal codes across differing
                # rows (different lat/lng for the same code) - first one
                # wins rather than erroring on the primary key.
                continue
            try:
                latitude = float(row["LATITUDE"])
                longitude = float(row["LONGITUDE"])
            except (KeyError, ValueError):
                continue

            seen.add(code)
            batch.append(
                {
                    "postal_code": code,
                    "city": city.title(),
                    "province": province,
                    "latitude": latitude,
                    "longitude": longitude,
                }
            )
            if len(batch) >= BATCH_SIZE:
                _flush(db, batch)
                total += BATCH_SIZE

    total += len(batch)
    _flush(db, batch)
    db.commit()
    logger.info("postal_import: imported %s postal codes", total)

    csv_path.unlink()
    logger.info("postal_import: removed %s after successful import", csv_path)
