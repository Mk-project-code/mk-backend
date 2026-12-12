"""
One-off migration: copies every row from the old Postgres database into the
new Azure SQL database, table by table, in FK-dependency order.

Run this ONCE, during the maintenance window described in the migration
plan - after the ported app code has been deployed, and after both
services have been stopped (no more writes to the Postgres source of
truth). It does NOT touch the source Postgres database at all (read-only)
and is safe to re-run against an EMPTY target if something goes wrong
partway (drop and recreate the target database, or truncate its tables,
before retrying) - it is not incremental/resumable mid-table.

This script has its OWN source (Postgres) and target (Azure SQL)
connection settings, entirely separate from mk-backend/.env and
mk-scraper/.env - it needs both databases at once (reads one, writes the
other), which neither service's own single-database .env can express, and
keeping it separate also means you can point this at a scratch/test Azure
SQL database for a dry run without touching either service's real config
at all (see the migration plan's §8 testing step).

Configure it via scripts/.env.migration (copy scripts/.env.migration.example
and fill in both sides) - loaded automatically on import, same env_file
pattern app/config.py uses for the services' own .env files:

    SOURCE_DB_HOST=polo            # the old Postgres host
    SOURCE_DB_PORT=6432
    SOURCE_DB_USER=postgres
    SOURCE_DB_PASSWORD=...
    SOURCE_DB_NAME=montkailash_db

    TARGET_DB_HOST=mk-db-server.database.windows.net   # the new Azure SQL server
    TARGET_DB_PORT=1433
    TARGET_DB_USER=mk-db-super
    TARGET_DB_PASSWORD=...
    TARGET_DB_NAME=mk-database

Usage (from mk-backend/, in a venv with BOTH drivers installed - see
scripts/requirements-migration.txt):

    python -m scripts.migrate_to_mssql              # real run: create schema, copy, verify
    python -m scripts.migrate_to_mssql --dry-run     # print the table plan + source row counts, write nothing
    python -m scripts.migrate_to_mssql --verify-only # compare row counts + FK spot-checks against an already-migrated target, write nothing
"""

import argparse
import re
import sys
from pathlib import Path

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import MetaData, Table, create_engine, insert, select, text
from sqlalchemy.engine import URL, Engine

_SCRIPTS_DIR = Path(__file__).resolve().parent
load_dotenv(_SCRIPTS_DIR / ".env.migration")


class _MigrationSettings(BaseSettings):
    """Deliberately separate from app.config.Settings - this script's env
    vars (SOURCE_DB_*/TARGET_DB_*) are namespaced differently from both
    services' plain DB_* vars specifically so this file can never be
    confused with, or accidentally loaded from, mk-backend/.env or
    mk-scraper/.env."""

    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    source_db_host: str = "localhost"
    source_db_port: int = 5432
    source_db_user: str = "postgres"
    source_db_password: str = ""
    source_db_name: str = "montkailash_db"

    target_db_host: str = "localhost"
    target_db_port: int = 1433
    target_db_user: str = "sa"
    target_db_password: str = ""
    target_db_name: str = "montkailash_db"

    @property
    def source_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg2",
            username=self.source_db_user,
            password=self.source_db_password,
            host=self.source_db_host,
            port=self.source_db_port,
            database=self.source_db_name,
        )

    @property
    def target_url(self) -> URL:
        return URL.create(
            "mssql+pyodbc",
            username=self.target_db_user,
            password=self.target_db_password,
            host=self.target_db_host,
            port=self.target_db_port,
            database=self.target_db_name,
            query={
                "driver": "ODBC Driver 18 for SQL Server",
                "Encrypt": "yes",
                "TrustServerCertificate": "no",
                "Connection Timeout": "30",
            },
        )


settings = _MigrationSettings()

# These imports pull in app.database's Base (and, via app.models, every
# model class - registering all 31 tables on Base.metadata) purely for
# their table/DDL definitions; app.config.settings/app.database.engine
# (the services' own single-database connection) are deliberately NOT
# imported or used anywhere in this script.
from app.database import Base  # noqa: E402
from app.migrations import run_startup_migrations  # noqa: E402
from app.models import CompetitorPrice  # noqa: E402, F401 - import side effect: registers every model on Base.metadata

# mk-scraper is a sibling service/repo, not an installed package - its
# schema.sql is the only place competitor_price_history is defined (see
# app/migrations.py's module docstring and the migration plan's note on
# this gap: mk-backend's models.py has no model for it). Read straight off
# disk rather than importing mk-scraper's Python modules cross-package.
SCRAPER_SCHEMA_SQL = _SCRIPTS_DIR.parent.parent / "mk-scraper" / "schema.sql"

BATCH_SIZE = 2000


def _ensure_target_schema(engine: Engine) -> None:
    """Recreates the app's own startup schema-creation path against the
    target, in order: mk-backend's ORM tables, its idempotent
    migrations.py ALTER/index steps, then mk-scraper's schema.sql (for
    competitor_price_history, which is otherwise uncovered - see this
    file's module docstring)."""
    print("Creating schema on target (Base.metadata.create_all)...")
    Base.metadata.create_all(bind=engine)
    print("Running startup migrations (computed columns, filtered indexes, backfills)...")
    run_startup_migrations(engine)
    print("Ensuring mk-scraper's tables (schema.sql) exist on target...")
    ddl = SCRAPER_SCHEMA_SQL.read_text()
    with engine.begin() as conn:
        for statement in re.split(r"(?im)^\s*GO\s*$", ddl):
            statement = statement.strip()
            if statement:
                conn.execute(text(statement))


def _reflect(engine: Engine, table_name: str) -> Table:
    md = MetaData()
    return Table(table_name, md, autoload_with=engine)


def _migration_order(source_engine: Engine) -> list[Table]:
    """mk-backend's own models cover every table except
    competitor_price_history (see this file's module docstring) - append
    that one at the end, reflected from source, since it FKs to
    competitor_prices which is already covered by Base.metadata."""
    tables = list(Base.metadata.sorted_tables)
    tables.append(_reflect(source_engine, "competitor_price_history"))
    return tables


def _identity_column(table: Table) -> str | None:
    """Name of the single-column Integer autoincrement PK, if this table
    has one - these need SET IDENTITY_INSERT ON while writing, to preserve
    the existing PK values that other tables' FKs point at. Every table in
    this schema follows the "id INTEGER PRIMARY KEY" convention for its
    autoincrement PK except a handful whose PK is itself a FK to another
    table (e.g. RewardsAccount.user_id) or a natural string key (e.g.
    ScrapeSchedule.job_type, UserSession.token) - neither of those is an
    IDENTITY column on the target, so they're deliberately excluded here
    by name/type rather than guessed generically."""
    pk_cols = list(table.primary_key.columns)
    if len(pk_cols) == 1 and pk_cols[0].name == "id" and str(pk_cols[0].type).upper().startswith("INT"):
        return "id"
    return None


def _row_count(engine: Engine, table_name: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()


def _copy_table(source_engine: Engine, target_engine: Engine, table: Table) -> int:
    source_table = _reflect(source_engine, table.name)
    columns = [c.name for c in table.columns]
    identity_col = _identity_column(table)

    total = 0
    with source_engine.connect() as src_conn, target_engine.connect() as dst_conn:
        if identity_col:
            dst_conn.execute(text(f"SET IDENTITY_INSERT {table.name} ON"))
        try:
            # Keyset pagination on the PK rather than OFFSET/LIMIT - cheap
            # and stable even for the largest tables here
            # (competitor_prices, products) without an ever-growing OFFSET
            # scan.
            order_col = source_table.c.id if "id" in source_table.c else list(source_table.primary_key.columns)[0]
            last_id = None
            while True:
                stmt = select(source_table).order_by(order_col).limit(BATCH_SIZE)
                if last_id is not None:
                    stmt = stmt.where(order_col > last_id)
                rows = [dict(row._mapping) for row in src_conn.execute(stmt)]
                if not rows:
                    break
                dst_conn.execute(insert(table), [{c: r.get(c) for c in columns} for r in rows])
                dst_conn.commit()
                total += len(rows)
                last_id = rows[-1][order_col.name]
                print(f"  {table.name}: {total} rows copied...", end="\r")
        finally:
            if identity_col:
                dst_conn.execute(text(f"SET IDENTITY_INSERT {table.name} OFF"))
                dst_conn.commit()
    print(f"  {table.name}: {total} rows copied.       ")
    return total


def _verify(source_engine: Engine, target_engine: Engine, tables: list[Table]) -> bool:
    ok = True
    print("\nVerifying row counts (source vs target):")
    for table in tables:
        src_count = _row_count(source_engine, table.name)
        dst_count = _row_count(target_engine, table.name)
        status = "OK" if src_count == dst_count else "MISMATCH"
        if src_count != dst_count:
            ok = False
        print(f"  {table.name:35s} source={src_count:>8}  target={dst_count:>8}  {status}")

    # Spot-check a handful of FK relationships rather than every row -
    # enough to catch a systematic problem (e.g. an IDENTITY_INSERT step
    # skipped, silently renumbering PKs and breaking every FK) without a
    # full join-everything pass.
    print("\nSpot-checking order -> order_items -> product FK chains:")
    with target_engine.connect() as conn:
        sample = conn.execute(text("SELECT TOP 5 id FROM orders ORDER BY id")).scalars().all()
        for order_id in sample:
            item_count = conn.execute(
                text("SELECT COUNT(*) FROM order_items WHERE order_id = :oid"), {"oid": order_id}
            ).scalar_one()
            dangling = conn.execute(
                text(
                    "SELECT COUNT(*) FROM order_items oi "
                    "LEFT JOIN products p ON p.id = oi.product_id "
                    "WHERE oi.order_id = :oid AND p.id IS NULL"
                ),
                {"oid": order_id},
            ).scalar_one()
            print(f"  order {order_id}: {item_count} items, {dangling} with a dangling product_id")
            if dangling:
                ok = False
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="Print the table plan and source row counts; write nothing.")
    parser.add_argument("--verify-only", action="store_true", help="Skip copying; just compare row counts + FK spot-checks against an already-migrated target.")
    args = parser.parse_args()

    source_engine = create_engine(settings.source_url, future=True)
    target_engine = create_engine(settings.target_url, future=True, fast_executemany=True)

    print(f"Source (Postgres): {source_engine.url.render_as_string(hide_password=True)}")
    print(f"Target (Azure SQL): {target_engine.url.render_as_string(hide_password=True)}")

    tables = _migration_order(source_engine)

    if args.dry_run:
        print("\nDry run - table plan (FK-dependency order):")
        for table in tables:
            count = _row_count(source_engine, table.name)
            identity = _identity_column(table)
            print(f"  {table.name:35s} {count:>8} rows  identity_col={identity}")
        return 0

    if args.verify_only:
        ok = _verify(source_engine, target_engine, tables)
        print("\nVerification PASSED" if ok else "\nVerification FAILED - see MISMATCH/dangling rows above")
        return 0 if ok else 1

    _ensure_target_schema(target_engine)

    print("\nCopying tables (FK-dependency order):")
    for table in tables:
        _copy_table(source_engine, target_engine, table)

    ok = _verify(source_engine, target_engine, tables)
    print("\nMigration + verification PASSED" if ok else "\nMigration finished but verification FAILED - see above")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
