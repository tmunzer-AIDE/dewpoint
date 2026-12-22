# SPDX-License-Identifier: Apache-2.0
"""Alembic's environment: the one revision (`versions/0001_baseline.py`) applied to DEWPOINT_DATABASE_URL, as the
database's owner."""

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from dewpoint.core.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)
target_metadata = Base.metadata
config.set_main_option("sqlalchemy.url", os.environ["DEWPOINT_DATABASE_URL"])


def run_migrations_offline() -> None:
    """The baseline runs on a connection only: it sends a file of many statements through the driver."""
    raise SystemExit("offline SQL isn't supported: run the migration against a database")


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}), prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
