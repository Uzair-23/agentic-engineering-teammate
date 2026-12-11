from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from pydantic import PostgresDsn, TypeAdapter
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

import app.models  # noqa: F401 - registers all ORM tables on Base.metadata
from alembic import context
from app.core.config import load_settings
from app.db.base import Base

_POSTGRES_DSN_ADAPTER = TypeAdapter(PostgresDsn)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _get_database_url() -> str:
    raw_url = os.environ.get("DATABASE_URL")
    if raw_url:
        database_url = str(_POSTGRES_DSN_ADAPTER.validate_python(raw_url))
    else:
        database_url = str(load_settings().DATABASE_URL)

    if not database_url.startswith("postgresql+asyncpg://"):
        raise ValueError("DATABASE_URL must use the 'postgresql+asyncpg://' scheme")
    return database_url


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    context.configure(
        url=_get_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        compare_server_default=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode using an async engine."""
    connectable = create_async_engine(
        _get_database_url(),
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Entry point for online migrations."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
