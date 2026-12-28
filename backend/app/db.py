"""Database engine, session factory and dialect-aware tuning.

Supports both SQLite (aiosqlite) and Postgres (asyncpg) through URL normalization
at engine creation time. Dialect-specific configuration (PRAGMAs, pool sizing) is
gated by the URL helpers rather than by string prefix checks at each call site.
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.models.base import Base

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None

# --- URL helpers --------------------------------------------------------------------------

_PG_SCHEME_RE = re.compile(r"^postgres(?:ql)?(?:\+\w+)?://")


def is_sqlite_url(url: str) -> bool:
    return url.startswith("sqlite")


def is_postgres_url(url: str) -> bool:
    return bool(_PG_SCHEME_RE.match(url))


def normalize_async_database_url(url: str) -> str:
    """Normalize to the async driver: ``postgresql+asyncpg://`` or ``sqlite+aiosqlite://``."""
    if is_postgres_url(url):
        return _PG_SCHEME_RE.sub("postgresql+asyncpg://", url, count=1)
    if url.startswith("sqlite://") and "+aiosqlite" not in url:
        return url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    return url


def normalize_sync_database_url(url: str) -> str:
    """Normalize to the sync driver: ``postgresql+psycopg://`` or plain ``sqlite://``."""
    if is_postgres_url(url):
        return _PG_SCHEME_RE.sub("postgresql+psycopg://", url, count=1)
    if "+aiosqlite" in url:
        return url.replace("sqlite+aiosqlite://", "sqlite://", 1)
    return url


def describe_database(url: str | None = None) -> str:
    """Human-readable engine description with the password redacted."""
    if url is None:
        url = get_settings().database_url
    scheme, _, rest = url.partition("://")
    scheme = re.sub(r"\+\w+", "", scheme)
    if "@" in rest:
        rest = rest.rsplit("@", 1)[-1]
    return f"{scheme} -> {rest}"


# --- Engine & session ---------------------------------------------------------------------


def _tune_sqlite(dbapi_connection: Any, _record: Any) -> None:
    """WAL plus a busy timeout is what makes a single-file DB safe for concurrent readers
    while the queue worker writes. `foreign_keys` is off by default in SQLite and every
    ON DELETE CASCADE in the schema depends on it."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=10000")
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.close()


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        url = normalize_async_database_url(settings.database_url)
        sqlite = is_sqlite_url(url)

        kwargs: dict[str, Any] = dict(echo=False, future=True, pool_pre_ping=True)
        if sqlite:
            kwargs["connect_args"] = {"timeout": 30}
        else:
            kwargs["pool_size"] = 10
            kwargs["max_overflow"] = 20

        _engine = create_async_engine(url, **kwargs)
        if sqlite:
            event.listens_for(_engine.sync_engine, "connect")(_tune_sqlite)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            bind=get_engine(),
            expire_on_commit=False,
            autoflush=False,
        )
    return _sessionmaker


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency. Commits on success, rolls back on error."""
    async with get_sessionmaker()() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def create_all() -> None:
    """Used by tests and first boot; Alembic owns schema changes in production."""
    async with get_engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None
