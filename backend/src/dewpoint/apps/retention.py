# SPDX-License-Identifier: Apache-2.0
"""`dewpoint retention`: its own process, as `dewpoint_retention_login`, the only login that deletes retained data. It
sweeps every tenant every interval; a sweep that fails is logged (its error's type only) and the next one tried. It
never decrypts anything and never calls Temporal, so its settings, from its environment only, hold no key."""

import asyncio

import structlog
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from dewpoint.apps.stopping import pause
from dewpoint.core.db import make_engine, make_sessionmaker
from dewpoint.core.retention.sweep import BATCH, Sweep
from dewpoint.core.retention.sweep import sweep as sweep_all

log = structlog.get_logger("dewpoint.retention")


class RetentionSettings(BaseSettings):
    # The environment only, never a `.env` file: a shared one may hold the key-encryption key.
    model_config = SettingsConfigDict(env_prefix="DEWPOINT_", env_file=None, extra="ignore", hide_input_in_errors=True)

    database_url: str  # the retention login's
    # Many sweeps within a day: a failed one is retried an interval later.
    retention_interval_s: float = Field(default=3600, ge=60, le=6 * 3600)
    retention_batch: int = Field(default=BATCH, ge=1, le=10_000)


async def run(
    settings: RetentionSettings, *, once: bool = False, stop_requested: asyncio.Event | None = None
) -> Sweep | None:
    """Sweeps every `retention_interval_s` until a stop is requested (`stop_requested`, set by SIGTERM or SIGINT:
    apps/stopping.py): the sweep in hand ends, and no other begins; one still running when Compose's grace ends is
    cut, and the next process resumes it. With `once`, one sweep, which it returns (None when another process is
    sweeping; its failure raised)."""
    requested = stop_requested if stop_requested is not None else asyncio.Event()
    engine = make_engine(settings.database_url)
    try:
        sessionmaker = make_sessionmaker(engine)
        if once:
            return await sweep_all(sessionmaker, batch=settings.retention_batch)
        while not requested.is_set():
            try:
                await sweep_all(sessionmaker, batch=settings.retention_batch)
            except Exception as e:  # the database unreachable, say: the next interval tries again
                log.error("retention_sweep_failed", error=type(e).__name__)
            await pause(requested, settings.retention_interval_s)
    finally:
        await engine.dispose()
    log.info("retention_stopped")
    return None
