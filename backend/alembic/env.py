"""Alembic environment.

Runs in async mode against the same URL the application uses. ``render_as_batch`` is
enabled for SQLite only — it cannot ALTER a column in place, so migrations go through
Alembic's table-rebuild path. Postgres handles ALTER natively and batch mode is not needed.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context
from app import models  # noqa: F401  imported for its side effect: registers every mapper
from app.config import get_settings
from app.db import is_sqlite_url, normalize_async_database_url, normalize_sync_database_url
from app.models import Base

config = context.config

# `fileConfig` reconfigures the root logger and disables existing ones, which would silence
# uvicorn when the app runs migrations from its lifespan. The lifespan sets this attribute to
# False; a bare `alembic` invocation leaves it unset and gets the ini's logging.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def database_url() -> str:
    return config.get_main_option("sqlalchemy.url") or get_settings().database_url


def run_migrations_offline() -> None:
    url = normalize_sync_database_url(database_url())
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=is_sqlite_url(url),
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    url = str(connection.engine.url)
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=is_sqlite_url(url),
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    url = normalize_async_database_url(database_url())
    engine = create_async_engine(url, poolclass=pool.NullPool, future=True)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
