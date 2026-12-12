"""
Idempotent schema-migration steps for columns added to tables that already
existed in deployed databases before this code shipped.

There's no migration framework (Alembic etc.) in this project -
`Base.metadata.create_all()` (see app/main.py's on_startup) only creates
*missing* tables, it never ALTER TABLEs an existing one. That's fine for
brand-new tables (they pick up every column straight from app/models.py),
but `users` and `stores` already have real rows in the shared dev database,
so new columns on them (`users.status`, `stores.latitude/longitude`) need
an explicit, safe-to-rerun ALTER TABLE here instead.

Run this AFTER create_all() in on_startup - not before - so a completely
fresh database gets `users`/`stores` created first (already including
these columns, straight from the current models.py), and this module then
finds "column already exists" and does nothing.

T-SQL (Azure SQL) port, ported from the original Postgres version. Postgres
had shorthand this dialect doesn't: `ADD COLUMN IF NOT EXISTS` becomes an
`IF COL_LENGTH(...) IS NULL BEGIN ... END` guard per column; a partial
index on a constant expression (`ON scrape_jobs ((true)) WHERE status IN
(...)`) isn't expressible at all in T-SQL (no expression indexes on
anything but a real or persisted-computed column), so it's replaced with a
persisted computed column plus a filtered unique index on that; the two
functional `lower(email)` indexes get the same computed-column treatment.
Each statement is executed individually via its own conn.execute(text(...))
call - not read from one big string and split on ";" the way schema.sql is
read (see app/migrations.py callers) - so there's no risk of an
IF...BEGIN...END block's internal semicolons getting cut in half.
"""

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.catalogue_corrections import run_catalogue_corrections
from app.security import generate_referral_code

# Real coordinates for the seeded store (see seed_defaults.py) - hardcoded
# because there's only one fixed address to place; no geocoding API
# integration exists or is needed for this. Oakville was never a real
# operating location and its Store row was deleted outright (not just
# hidden) - no entry here for it, so a backfill run against an older
# database can't resurrect it.
STORE_COORDINATES = {
    "burlington": (43.3577, -79.7996),  # 1220 Brant St UNIT 3B, Burlington ON
}

# Real city for the seeded store - backfilled the same way as
# STORE_COORDINATES above. Used by the admin "top ordered items near a
# city" report (routers/admin.py) to resolve orders to a store's city.
STORE_CITIES = {
    "burlington": "Burlington",
}

# Real street address - unlike STORE_COORDINATES/STORE_CITIES above, this
# backfill is unconditional (not `WHERE address IS NULL`), because the
# problem here isn't a missing value, it's a *wrong* one: every store row
# already has a non-null address ("2450 Fairview St, Burlington", the old
# placeholder), so a null-guarded UPDATE would never touch it. The admin
# Market & Pricing Desk map (routers/admin_market.py) reads Store.address
# straight from the DB - seed_defaults.py's corrected address only ever
# reaches a *freshly created* database, never backfills an existing row.
STORE_ADDRESSES = {
    "burlington": "1220 Brant St UNIT 3B, Burlington, ON L7P 1X8",
}


def _add_column_if_missing(conn, table: str, column: str, ddl: str) -> None:
    """T-SQL equivalent of `ALTER TABLE t ADD COLUMN IF NOT EXISTS c ...`.
    `ddl` is just the column's type/default/nullability, e.g. "VARCHAR(50)
    NOT NULL DEFAULT 'active'"."""
    conn.execute(
        text(
            f"""
            IF COL_LENGTH('dbo.{table}', '{column}') IS NULL
            BEGIN
                ALTER TABLE {table} ADD {column} {ddl};
            END
            """
        )
    )


def _create_index_if_missing(conn, index: str, table: str, ddl: str) -> None:
    """T-SQL equivalent of `CREATE [UNIQUE] INDEX IF NOT EXISTS ...` - T-SQL
    has no such shorthand, only sys.indexes to check against directly."""
    conn.execute(
        text(
            f"""
            IF NOT EXISTS (
                SELECT 1 FROM sys.indexes
                WHERE name = '{index}' AND object_id = OBJECT_ID('dbo.{table}')
            )
            BEGIN
                {ddl};
            END
            """
        )
    )


def run_startup_migrations(engine: Engine) -> None:
    with engine.begin() as conn:
        _add_column_if_missing(conn, "users", "status", "VARCHAR(50) NOT NULL DEFAULT 'active'")
        # NUMERIC(12, 8), matching Store.latitude/longitude's precision in
        # models.py exactly - see that file's comment on why bare NUMERIC
        # is dangerous on mssql (defaults to NUMERIC(18, 0), silently
        # rounding to whole numbers).
        _add_column_if_missing(conn, "stores", "latitude", "NUMERIC(12, 8)")
        _add_column_if_missing(conn, "stores", "longitude", "NUMERIC(12, 8)")
        _add_column_if_missing(conn, "stores", "city", "VARCHAR(255)")
        _add_column_if_missing(conn, "orders", "channel", "VARCHAR(50) NOT NULL DEFAULT 'online'")
        _add_column_if_missing(conn, "orders", "delivery_address", "VARCHAR(500)")
        _add_column_if_missing(conn, "orders", "delivery_postal", "VARCHAR(20)")

        # At most one scrape_jobs row can be queued/running at a time -
        # routers/admin_scraping.py's trigger_job()/upload_catalogue() both
        # check-then-insert with a plain SELECT, so two near-simultaneous
        # triggers (a double-click, two staff members) could otherwise both
        # pass the check and launch two overlapping scraper subprocesses.
        # Postgres did this with a unique index on a constant expression
        # (`(true)`), which T-SQL can't express directly (no expression
        # indexes on anything but a real or persisted-computed column) - a
        # persisted computed column standing in for "is this row part of
        # the active set" gives the same "at most one" guarantee, but only
        # with an explicit filter excluding the non-active (NULL
        # active_lock) rows from the index - confirmed live that mssql's
        # unique index, UNLIKE Postgres's, allows at most ONE NULL, not
        # unlimited (it treats NULL as an ordinary comparable value, not
        # "always distinct" the way ANSI/Postgres do); an unfiltered
        # version of this index broke on the first real migration run, the
        # moment scrape_jobs had more than one historical (non-active) row.
        # The filter can't reference active_lock itself, though - confirmed
        # live that mssql filtered indexes flatly reject a computed column
        # in the WHERE predicate ("Rewrite the filter expression so that it
        # does not include this column"), even though the same computed
        # column is fine as the index's KEY. `status IN (...)` is the
        # equivalent condition expressed over the real underlying column
        # active_lock's CASE derives from, satisfying that restriction
        # while still indexing (and thus enforcing uniqueness on) the
        # computed value.
        _add_column_if_missing(
            conn,
            "scrape_jobs",
            "active_lock",
            "AS (CASE WHEN status IN ('queued', 'running') THEN 1 END) PERSISTED",
        )
        _create_index_if_missing(
            conn,
            "ix_scrape_jobs_single_active",
            "scrape_jobs",
            "CREATE UNIQUE INDEX ix_scrape_jobs_single_active ON scrape_jobs (active_lock) WHERE status IN ('queued', 'running')",
        )

        # Columns added to Product with index=True in app/models.py after
        # `products` already had rows - same "create_all() only creates
        # missing tables, never alters an existing one" gap as the ALTER
        # TABLEs above, just for indexes instead of columns. Names match
        # SQLAlchemy's own ix_<table>_<column> convention exactly, so a
        # fresh database (where create_all() already creates these) finds
        # "index already exists" here and does nothing.
        for column in (
            "retail_price_cad",
            "plant_type",
            "thc_min",
            "thc_max",
            "cbd_min",
            "cbd_max",
            "craft",
            "ontario_grown",
            "size",
        ):
            _create_index_if_missing(
                conn,
                f"ix_products_{column}",
                "products",
                f"CREATE INDEX ix_products_{column} ON products ({column})",
            )

        for slug, (lat, lng) in STORE_COORDINATES.items():
            conn.execute(
                text(
                    "UPDATE stores SET latitude = :lat, longitude = :lng "
                    "WHERE slug = :slug AND latitude IS NULL"
                ),
                {"lat": lat, "lng": lng, "slug": slug},
            )

        for slug, city in STORE_CITIES.items():
            conn.execute(
                text("UPDATE stores SET city = :city WHERE slug = :slug AND city IS NULL"),
                {"city": city, "slug": slug},
            )

        for slug, address in STORE_ADDRESSES.items():
            conn.execute(
                text("UPDATE stores SET address = :address WHERE slug = :slug AND address <> :address"),
                {"address": address, "slug": slug},
            )

        # Same-day safety net for the recurring catalogue corrections in
        # app/catalogue_corrections.py (e.g. infused pre-rolls miscategorized
        # as Extracts) - the authoritative re-apply point is
        # app/scraping.py's post-ocs_import hook, since a backend restart
        # (this function) happens far less often than a real catalogue
        # import does.
        run_catalogue_corrections(conn)

        # users.email/staff_users.email are unique=True in models.py, but
        # that's a case-SENSITIVE constraint at the DB level - the app only
        # de-duped case-insensitively via a check-then-insert
        # (func.lower(email) == email, in routers/auth.py's signup /
        # routers/staff_auth.py's create_staff), which can't close a real
        # race: two near-simultaneous signups with differently-cased
        # versions of the same email (A@x.com / a@x.com) could both pass
        # that check and both insert, producing two accounts for one real
        # address. Postgres closed this with a functional unique index on
        # lower(email) directly; T-SQL has no expression indexes, so this
        # needs the same persisted-computed-column pattern as
        # ix_scrape_jobs_single_active above. The routers already catch
        # IntegrityError from a race that slips past the pre-check and
        # return the same friendly 400 either way.
        _add_column_if_missing(conn, "users", "email_lower", "AS (LOWER(email)) PERSISTED")
        _create_index_if_missing(
            conn,
            "ux_users_email_lower",
            "users",
            "CREATE UNIQUE INDEX ux_users_email_lower ON users (email_lower)",
        )
        _add_column_if_missing(conn, "staff_users", "email_lower", "AS (LOWER(email)) PERSISTED")
        _create_index_if_missing(
            conn,
            "ux_staff_users_email_lower",
            "staff_users",
            "CREATE UNIQUE INDEX ux_staff_users_email_lower ON staff_users (email_lower)",
        )

        # Google Sign-In (routers/auth.py's POST /auth/google) - users.
        # password_hash was NOT NULL in every deployed database (password
        # signup was the only path until now), so a Google-only account
        # with no password needs it relaxed first. google_sub itself is a
        # brand-new column, added the normal way; its uniqueness (only
        # for non-NULL values, same mssql NULL-handling reasoning as
        # ux_users_email_lower above) is a filtered index, not a plain
        # unique column, since most existing rows will stay NULL.
        conn.execute(text("ALTER TABLE users ALTER COLUMN password_hash VARCHAR(max) NULL"))
        _add_column_if_missing(conn, "users", "google_sub", "VARCHAR(255) NULL")
        _create_index_if_missing(
            conn,
            "ux_users_google_sub",
            "users",
            "CREATE UNIQUE INDEX ux_users_google_sub ON users (google_sub) WHERE google_sub IS NOT NULL",
        )

        # products.is_delisted is nullable=False in models.py now (see its
        # comment) - not always the case for a database that already had
        # rows before this constraint was added, so backfill any existing
        # NULL to its intended default before constraining. Both statements
        # are safe to rerun: the UPDATE only ever touches rows still NULL
        # (none, after the first run); T-SQL's ALTER COLUMN (unlike
        # Postgres's SET NOT NULL shorthand) requires restating the full
        # column definition, but re-applying NOT NULL to an
        # already-NOT-NULL BIT column is still a safe no-op.
        conn.execute(text("UPDATE products SET is_delisted = 0 WHERE is_delisted IS NULL"))
        conn.execute(text("ALTER TABLE products ALTER COLUMN is_delisted BIT NOT NULL"))

        # carts.guest_token is index=True but deliberately NOT unique=True
        # in models.py (see its comment there) - create_all() alone would
        # never enforce real uniqueness for it on mssql, unlike on
        # Postgres where a plain unique index already tolerates unlimited
        # NULLs. This filtered index is the actual uniqueness enforcement,
        # needed on every database (fresh or existing), not just a
        # pre-existing-rows backfill like the ALTER TABLEs above.
        _create_index_if_missing(
            conn,
            "ux_carts_guest_token",
            "carts",
            "CREATE UNIQUE INDEX ux_carts_guest_token ON carts (guest_token) WHERE guest_token IS NOT NULL",
        )

        # Cart(store_id, user_id) - not a plain UniqueConstraint in
        # models.py (see Cart's __table_args__ comment there) - confirmed
        # live that mssql's composite unique index treats a full
        # (store_id, NULL) tuple as an ordinary value needing its own
        # uniqueness, unlike Postgres (any NULL in a unique key is always
        # distinct there), so an unfiltered version broke on the very
        # first migration run, the moment a store had more than one guest
        # cart. Filtering to user_id IS NOT NULL leaves every guest cart
        # (user_id NULL) unconstrained by this index, matching the
        # original Postgres behavior exactly.
        _create_index_if_missing(
            conn,
            "ux_cart_store_user",
            "carts",
            "CREATE UNIQUE INDEX ux_cart_store_user ON carts (store_id, user_id) WHERE user_id IS NOT NULL",
        )

        # CompetitorPrice(competitor_store_id, product_name_raw, brand_raw)
        # - not a plain UniqueConstraint in models.py (see that class's
        # __table_args__ comment) - same NULL-in-a-composite-key risk as
        # Cart above, since brand_raw is nullable. No NULL brand_raw rows
        # exist in production today, but filtered defensively rather than
        # risk the same breakage the moment one appears.
        _create_index_if_missing(
            conn,
            "ux_competitor_price_store_product_brand",
            "competitor_prices",
            "CREATE UNIQUE INDEX ux_competitor_price_store_product_brand "
            "ON competitor_prices (competitor_store_id, product_name_raw, brand_raw) "
            "WHERE brand_raw IS NOT NULL",
        )

        # Referral program (routers/referrals.py) - users.referral_code/
        # referred_by_user_id are new columns on a table that already has
        # real rows, same "create_all() never ALTERs an existing table"
        # gap as the other ALTER TABLEs above. The index below is needed
        # on every database though, not just ones with pre-existing rows -
        # same carts.guest_token reasoning above: referral_code is
        # index=True but deliberately not unique=True in models.py, so
        # this filtered index is the only real uniqueness enforcement,
        # fresh DB or existing. IS NOT NULL is a supported T-SQL
        # filtered-index predicate on a real column - this one (unlike the
        # two computed-column indexes above) ports directly, no computed
        # column needed.
        _add_column_if_missing(conn, "users", "referral_code", "VARCHAR(50)")
        _add_column_if_missing(conn, "users", "referred_by_user_id", "INT NULL REFERENCES users(id)")
        _create_index_if_missing(
            conn,
            "ux_users_referral_code",
            "users",
            "CREATE UNIQUE INDEX ux_users_referral_code ON users (referral_code) WHERE referral_code IS NOT NULL",
        )

        # Every account created before this feature existed still needs a
        # code to share - generated here, one at a time (not a single bulk
        # UPDATE), since each row needs its own unique value and a retry
        # loop on the rare collision. Only ever touches rows still NULL, so
        # this is a no-op on every run after the first.
        user_ids = [row[0] for row in conn.execute(text("SELECT id FROM users WHERE referral_code IS NULL"))]
        for user_id in user_ids:
            for _ in range(5):  # collision retries - astronomically unlikely to ever loop past 1
                code = generate_referral_code()
                if not conn.execute(text("SELECT 1 FROM users WHERE referral_code = :code"), {"code": code}).first():
                    conn.execute(text("UPDATE users SET referral_code = :code WHERE id = :id"), {"code": code, "id": user_id})
                    break

        # 30km delivery radius + apartment buzzer/unit details (see
        # SavedAddress and Order in models.py).
        _add_column_if_missing(conn, "saved_addresses", "unit_number", "VARCHAR(50) NULL")
        _add_column_if_missing(conn, "saved_addresses", "buzzer_code", "VARCHAR(100) NULL")
        _add_column_if_missing(conn, "orders", "delivery_unit_number", "VARCHAR(50) NULL")
        _add_column_if_missing(conn, "orders", "delivery_buzzer_code", "VARCHAR(100) NULL")

        # Driver App Stage 2 (Registration) - `drivers` already has real
        # rows from Stage 1 (driver auth), so these four new columns need
        # the same ALTER-TABLE treatment as everything else above.
        _add_column_if_missing(conn, "drivers", "background_check_consent_at", "DATETIMEOFFSET NULL")
        _add_column_if_missing(conn, "drivers", "verified_by", "INT NULL REFERENCES staff_users(id)")
        _add_column_if_missing(conn, "drivers", "verified_at", "DATETIMEOFFSET NULL")
        _add_column_if_missing(conn, "drivers", "verification_notes", "NVARCHAR(MAX) NULL")

        # Driver App payout feature - `delivery_assignments` already has
        # real rows from Stage 3's live testing, so these two need the
        # same ALTER-TABLE treatment. DriverPayoutRate itself is a
        # brand-new table (create_all handles it), no entry needed here.
        _add_column_if_missing(conn, "delivery_assignments", "distance_km", "NUMERIC(10, 2) NULL")
        _add_column_if_missing(conn, "delivery_assignments", "payout_amount", "NUMERIC(10, 2) NULL")

        # Delivery confirmation PIN - `orders` already has real rows.
        # No backfill: a null delivery_pin (pickup orders, or a delivery
        # order placed before this column existed) just means the
        # proof-of-delivery PIN check is skipped for that one order.
        _add_column_if_missing(conn, "orders", "delivery_pin", "VARCHAR(10) NULL")

        # Live location tracking - `delivery_assignments` already has real
        # rows from earlier stages' live testing.
        _add_column_if_missing(conn, "delivery_assignments", "current_lat", "NUMERIC(9, 6) NULL")
        _add_column_if_missing(conn, "delivery_assignments", "current_lng", "NUMERIC(9, 6) NULL")
        _add_column_if_missing(conn, "delivery_assignments", "location_updated_at", "DATETIMEOFFSET NULL")
        _add_column_if_missing(conn, "orders", "delivery_lat", "NUMERIC(9, 6) NULL")
        _add_column_if_missing(conn, "orders", "delivery_lng", "NUMERIC(9, 6) NULL")

        # Driver App Stage 4 (push notifications) - `drivers` already has
        # real rows from earlier stages' live testing.
        _add_column_if_missing(conn, "drivers", "fcm_token", "NVARCHAR(MAX) NULL")

        # Driver profile photo (shown to customers) - `drivers` already
        # has real rows.
        _add_column_if_missing(conn, "drivers", "profile_photo_url", "NVARCHAR(MAX) NULL")
