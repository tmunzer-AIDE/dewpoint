# SPDX-License-Identifier: Apache-2.0
"""The dispatcher's periodic tasks (`periodic`): the retention sweep and the audit anchor, each run at its start and
every period, as the dispatcher's role. One that fails is logged and tried again a period later; a stop request ends
each once its run in hand has ended, and one that outlasts its grace is cut."""

import asyncio
import base64
import json
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from dewpoint.apps import stopping
from dewpoint.apps.dispatcher import periodic
from dewpoint.core.audit.service import record
from dewpoint.core.config import Settings
from dewpoint.core.db import tenant_scope
from tests.core.retention.support import OLD, TREE_ROWS, count, tenant, tree


def settings(**extra: object) -> Settings:
    return Settings(database_url="postgresql+asyncpg://u:p@localhost/x", kek_b64="A" * 43 + "=",
                    public_origin="https://dewpoint.test", _env_file=None, **extra)  # type: ignore[arg-type]  # fmt: skip


async def test_a_failed_run_is_logged_by_type_and_the_next_one_tried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    requested = asyncio.Event()

    async def work() -> None:
        calls.append("run")
        if len(calls) == 1:
            raise ConnectionError("the database went away: postgresql://secret")

    async def pause(asked: asyncio.Event, seconds: float) -> None:
        calls.append(f"wait {seconds:g}")
        if calls.count("run") == 2:
            asked.set()

    monkeypatch.setattr(stopping, "pause", pause)
    with capture_logs() as logged:
        await periodic.every("retention", 90, work, requested)
    assert calls == ["run", "wait 90", "run", "wait 90"]
    assert logged == [
        {"event": "retention_failed", "error": "ConnectionError", "log_level": "error"},
        {"event": "retention_stopped", "log_level": "info"},
    ]


async def test_a_stop_during_a_run_lets_it_end_and_begins_no_other() -> None:
    """The real wait, an hour long, ends at once: the test is bounded, never timed."""
    requested = asyncio.Event()
    calls: list[str] = []

    async def work() -> None:
        calls.append("began")
        requested.set()
        await asyncio.sleep(0)
        calls.append("ended")

    await asyncio.wait_for(periodic.every("audit_anchor", 3600, work, requested), 10)
    assert calls == ["began", "ended"]


async def test_a_stop_during_the_wait_ends_it_at_once() -> None:
    requested = asyncio.Event()
    calls: list[str] = []

    async def work() -> None:
        calls.append("run")

    running = asyncio.ensure_future(periodic.every("retention", 3600, work, requested))
    for _ in range(100):  # the loop's turns, until it waits
        if calls:
            break
        await asyncio.sleep(0)
    requested.set()
    await asyncio.wait_for(running, 10)  # not the hour its wait was
    assert calls == ["run"]


async def test_a_run_that_outlasts_its_grace_is_cut_and_still_logs_its_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(periodic, "GRACE", 0.01)
    requested, began = asyncio.Event(), asyncio.Event()

    async def stuck() -> None:
        began.set()
        await asyncio.Event().wait()

    with capture_logs() as logged:
        tasks = [asyncio.create_task(periodic.every("retention", 3600, stuck, requested))]
        await asyncio.wait_for(began.wait(), 10)
        requested.set()
        await asyncio.wait_for(periodic.stop(tasks, requested), 10)
    assert tasks[0].cancelled()
    assert [entry["event"] for entry in logged] == ["retention_stopped"]


async def test_a_dispatcher_that_ends_without_a_stop_request_cancels_them_at_once() -> None:
    """Its admission worker failed, say: nothing waits on a period an hour long, nor on the grace."""
    requested = asyncio.Event()

    async def work() -> None:
        return None

    tasks = [asyncio.create_task(periodic.every("retention", 3600, work, requested))]
    await asyncio.sleep(0)
    await asyncio.wait_for(periodic.stop(tasks, requested), 1)
    assert tasks[0].cancelled()


async def _until(done, what: str) -> None:  # type: ignore[no-untyped-def]
    for _ in range(400):
        if await done():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{what} never happened")


async def test_the_dispatchers_role_sweeps_and_anchors(
    owner_sessionmaker, api_sessionmaker, dispatch_sessionmaker, tmp_path: Path
) -> None:
    """Both tasks against the database, as `dewpoint_engine`: what passed its cutoff is deleted, and the audit chain's
    head is signed to the anchors' file and recorded."""
    ctx = await tenant(owner_sessionmaker)
    old = await tree(owner_sessionmaker, ctx, OLD)
    async with api_sessionmaker() as s, s.begin():
        scope = uuid.uuid4()
        await tenant_scope(s, scope)
        await record(s, tenant_id=scope, actor_id=None, action="member.add")
    anchors = tmp_path / "anchors.jsonl"
    key = base64.b64encode(os.urandom(32)).decode()
    requested = asyncio.Event()
    with capture_logs() as logged:
        tasks = periodic.start(dispatch_sessionmaker, settings(audit_signing_key_b64=key,
                                                                audit_anchor_path=str(anchors)), requested)  # fmt: skip

        async def done() -> bool:
            swept = await count(owner_sessionmaker, "select count(*) from retention_sweeps where succeeded")
            anchored = await count(owner_sessionmaker, "select count(*) from audit_anchors where scope = :s",
                                   s=str(scope))  # fmt: skip
            return bool(swept and anchored)

        await _until(done, "the sweep and the anchor")
        requested.set()
        await asyncio.wait_for(periodic.stop(tasks, requested), 10)
    assert await count(owner_sessionmaker, TREE_ROWS, r=old["root"]) == 0
    assert str(scope) in {json.loads(line)["scope"] for line in anchors.read_text().splitlines()}
    events = [entry["event"] for entry in logged if entry["event"].endswith(("_stopped", "_failed"))]
    assert sorted(events) == ["audit_anchor_stopped", "retention_stopped"]
    assert not any(t.cancelled() for t in tasks)


async def test_an_anchor_without_its_settings_fails_each_period_and_the_sweep_goes_on(
    owner_sessionmaker, dispatch_sessionmaker
) -> None:
    requested = asyncio.Event()
    with capture_logs() as logged:
        tasks = periodic.start(dispatch_sessionmaker, settings(), requested)

        async def swept() -> bool:
            return bool(await count(owner_sessionmaker, "select count(*) from retention_sweeps where succeeded"))

        await _until(swept, "the sweep")
        requested.set()
        await asyncio.wait_for(periodic.stop(tasks, requested), 10)
    assert {"event": "audit_anchor_failed", "error": "AnchorSettingsError", "log_level": "error"} in logged


async def test_the_engine_role_reads_every_scopes_chain_and_writes_only_anchors(dispatch_sessionmaker) -> None:
    """What anchoring and its freshness check need, and no more: the audit log read whole, anchors read and added,
    neither ever changed."""
    async with dispatch_sessionmaker() as s:
        for table, privilege, held in (
            ("audit_log", "SELECT", True), ("audit_log", "INSERT", False), ("audit_log", "UPDATE", False),
            ("audit_log", "DELETE", False), ("audit_anchors", "SELECT", True), ("audit_anchors", "INSERT", True),
            ("audit_anchors", "UPDATE", False), ("audit_anchors", "DELETE", False),
        ):  # fmt: skip
            has = (await s.execute(text("select has_table_privilege(current_user, :t, :p)"),
                                   {"t": table, "p": privilege})).scalar_one()  # fmt: skip
            assert has is held, (table, privilege)
