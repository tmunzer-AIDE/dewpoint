# SPDX-License-Identifier: Apache-2.0
"""Loops within fixed caps, on Temporal. A loop takes at most 10,000 items (a CSV's row cap); what it collects is held
in the workflow until it ends, at most LOOP_OUTPUT_MAX, then claimed as one value when it passes the inline limit.
Nothing else moves a run's state out of the workflow: a state too large for a continued run's input ends the run,
`snapshot_too_large`. Counted in work units: events, and the bytes of each payload as Temporal holds it."""

import asyncio
import json
import os
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHandle, WorkflowHistory
from temporalio.testing import WorkflowEnvironment

from dewpoint.engine.graph.csv import MAX_ROWS, trigger_schema
from dewpoint.engine.handles import ClaimRef, resolve_value
from dewpoint.engine.runtime import scheduler, size
from dewpoint.engine.runtime.activities import CHECKPOINT_EVENTS, CLAIMS_SPILL, DRAIN_EVENTS, RunResult
from dewpoint.engine.runtime.ids import ITEM_CAP_MAX
from tests.apps.worker.harness import (
    RESULT_TIMEOUT_S,
    TENANT,
    MemoryStore,
    _payloads,
    decoded,
    run_id_of,
    start,
    start_version,
    workers,
)
from tests.engine.replay.record import executions
from tests.support.graphs import G, cel, ref

BLOB, ECHO, LOOP = "testkit.blob@1", "testkit.echo@1", "flow.loop@1"
CSV = {
    "columns": [
        {"header": "Site", "name": "site", "type": "string", "required": True},
        {"header": "Name", "name": "name", "type": "string", "required": True},
    ]
}


def graph(**outputs: Any) -> G:
    g = G()
    g.settings = {"input_schema": {"type": "object"}, "outputs": outputs}
    return g


async def finished(
    env: WorkflowEnvironment, store: MemoryStore, g: G, trigger: dict[str, Any] | None = None, **options: Any
) -> tuple[WorkflowHandle[Any, Any], RunResult]:
    async with workers(env.client, store):
        handle = await start(env.client, store, g, trigger or {}, **options)
        return handle, await asyncio.wait_for(handle.result(), RESULT_TIMEOUT_S)


async def read(store: MemoryStore, run_id: str, value: Any) -> Any:
    """`value` with its handles resolved, as the run may read them."""

    async def fetch(claim_id: str) -> Any:
        return await store.fetch(TENANT, run_id, claim_id)

    return await resolve_value(value, fetch)


def measured(histories: list[WorkflowHistory]) -> dict[str, int]:
    """What the run's executions cost Temporal: how many there were, their events, the longest history, the largest
    single payload, and the largest continued input (a snapshot with its envelope), each payload as it's stored."""
    out = {"executions": len(histories), "events": 0, "longest": 0, "payload": 0, "snapshot": 0, "continued": 0}
    for history in histories:
        out["events"] += len(history.events)
        out["longest"] = max(out["longest"], len(history.events))
        for event in history.events:
            weights = [len(p.data) for p in _payloads(event)]
            out["payload"] = max(out["payload"], *weights, 0)
            if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW:
                out["continued"] += 1
                out["snapshot"] = max(out["snapshot"], *weights, 0)
    return out


# As shipped, nothing in this loop needs to continue as new (each batch is its own execution, under 1,000 events), so
# that case only measures, by hand, as the probes do. Every suite run has the loop with the thresholds lowered: about
# 45,000 events in 200 executions, half a minute on the test server.
BY_HAND = pytest.mark.skipif(not os.environ.get("DEWPOINT_PROBE"), reason="a measurement, run by hand (DEWPOINT_PROBE)")


@pytest.mark.parametrize(
    ("count", "checkpoint", "drain"),
    [
        (MAX_ROWS, 300, 600),  # the run and its batches continue as new: the run's last continue holds 9,800 values
        pytest.param(MAX_ROWS, CHECKPOINT_EVENTS, DRAIN_EVENTS, marks=BY_HAND),
    ],
)
async def test_a_csv_loop_of_10_000_rows_completes_within_temporals_limits(
    own_env: WorkflowEnvironment, count: int, checkpoint: int, drain: int
) -> None:
    """The largest loop there is: a CSV's rows, ten at a time, each running a step and collecting 80 characters
    (86% of what a loop may hold, at 10,000 rows). Every payload, a continued run's input included, stays under the
    limits; the collected list ends as one claim. On a server of its own: among some 200 executions, one may close
    with an activity still scheduled, which would hold a shared server's clock."""
    assert MAX_ROWS == ITEM_CAP_MAX == 10_000
    store = MemoryStore()
    rows = [{"site": f"site-{i:05d}", "name": f"Building {i:05d}, north campus, level 3"} for i in range(count)]
    g = graph(items=ref("steps.l.output.items"), n=ref("steps.l.output.count"), failed=ref("steps.l.output.failures"))
    g.settings["csv"] = CSV
    g.node("l", LOOP, {"items": ref("trigger.rows"), "concurrency": 10, "collect": ref("steps.x.output.value")})
    g.node("x", BLOB, {"size": 80}).edge("l", "x", "body")
    run_id = str(uuid.uuid4())  # its trigger split as admission splits a CSV start's: the rows are one claim
    trigger = store.admit({"rows": rows, "row_count": len(rows)}, trigger_schema(g.settings), run_id)
    assert ClaimRef.of(trigger["rows"]) is not None
    async with workers(own_env.client, store):
        handle = await start_version(
            own_env.client, store.add(g), trigger, run_id=run_id, checkpoint_events=checkpoint, drain_events=drain
        )
        result = await asyncio.wait_for(handle.result(), 540)
    assert result.status == "succeeded", result.error
    assert (result.outputs["n"], result.outputs["failed"], result.iterations) == (count, [], count)
    assert ClaimRef.of(result.outputs["items"]) is not None  # one claim of the whole list
    collected = await read(store, run_id_of(handle), result.outputs["items"])
    assert collected == ["x" * 80] * count
    assert handle.first_execution_run_id is not None
    m = measured(await executions(own_env.client, handle.id, handle.first_execution_run_id))
    print(f"\n{count:,}-row loop, continuing past {checkpoint:,} events: {m}")
    assert (m["continued"] > 0) == (checkpoint < CHECKPOINT_EVENTS)  # lowered: its state crossed continue-as-new
    assert m["snapshot"] <= size.SNAPSHOT_BYTES and m["payload"] <= size.PAYLOAD_BYTES
    assert m["snapshot"] <= 1_048_576  # with room: what the loop collected (90 bytes a row) is most of it
    assert m["longest"] <= 2 * drain  # no execution's history comes near Temporal's 51,200 events


async def test_a_loop_that_collects_past_its_cap_fails_with_its_code(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap lowered to 20,000 bytes: 150 iterations collecting 300 characters each pass it in the first batch's
    return. The loop fails with the code, and its own `on_error` applies."""
    monkeypatch.setattr(scheduler, "LOOP_OUTPUT_MAX", 20_000)
    store = MemoryStore()
    g = graph(code=ref("steps.l.error.code", default="none"), message=ref("steps.l.error.message", default=""))
    g.node("l", LOOP, {"items": list(range(150)), "collect": ref("steps.b.output.value")}, on_error="continue")
    g.node("b", BLOB, {"size": 300}).edge("l", "b", "body")
    _, result = await finished(env, store, g)
    assert result.status == "succeeded", result.error
    assert result.outputs == {"code": scheduler.LOOP_OUTPUT_TOO_LARGE, "message": scheduler.OUTPUT_MESSAGE}


async def test_an_unhandled_loop_past_its_cap_fails_the_run_with_the_code(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inline loop, one iteration at a time: nothing else of its own is running when it passes the cap (the test
    server refuses the cancel of an activity that completes meanwhile, and the run would stall there)."""
    monkeypatch.setattr(scheduler, "LOOP_OUTPUT_MAX", 2_000)
    store = MemoryStore()
    g = graph()
    g.node("l", LOOP, {"items": list(range(20)), "collect": ref("steps.b.output.value")})
    g.node("b", BLOB, {"size": 300}).edge("l", "b", "body")
    handle, result = await finished(env, store, g)
    assert result.status == "failed" and result.error is not None
    assert (result.error["code"], result.error["message"]) == (
        scheduler.LOOP_OUTPUT_TOO_LARGE,
        scheduler.OUTPUT_MESSAGE,
    )
    run = store.runs[run_id_of(handle)]
    assert (run.status, run.error_code) == ("failed", scheduler.LOOP_OUTPUT_TOO_LARGE)


async def test_a_loops_lists_past_the_inline_limit_are_each_one_claim_read_back_whole(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every third iteration fails; the others collect 150 characters. Both lists pass the lowered inline limit: one
    `claims.spill` writes them, and the loop's output reads back, nulls where iterations failed."""
    monkeypatch.setattr(size, "INLINE_LIMIT", 1_000)
    store = MemoryStore()
    g = graph(out=ref("steps.l.output"))
    g.node("l", LOOP, {"items": list(range(40)), "collect": ref("steps.x.output.value"), "on_item_error": "continue",
                       "concurrency": 4})  # fmt: skip
    g.node("x", BLOB, {"size": 150}).node(
        "y", "testkit.slow_echo@1", {"seconds": 0, "value": 1, "fail": cel("index % 3 == 0")}
    )
    g.edge("l", "x", "body").edge("x", "y")
    handle, result = await finished(env, store, g)
    assert result.status == "succeeded", result.error
    out = result.outputs["out"]
    assert ClaimRef.of(out["items"]) is not None and ClaimRef.of(out["failures"]) is not None and out["count"] == 40
    got = await read(store, run_id_of(handle), out)
    failed = [i for i in range(40) if i % 3 == 0]
    assert got["items"] == [None if i in failed else "x" * 150 for i in range(40)]
    assert [f["index"] for f in got["failures"]] == failed
    spills = [
        e
        for e in (await handle.fetch_history()).events
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and e.activity_task_scheduled_event_attributes.activity_type.name == CLAIMS_SPILL
    ]
    assert len(spills) == 1
    assert sorted(len(c.value) for c in store.claims.values() if c.kind == "spill") == [len(failed), 40]


async def test_a_collected_list_too_large_for_one_payload_fails_the_loop(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the payload limit lowered under what a loop may hold (it's above it as shipped), the claim's command is
    never sent: the loop fails `payload_too_large`, and no workflow task is retried over it."""
    monkeypatch.setattr(size, "PAYLOAD_BYTES", 5_000)
    monkeypatch.setattr(size, "INLINE_LIMIT", 1_000)
    store = MemoryStore()
    g = graph(code=ref("steps.l.error.code", default="none"))
    g.node("l", LOOP, {"items": list(range(40)), "collect": ref("steps.x.output.value")}, on_error="continue")
    g.node("x", BLOB, {"size": 150}).edge("l", "x", "body")
    _, result = await finished(env, store, g)
    assert (result.status, result.outputs) == ("succeeded", {"code": size.PAYLOAD_TOO_LARGE})


async def test_a_run_whose_state_is_too_large_to_carry_on_ends_with_the_code(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Results that stay inline (each under the inline limit) and together pass a continued run's input, lowered
    here: when the run must continue as new (past `drain_events`), it ends `snapshot_too_large` instead, cleanly.
    Before it must, it doesn't try: the early continue (past `checkpoint_events`) is skipped while its state is
    large."""
    monkeypatch.setattr(size, "SNAPSHOT_BYTES", 30_000)
    monkeypatch.setattr(scheduler, "LIVE_BUDGET", 20_000)
    store = MemoryStore()
    g = graph()
    keys = [f"b{k}" for k in range(12)]
    for before, k in zip([None, *keys], keys, strict=False):
        g.node(k, BLOB, {"size": 4_000})
        if before is not None:
            g.edge(before, k)
    handle, result = await finished(env, store, g, checkpoint_events=20, drain_events=80)
    assert result.status == "failed" and result.error is not None
    assert (result.error["code"], result.error["message"]) == (size.SNAPSHOT_TOO_LARGE, size.RUN_SNAPSHOT_TOO_LARGE)
    events = (await handle.fetch_history()).events
    assert len(events) >= 80  # it ran on past the early checkpoint, until it had to continue
    assert not any(e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW for e in events)


async def test_a_continued_batch_carries_its_items_outer_scopes_and_variables_only_in_its_snapshot(
    env: WorkflowEnvironment,
) -> None:
    """Each value travels once: a continued `LoopBatch` drops `items`, `outer` and `variables` from its original
    input; its snapshot holds them, and it carries on."""
    store = MemoryStore()
    g = graph(items=ref("steps.l.output.items"))
    g.settings["vars_schema"] = {"type": "object", "properties": {"v": {"type": "string", "default": "var" * 50}}}
    g.node("a", BLOB, {"size": 300}).node("l", LOOP, {"items": list(range(150)), "collect": ref("item")})
    g.node("x", ECHO, {"value": ref("steps.a.output.value")}).edge("a", "l").edge("l", "x", "body")
    handle, result = await finished(env, store, g, checkpoint_events=150)
    assert (result.status, result.outputs) == ("succeeded", {"items": list(range(150))}), result.error
    continued = []
    for event in (await handle.fetch_history()).events:
        if event.event_type == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED:
            child = event.child_workflow_execution_started_event_attributes.workflow_execution
            history = await env.client.get_workflow_handle(child.workflow_id, run_id=child.run_id).fetch_history()
            for e in history.events:
                if e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW:
                    continued.append(json.loads(await decoded([SimpleNamespace(events=[e])])))
    assert continued  # the first batch continued as new
    for batch in continued:
        assert (batch["items"], batch["items_ref"], batch["outer"], batch["variables"]) == ([], None, [], {})
        assert batch["snapshot"] is not None
