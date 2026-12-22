# SPDX-License-Identifier: Apache-2.0
"""A deployment recorded as `production` in the database, for the SQL functions that still read that column (audit
pruning, the ingress functions, the namespace boundary) until the baseline migration drops it. The application no
longer writes or reads it."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def record_production(s: AsyncSession, namespace: str = "default") -> None:
    await s.execute(
        text("insert into platform_settings (id, environment, temporal_namespace) values (1, 'production', :ns)"),
        {"ns": namespace},
    )
