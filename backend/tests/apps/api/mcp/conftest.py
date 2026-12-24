# SPDX-License-Identifier: Apache-2.0
"""The fixtures of the MCP tests: the app running, and a token for an agent. Test modules outside this folder import
them."""

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from tests.apps.api.mcp.helpers import ALL
from tests.core.auth.test_oauth import connected, person

__all__ = ["person", "served", "signed_in"]


@pytest.fixture
async def served(app: Any) -> AsyncIterator[Any]:
    """The app with its lifespan entered, which the ASGI test transport skips. In one task of its own: what the
    lifespan holds must be left by the task that entered it, and a fixture's setup and teardown are two."""
    ready, done = asyncio.Event(), asyncio.Event()

    async def live() -> None:
        async with app.router.lifespan_context(app):
            ready.set()
            await done.wait()

    task = asyncio.create_task(live())
    waiting = asyncio.create_task(ready.wait())
    await asyncio.wait({task, waiting}, return_when=asyncio.FIRST_COMPLETED)
    if not ready.is_set():
        waiting.cancel()
        await task  # raises what kept it from starting
    yield app
    done.set()
    await task


@pytest.fixture
def signed_in(person, api_sessionmaker, api_settings) -> Callable[..., Any]:
    async def access(*scopes: str) -> str:
        return (await connected(api_sessionmaker, person, api_settings, scopes=scopes or ALL)).access

    return access
