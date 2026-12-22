# SPDX-License-Identifier: Apache-2.0
"""The dispatcher's periodic tasks, beside its cycles: the retention sweep, which deletes every tenant's data past its
retention, and the audit anchor, which signs the audit chain's heads to the anchors' file. Each runs when the
dispatcher starts, then once every period. One that fails is logged (its error's type only) and tried again a period
later: it never stops the dispatcher. A stop request ends each once its run in hand has ended; a run that outlasts
`GRACE` is cut, and the next dispatcher resumes the sweep or writes the anchor again."""

import asyncio
import base64
from collections.abc import Awaitable, Callable
from pathlib import Path

import structlog
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dewpoint.apps import stopping
from dewpoint.core.audit.anchor import FileAnchorSink, anchor_all
from dewpoint.core.config import Settings
from dewpoint.core.retention.sweep import sweep

log = structlog.get_logger("dewpoint.dispatcher")
GRACE = 5.0  # seconds a run in hand gets once the dispatcher's cycles have stopped


class AnchorSettingsError(Exception):
    """The anchor's signing key or its file's path isn't set."""


def anchor_sink(settings: Settings) -> FileAnchorSink:
    """The anchors' file and the key that signs it, from the settings."""
    raw, path = settings.audit_signing_key_b64, settings.audit_anchor_path
    if not raw:
        raise AnchorSettingsError("DEWPOINT_AUDIT_SIGNING_KEY_B64 is not set")
    if not path:
        raise AnchorSettingsError("DEWPOINT_AUDIT_ANCHOR_PATH is not set")
    return FileAnchorSink(Path(path), Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw)))


async def anchor_once(sessionmaker: async_sessionmaker[AsyncSession], settings: Settings) -> int:
    """Every scope's head not anchored yet, signed and recorded: how many."""
    sink = anchor_sink(settings)
    async with sessionmaker() as s, s.begin():
        return await anchor_all(s, sink)


async def every(name: str, seconds: float, work: Callable[[], Awaitable[object]], requested: asyncio.Event) -> None:
    """`work()` now and every `seconds`, until a stop is requested; its end logged as `<name>_stopped`, also when it
    is cancelled."""
    try:
        while not requested.is_set():
            try:
                await work()
            except Exception as e:
                log.error(f"{name}_failed", error=type(e).__name__)
            await stopping.pause(requested, seconds)
    finally:
        log.info(f"{name}_stopped")


def start(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, requested: asyncio.Event
) -> list[asyncio.Task[None]]:
    """The retention sweep and the audit anchor, each a task of its own."""

    async def swept() -> None:
        await sweep(sessionmaker, batch=settings.retention_batch)

    async def anchored() -> None:
        log.info("audit_anchored", heads=await anchor_once(sessionmaker, settings))

    return [
        asyncio.create_task(every("retention", settings.retention_interval_s, swept, requested)),
        asyncio.create_task(every("audit_anchor", settings.audit_anchor_interval_s, anchored, requested)),
    ]


async def stop(tasks: list[asyncio.Task[None]], requested: asyncio.Event) -> None:
    """The tasks ended: after a stop request each gets `GRACE` to end its run in hand; one still running then, or any
    when the dispatcher ends without a request, is cancelled."""
    if tasks and requested.is_set():
        await asyncio.wait(tasks, timeout=GRACE)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
