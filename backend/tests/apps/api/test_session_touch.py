# SPDX-License-Identifier: Apache-2.0
"""When a session was last seen: written at most once a minute, and never by a transaction that holds anything else."""

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from tests.apps.api.helpers import session_client
from tests.core.auth.test_oauth import rows, run, waiting


async def seen_ago(owner: Any, seconds: int) -> None:
    await run(owner, "update sessions set last_seen_at = now() - make_interval(secs => :n)", n=seconds)


async def age(owner: Any) -> float:
    ((seconds,),) = await rows(owner, "select extract(epoch from now() - last_seen_at) from sessions")
    return float(seconds)


async def test_a_waiting_request_leaves_its_session_to_others(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    await seen_ago(owner_sessionmaker, 90)
    async with c:
        async with owner_sessionmaker() as s, s.begin():
            await s.execute(text("select 1 from tenants where id = :t for update"), {"t": tid})
            asked = asyncio.create_task(c.patch(f"/api/v1/t/{tid}", json={"require_passkey": False}))
            await waiting(owner_sessionmaker, 1)
            async with owner_sessionmaker() as other, other.begin():
                await other.execute(text("set local lock_timeout = '1s'"))
                await other.execute(text("select 1 from sessions for update"))
                await other.execute(text("update sessions set revoked_at = now()"))
        assert (await asked).status_code == 200
    assert await age(owner_sessionmaker) < 60


@pytest.mark.parametrize(("ago", "touched"), [(40, False), (90, True)])
async def test_a_session_is_touched_when_last_seen_over_a_minute_ago(
    ago, touched, app, owner_sessionmaker, api_settings
) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "viewer")
    await seen_ago(owner_sessionmaker, ago)
    async with c:
        assert (await c.get(f"/api/v1/t/{tid}")).status_code == 200
    assert (await age(owner_sessionmaker) < 30) is touched


async def test_a_request_that_raises_touches_its_session_too(app, owner_sessionmaker, api_settings) -> None:
    c, _ = await session_client(app, owner_sessionmaker, api_settings, "viewer")
    async with c:
        await seen_ago(owner_sessionmaker, 90)
        assert (await c.get(f"/api/v1/t/{uuid.uuid4()}")).status_code == 404  # raises, committing nothing
        assert await age(owner_sessionmaker) < 30


async def test_a_request_that_commits_then_raises_touches_its_session_too(
    app, owner_sessionmaker, api_settings
) -> None:
    c, _ = await session_client(app, owner_sessionmaker, api_settings, "viewer")
    async with c:
        await seen_ago(owner_sessionmaker, 90)
        wrong = await c.post("/api/v1/auth/mfa/totp/reauth", json={"code": "000000"})
        assert wrong.status_code == 401
        assert (await rows(owner_sessionmaker, "select failures from auth_throttle where kind = 'mfa_user'"))[0][0] == 1
        assert await age(owner_sessionmaker) < 30


async def test_an_idle_or_expired_session_is_refused_and_not_touched(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "viewer")
    idle = api_settings.session_idle_minutes * 60 + 5
    async with c:
        await seen_ago(owner_sessionmaker, idle)
        assert (await c.get(f"/api/v1/t/{tid}")).status_code == 401
        assert await age(owner_sessionmaker) >= idle
        await seen_ago(owner_sessionmaker, 90)
        await run(owner_sessionmaker, "update sessions set expires_at = now()")
        assert (await c.get(f"/api/v1/t/{tid}")).status_code == 401
        assert await age(owner_sessionmaker) >= 90


@pytest.mark.parametrize("error", [OSError, RuntimeError])
async def test_a_touch_that_fails_doesnt_fail_an_answered_request(
    error, app, owner_sessionmaker, api_settings, monkeypatch
) -> None:
    async def fails(*_: Any) -> None:
        raise error

    monkeypatch.setattr("dewpoint.core.http.touch_session", fails)
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    await seen_ago(owner_sessionmaker, 90)
    async with c:
        assert (await c.patch(f"/api/v1/t/{tid}", json={"name": "New"})).status_code == 200
        assert (await c.get(f"/api/v1/t/{uuid.uuid4()}")).status_code == 404
    assert await rows(owner_sessionmaker, "select name from tenants") == [("New",)]
