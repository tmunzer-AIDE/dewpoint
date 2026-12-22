# SPDX-License-Identifier: Apache-2.0
"""The deployment's record: its Temporal namespace, recorded once, never changes, and a process configured for another
namespace doesn't start."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dewpoint.core.platform.service import (
    EnvironmentMismatchError,
    EnvironmentNotRecordedError,
    check_namespace,
    record_namespace,
    recorded,
)


async def test_a_namespace_is_recorded_once_and_the_same_value_again_changes_nothing(
    owner_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with owner_sessionmaker() as s, s.begin():
        assert await recorded(s) is None
        row = await record_namespace(s, namespace="dewpoint-dev")
        assert row.temporal_namespace == "dewpoint-dev"
    async with owner_sessionmaker() as s, s.begin():
        again = await record_namespace(s, namespace="dewpoint-dev")
        assert again.temporal_namespace == "dewpoint-dev"


async def test_a_recorded_namespace_never_changes(owner_sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with owner_sessionmaker() as s, s.begin():
        await record_namespace(s, namespace="dewpoint-dev")
    with pytest.raises(EnvironmentMismatchError, match="It can't change"):
        async with owner_sessionmaker() as s, s.begin():
            await record_namespace(s, namespace="other")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE platform_settings SET temporal_namespace = 'other'",
        "DELETE FROM platform_settings",
    ],
)
async def test_the_database_refuses_to_change_or_remove_the_record(
    owner_sessionmaker: async_sessionmaker[AsyncSession], statement: str
) -> None:
    """Even the table's owner, bypassing the service: a trigger enforces it."""
    async with owner_sessionmaker() as s, s.begin():
        await record_namespace(s, namespace="dewpoint-dev")
    with pytest.raises(DBAPIError, match="recorded once|never removed"):
        async with owner_sessionmaker() as s, s.begin():
            await s.execute(text(statement))


async def test_an_empty_namespace_is_refused(owner_sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with owner_sessionmaker() as s, s.begin():
        with pytest.raises(ValueError, match="can't be empty"):
            await record_namespace(s, namespace="")


async def test_a_process_starts_only_with_the_recorded_namespace(
    owner_sessionmaker: async_sessionmaker[AsyncSession], worker_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    async with worker_sessionmaker() as s:
        with pytest.raises(EnvironmentNotRecordedError, match="platform init-environment"):
            await check_namespace(s, "default")
    async with owner_sessionmaker() as s, s.begin():
        await record_namespace(s, namespace="default")
    async with worker_sessionmaker() as s:
        assert (await check_namespace(s, "default")).temporal_namespace == "default"
        with pytest.raises(EnvironmentMismatchError, match="configured for `other`"):
            await check_namespace(s, "other")


async def test_the_application_roles_read_the_record_and_never_write_it(
    owner_sessionmaker: async_sessionmaker[AsyncSession],
    api_sessionmaker: async_sessionmaker[AsyncSession],
    dispatch_sessionmaker: async_sessionmaker[AsyncSession],
    worker_sessionmaker: async_sessionmaker[AsyncSession],
    admin_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with owner_sessionmaker() as s, s.begin():
        await record_namespace(s, namespace="default")
    for sessionmaker in (api_sessionmaker, dispatch_sessionmaker, worker_sessionmaker, admin_sessionmaker):
        async with sessionmaker() as s:
            assert (await recorded(s)) is not None
        with pytest.raises(DBAPIError, match="permission denied"):
            async with sessionmaker() as s, s.begin():
                await s.execute(text("UPDATE platform_settings SET temporal_namespace = 'other'"))
