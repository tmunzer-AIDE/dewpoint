# SPDX-License-Identifier: Apache-2.0
import asyncio
from typing import Any

from sqlalchemy import text


async def until_someone_waits_for_a_lock(owner_sessionmaker: Any) -> None:
    """Until a transaction waits for an advisory lock (a workflow's admission lock, say)."""
    for _ in range(200):
        async with owner_sessionmaker() as s:
            waiting = (
                await s.execute(text("select count(*) from pg_locks where locktype = 'advisory' and not granted"))
            ).scalar_one()
        if waiting:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("nobody is waiting for a lock")
