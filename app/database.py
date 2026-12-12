from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

from app.config import settings

engine = create_engine(
    settings.database_url,
    future=True,
    pool_pre_ping=True,
    # Batches pyodbc executemany() calls into fewer network round-trips -
    # matters for mk-scraper's batched upserts and the one-off Postgres ->
    # Azure SQL data migration script, both of which insert in bulk.
    fast_executemany=True,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
