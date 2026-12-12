"""
Real, *recurring* corrections over Product rows the OCS catalogue import
gets wrong in a specific, known way - as opposed to app/migrations.py's
one-time schema/data backfills. The distinction matters here: OCS
catalogue import (mk-scraper/sources/ocs_catalogue.py's
_upsert_products_chunk) is a full MERGE ... WHEN MATCHED THEN UPDATE SET
across every mapped column, including category/sub_category - so a
one-time fix would silently get overwritten back to OCS's raw values the
next time anyone re-runs an OCS import. Every function here must be called
again after every import, not just once at startup (see
app/scraping.py's _run(), which does exactly that for a succeeded
ocs_import job) - app/migrations.py's run_startup_migrations() also calls
these as a same-day safety net, but that alone isn't enough since imports
can happen far more often than a backend restart.
"""

from sqlalchemy import text
from sqlalchemy.orm import Session


def fix_infused_preroll_categories(db: Session) -> int:
    """
    OCS's own catalogue categorizes an "infused pre-roll" (a rolled,
    smokeable joint coated in a concentrate - diamonds, live resin,
    rosin, ...) by *which concentrate coats it*, under Extracts -
    correct for a jar of that concentrate sold on its own, wrong for a
    pre-roll, which a customer would never think to look for under
    "Extracts". Confirmed real and not a one-off: 588 products across 7
    different Extracts sub-categories share this pattern, while
    Flower>Pre-Rolls (1283 products) has zero "infused" ones - OCS is
    consistently filing every infused pre-roll as a concentrate, never as
    a pre-roll.

    Scoped tightly to rows whose *name* says both "infused" and
    "pre-roll" (not every Extracts row - a real jar of diamonds sold on
    its own must stay under Extracts). Moved to Flower > "Infused
    Pre-Rolls", a distinct sub_category from plain "Pre-Rolls" rather
    than merged into it - these are genuinely different products
    (potency, experience) a customer should be able to browse
    separately. sub_sub_category (which concentrate) is left untouched -
    still real, useful information once the product is filed correctly.

    Reported by KS (recurring complaint per the team) via a Product 360 /
    search screenshot showing "Flavour Bomb 40 Blue Berry Rebel Diamond
    Infused Pre-Roll" tagged "Resin" instead of an infused-pre-roll
    section.
    """
    # LOWER()-wrapped, not a plain LIKE - products.product_name's actual
    # collation (Latin1_General_100_CS_AS_SC_UTF8) is case-SENSITIVE, unlike
    # most columns in this database; a plain `LIKE '%pre-roll%'` silently
    # matched zero rows against real values like "...Diamond Infused
    # Pre-Roll" (confirmed live - this cost a debugging round before the
    # fix, worth leaving as a warning for the next LIKE against this column).
    result = db.execute(
        text(
            """
            UPDATE products
            SET category = 'Flower', sub_category = 'Infused Pre-Rolls'
            WHERE category = 'Extracts'
              AND LOWER(product_name) LIKE '%pre-roll%'
              AND LOWER(product_name) LIKE '%infused%'
            """
        )
    )
    return result.rowcount


# Whitelisted, not built from the row's own `field` string blindly - it's
# interpolated straight into an UPDATE ... SET <field> = :value below (SQL
# doesn't support binding a column name as a parameter), so this set is
# what keeps that safe even though `field` originates from
# brand_products.py's SubmitBrandEditRequest (already validated against the
# identical BRAND_EDITABLE_FIELDS list there - this is a second,
# independent check, not a trust boundary crossing).
_BRAND_NUMERIC_FIELDS = {"thc_min", "thc_max", "cbd_min", "cbd_max"}
_BRAND_TEXT_FIELDS = {"image_url", "additional_images", "short_description", "long_description", "terpenes"}
_BRAND_EDITABLE_FIELDS = _BRAND_NUMERIC_FIELDS | _BRAND_TEXT_FIELDS


def reapply_brand_edits(db: Session) -> int:
    """
    Re-applies every already-approved BrandProductEditRequest onto its
    Product row. Needed for exactly the same reason as
    fix_infused_preroll_categories above: OCS's MERGE-upsert overwrites
    every mapped column on every import, including image_url,
    additional_images, short/long_description, terpenes, and thc/cbd_min/max
    - precisely the fields the brand portal (app/models.py's BrandUser/
    BrandProductEditRequest, routers/brand_products.py +
    routers/admin_brand.py) lets a brand propose edits for. Without this, an
    approved edit would look correct right up until the next OCS import
    silently reverted it back to OCS's raw value - not an "if", a "when".

    Raw SQL rather than the ORM (unlike admin_brand.py's approve_brand_edit,
    which does use setattr on a real Session) - this function is called
    from app/migrations.py's run_startup_migrations() with a plain
    sqlalchemy.engine.Connection (engine.begin()'s context, not a Session),
    which has no .get()/.scalars(); text()-based execute() is the only API
    both a Connection and a Session share, matching
    fix_infused_preroll_categories's own style above.

    Ordered oldest-approved-first per row (`reviewed_at`) so if a field was
    approved more than once over time, the most recent approval is the one
    that ends up applied (last UPDATE wins).
    """
    rows = db.execute(
        text(
            """
            SELECT product_id, field, new_value
            FROM brand_product_edit_requests
            WHERE status = 'approved'
            ORDER BY reviewed_at
            """
        )
    ).fetchall()

    touched: set[int] = set()
    for product_id, field, new_value in rows:
        if field not in _BRAND_EDITABLE_FIELDS:
            continue
        value = float(new_value) if field in _BRAND_NUMERIC_FIELDS and new_value is not None else new_value
        db.execute(
            text(f"UPDATE products SET {field} = :value WHERE id = :product_id"),
            {"value": value, "product_id": product_id},
        )
        touched.add(product_id)
    return len(touched)


def run_catalogue_corrections(db: Session) -> None:
    """Every correction in this module, in one place - called from both
    app/migrations.py's startup pass and app/scraping.py's post-import
    hook, so neither has to be kept in sync with this list by hand."""
    fix_infused_preroll_categories(db)
    reapply_brand_edits(db)
