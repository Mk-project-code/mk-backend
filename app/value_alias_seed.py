"""
Seeds ValueAlias (see models.py) with a canonical label for every distinct
brand/category/sub_category string currently in the live catalogue, so
casing/whitespace splits ("Jays"/"JAYS", "Hotbox"/"HOTBOX"/"HotBox") are a
persisted, once-decided fact instead of something recomputed on every
GET /products/facets request (see routers/products.py's
_canonicalize_facet_counts, still used as the live fallback for anything not
yet seeded here).

Safe to call on every startup - and needs to be, unlike the postal-code
import this is modeled on: Product rows keep changing (the scraper
re-imports the OCS catalogue periodically), so this can't be a one-time
"already ran, never again" gate. The algorithm below is instead:

  1. For each field, group ALL of today's distinct raw values by
     value.strip().lower().
  2. If that lowercased key already has an established ValueAlias row
     (source "auto" *or* "manual"), every not-yet-persisted raw value in the
     group is assigned that SAME existing canonical - never recomputed. This
     matters for two reasons: it keeps a canonical label stable across runs
     instead of silently flipping if catalogue proportions shift, and it
     never overwrites a staff correction (a "manual" row IS the established
     canonical for its group from that point on).
  3. Otherwise (a genuinely new group) the most-common-casing raw value
     becomes canonical - the same heuristic _canonicalize_facet_counts
     already used live.
  4. New rows are inserted with ON CONFLICT (field, raw_value) DO NOTHING -
     idempotent across restarts, and this is also what lets a later OCS
     import's new casing variant get picked up on the next startup instead
     of only ever being seeded once at t=0.
"""

import logging
from collections import defaultdict

from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Product, ValueAlias

logger = logging.getLogger(__name__)

# Product columns this covers today - deliberately not size/plant_type (see
# products.py's comment on those: no live duplicates verified yet, so
# they're left on the plain live-heuristic path rather than persisted here).
ALIASED_FIELDS = ("brand", "category", "sub_category")


def seed_value_aliases(db: Session) -> None:
    for field in ALIASED_FIELDS:
        column = getattr(Product, field)
        raw_counts = db.execute(
            select(column, func.count()).where(column.isnot(None)).group_by(column)
        ).all()
        if not raw_counts:
            continue

        counts_by_value: dict[str, int] = dict(raw_counts)

        existing = dict(
            db.execute(
                select(ValueAlias.raw_value, ValueAlias.canonical_value).where(ValueAlias.field == field)
            ).all()
        )
        existing_canonical_by_key = {raw.strip().lower(): canonical for raw, canonical in existing.items()}

        groups: dict[str, list[str]] = defaultdict(list)
        for value in counts_by_value:
            groups[value.strip().lower()].append(value)

        new_rows = []
        for key, members in groups.items():
            if key in existing_canonical_by_key:
                canonical = existing_canonical_by_key[key]
            else:
                canonical = max(members, key=lambda v: (counts_by_value[v], v))
            for value in members:
                if value in existing:
                    continue  # already has its own row (auto or manual) - never touched here
                new_rows.append({"field": field, "raw_value": value, "canonical_value": canonical, "source": "auto"})

        if not new_rows:
            continue

        # new_rows was already filtered against `existing` above, so this
        # insert is only ever racing another process seeding the exact same
        # rows at the exact same moment - the uq_value_alias_field_raw_value
        # constraint is a safety net for that race, not load-bearing logic.
        # No MSSQL equivalent of Postgres's ON CONFLICT DO NOTHING is
        # needed for that: try the whole batch first (the common case, one
        # round-trip), and only fall back to inserting row-by-row -
        # swallowing IntegrityError per row, matching DO NOTHING's "skip
        # just the colliding row" behavior - if something in the batch
        # actually collided.
        try:
            db.execute(insert(ValueAlias), new_rows)
            db.commit()
        except IntegrityError:
            db.rollback()
            for row in new_rows:
                try:
                    db.execute(insert(ValueAlias), [row])
                    db.commit()
                except IntegrityError:
                    db.rollback()
        logger.info("value_alias_seed: added %d new %r alias row(s)", len(new_rows), field)
