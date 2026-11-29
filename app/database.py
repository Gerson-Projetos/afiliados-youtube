from __future__ import annotations

import logging
from collections.abc import Generator
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Base declarative class for all SQLAlchemy ORM models."""


def _ensure_sqlite_directory(database_url: str) -> None:
    """Create parent directory for file-backed SQLite databases if missing."""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        return
    raw_path = database_url[len(prefix) :]
    if not raw_path or raw_path == ":memory:" or raw_path.startswith("file:"):
        return
    db_path = Path(raw_path)
    if db_path.parent and str(db_path.parent) not in ("", "."):
        db_path.parent.mkdir(parents=True, exist_ok=True)


def _configure_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    """Enable SQLite WAL mode and production-safe concurrency settings."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA temp_store=MEMORY;")
    finally:
        cursor.close()


def create_db_engine(database_url: str | None = None) -> Engine:
    """Build SQLAlchemy Engine with SQLite WAL hooks when using SQLite."""
    url = database_url or get_settings().database_url
    is_sqlite = url.startswith("sqlite")
    if is_sqlite:
        _ensure_sqlite_directory(url)

    connect_args: dict[str, Any] = {"check_same_thread": False} if is_sqlite else {}
    db_engine = create_engine(
        url,
        connect_args=connect_args,
        pool_pre_ping=True,
        future=True,
    )

    if is_sqlite:
        event.listen(db_engine, "connect", _configure_sqlite_pragmas)

    return db_engine


engine: Engine = create_db_engine()
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
    class_=Session,
)


def init_db(target_engine: Engine | None = None) -> None:
    """Create all database tables and verify WAL mode on SQLite."""
    # Ensure ORM models are imported and registered on Base.metadata
    import app.models  # noqa: F401

    active_engine = target_engine or engine
    Base.metadata.create_all(bind=active_engine)

    if str(active_engine.url).startswith("sqlite"):
        with active_engine.connect() as conn:
            cols = [
                row[1]
                for row in conn.execute(text("PRAGMA table_info(offers);")).fetchall()
            ]
            if cols and "copy_text" not in cols:
                conn.execute(text("ALTER TABLE offers ADD COLUMN copy_text TEXT;"))
                conn.commit()
            mode = conn.execute(text("PRAGMA journal_mode;")).scalar()
            logger.info(
                "SQLite database initialized",
                extra={"journal_mode": mode, "url": str(active_engine.url)},
            )


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency providing a scoped SQLAlchemy session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def check_database_health(db: Session) -> dict[str, Any]:
    """Verify database responsiveness and inspect SQLite journal mode."""
    db.execute(text("SELECT 1"))
    journal_mode: str | None = None
    bind = db.get_bind()
    if bind is not None and str(bind.url).startswith("sqlite"):
        journal_mode = db.execute(text("PRAGMA journal_mode;")).scalar()
    return {
        "ok": True,
        "journal_mode": journal_mode,
    }
