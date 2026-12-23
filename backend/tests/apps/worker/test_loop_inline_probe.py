# SPDX-License-Identifier: Apache-2.0
"""What `LoopBatch` buys, measured by hand (DEWPOINT_PROBE): each loop shape runs twice, as shipped (a loop over more
than 100 items runs in child workflows of 100) and with every iteration inline in the execution that holds the loop,
which then continues as new carrying its state. Counted in work units: events, executions, continues, the longest
history in events and in bytes, the largest continued input and the largest payload, each as Temporal stores it.

    DEWPOINT_PROBE=1 uv run pytest tests/apps/worker/test_loop_inline_probe.py -n 5 -s

About 5 minutes, five at a time. The wall-time cases alone, one at a time (`-k wall`, no `-n`): 4 minutes. Each case
prints one JSON line, and appends it to the file `DEWPOINT_PROBE_OUT` names, when it's set.

What it found: inline, every shape stays far under Temporal's history limits, and a single loop is faster; but the
loop's collected list and its open iterations' results then travel in one continued input, and `results_2000x40k`
fails `snapshot_too_large` where it succeeds with batches (the assertions on a run's status are loose for that)."""

import asyncio
import json
import os
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowFailureError, WorkflowHandle, WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, WorkflowRunner

from dewpoint.engine.graph.csv import trigger_schema
from dewpoint.engine.runtime import nodes, scheduler, size
from dewpoint.engine.runtime import workflow as run_workflow
from dewpoint.engine.runtime.activities import RunResult
from tests.apps.worker.harness import MemoryStore, _payloads, run_id_of, start_version, workers
from tests.engine.replay.record import executions
from tests.support.graphs import G, cel, ref

if not os.environ.get("DEWPOINT_PROBE"):
    pytest.skip("a measurement, run by hand (DEWPOINT_PROBE)", allow_module_level=True)

BLOB, ECHO, SLOW, LOOP, DELAY = "testkit.blob@1", "testkit.echo@1", "testkit.slow_echo@1", "flow.loop@1", "flow.delay@1"
CSV = {"columns": [{"header": "Site", "name": "site", "type": "string", "required": True}]}
WARN_EVENTS, HARD_EVENTS = 10_240, 51_200  # Temporal's history limits: it warns, then terminates the execution
WARN_BYTES, HARD_BYTES = 10 * 1024 * 1024, 50 * 1024 * 1024
ACTIVITY_OPEN = EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
ACTIVITY_CLOSED = (
    EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
    EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED,
    EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT,
    EventType.EVENT_TYPE_ACTIVITY_TASK_CANCELED,
)


def measured(histories: list[WorkflowHistory]) -> dict[str, Any]:
    """The run's executions as Temporal holds them, the run's own (`RunGraph`) apart from its batches' (`LoopBatch`):
    how many, how many ended by continuing, their events, the longest history (events, bytes), the largest payload
    and the largest continued input, and the most activities one execution had outstanding at once."""
    out: dict[str, Any] = {"events": 0, "bytes": 0, "longest": 0, "largest": 0, "payload": 0, "continued_input": 0}
    kinds: dict[str, dict[str, int]] = {}
    for history in histories:
        kind = history.events[0].workflow_execution_started_event_attributes.workflow_type.name
        k = kinds.setdefault(kind, {"executions": 0, "continues": 0, "longest": 0, "largest": 0, "in_flight": 0})
        weight = sum(e.ByteSize() for e in history.events)
        k["executions"] += 1
        k["longest"], k["largest"] = max(k["longest"], len(history.events)), max(k["largest"], weight)
        out["events"] += len(history.events)
        out["bytes"] += weight
        out["longest"], out["largest"] = max(out["longest"], len(history.events)), max(out["largest"], weight)
        outstanding = 0
        for event in history.events:
            if event.event_type == ACTIVITY_OPEN:
                outstanding += 1
                k["in_flight"] = max(k["in_flight"], outstanding)
            elif event.event_type in ACTIVITY_CLOSED:
                outstanding -= 1
            weights = [len(p.data) for p in _payloads(event)]
            out["payload"] = max(out["payload"], *weights, 0)
            if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW:
                k["continues"] += 1
                out["continued_input"] = max(out["continued_input"], *weights, 0)
    return {**out, "executions": len(histories), "kinds": kinds}


def graph(**outputs: Any) -> G:
    g = G()
    g.settings = {"input_schema": {"type": "object"}, "outputs": outputs}
    return g


def body(g: G, steps: list[tuple[str, str, dict[str, Any]]]) -> G:
    """The loop `l`'s body: `steps` in a chain."""
    before = "l"
    for key, type_ref, config in steps:
        g.node(key, type_ref, config).edge(before, key, "body" if before == "l" else "out")
        before = key
    return g


def three(n: int, collect: int = 8, result: int = 8, **loop: Any) -> tuple[G, dict[str, Any]]:
    """`n` iterations ten at a time, three steps each: the first two return `result` characters, the last `collect`,
    which the loop collects."""
    g = graph(n=ref("steps.l.output.count"), failed=ref("steps.l.output.failures"))
    g.settings["csv"] = CSV
    g.node("l", LOOP, {"items": ref("trigger.rows"), "concurrency": 10, "collect": ref("steps.z.output.value"), **loop})
    body(g, [("x", BLOB, {"size": result}), ("y", BLOB, {"size": result}), ("z", BLOB, {"size": collect})])
    return g, {"rows": [{"site": f"site-{i:05d}"} for i in range(n)], "row_count": n}


def waiting(n: int, seconds: int = 60) -> tuple[G, dict[str, Any]]:
    """Each iteration sleeps between two steps: iterations stay open across a continue."""
    g = graph(n=ref("steps.l.output.count"), failed=ref("steps.l.output.failures"))
    g.settings["csv"] = CSV
    g.node("l", LOOP, {"items": ref("trigger.rows"), "concurrency": 10, "collect": ref("steps.z.output.value")})
    body(g, [("x", BLOB, {"size": 8}), ("d", DELAY, {"duration_s": seconds}), ("z", BLOB, {"size": 8})])
    return g, {"rows": [{"site": f"site-{i:05d}"} for i in range(n)], "row_count": n}


def failing(n: int) -> tuple[G, dict[str, Any]]:
    """Every third iteration fails at its second step; the loop carries on and lists the failures."""
    g = graph(n=ref("steps.l.output.count"), failed=ref("steps.l.output.failures"))
    g.settings["csv"] = CSV
    g.node("l", LOOP, {"items": ref("trigger.rows"), "concurrency": 10, "collect": ref("steps.z.output.value"),
                       "on_item_error": "continue"})  # fmt: skip
    slow = {"seconds": 0, "value": 1, "fail": cel("index % 3 == 0")}
    body(g, [("x", BLOB, {"size": 8}), ("y", SLOW, slow), ("z", BLOB, {"size": 8})])
    return g, {"rows": [{"site": f"site-{i:05d}"} for i in range(n)], "row_count": n}


def nested(outer: int, inner: int) -> tuple[G, dict[str, Any]]:
    """`outer` iterations ten at a time, each a loop of `inner` iterations ten at a time, three steps each."""
    g = graph(n=ref("steps.o.output.count"), failed=ref("steps.o.output.failures"))
    lists = {"outer": {"type": "array"}, "inner": {"type": "array"}}
    g.settings["input_schema"] = {"type": "object", "properties": lists, "required": ["outer", "inner"]}
    g.node("o", LOOP, {"items": ref("trigger.outer"), "concurrency": 10, "collect": ref("steps.l.output.count")})
    g.node("l", LOOP, {"items": ref("trigger.inner"), "concurrency": 10, "collect": ref("steps.z.output.value")})
    g.edge("o", "l", "body")
    body(g, [("x", BLOB, {"size": 8}), ("y", BLOB, {"size": 8}), ("z", BLOB, {"size": 8})])
    return g, {"outer": list(range(outer)), "inner": list(range(inner))}


# name -> (the graph and its trigger, the iterations the run uses, the failed iterations)
SHAPES: dict[str, tuple[Callable[[], tuple[G, dict[str, Any]]], int, int]] = {
    "base_1000": (lambda: three(1_000), 1_000, 0),
    "base_3000": (lambda: three(3_000), 3_000, 0),
    "base_10000": (lambda: three(10_000), 10_000, 0),
    # what the loop collects comes to 1,039,000 of the 1,048,576 bytes it may hold
    "fill_10000x94": (lambda: three(10_000, collect=94), 10_000, 0),
    "fill_250x4000": (lambda: three(250, collect=4_000, result=4_000), 250, 0),
    # the collected list near its cap, and the open iterations' results beside it in the same execution
    "results_2000x16k": (lambda: three(2_000, collect=480, result=16_000), 2_000, 0),
    "results_2000x30k": (lambda: three(2_000, collect=480, result=30_000), 2_000, 0),
    "results_2000x40k": (lambda: three(2_000, collect=480, result=40_000), 2_000, 0),
    "results_2000x60k_small": (lambda: three(2_000, collect=8, result=60_000), 2_000, 0),
    "nested_100x100": (lambda: nested(100, 100), 10_100, 0),
    "nested_20x500": (lambda: nested(20, 500), 10_020, 0),
    "nested_500x20": (lambda: nested(500, 20), 10_500, 0),
    "fail_10000": (lambda: failing(10_000), 10_000, 3_334),
}


def record(line: dict[str, Any]) -> None:
    print("\n" + json.dumps(line))
    out = os.environ.get("DEWPOINT_PROBE_OUT")
    if out:
        with open(out, "a") as f:
            f.write(json.dumps(line) + "\n")


async def ran(
    env: WorkflowEnvironment,
    g: G,
    trigger: dict[str, Any],
    *,
    within: float = 400,
    runner: WorkflowRunner | None = None,
) -> tuple[MemoryStore, WorkflowHandle[Any, RunResult], RunResult, float]:
    store = MemoryStore()
    run_id = str(uuid.uuid4())
    if "csv" in g.settings:  # split as admission splits a CSV start's: the rows are one claim
        trigger = store.admit(trigger, trigger_schema(g.settings), run_id)
    began = time.monotonic()
    async with workers(env.client, store, runner=runner):
        handle = await start_version(env.client, store.add(g), trigger, run_id=run_id)
        try:
            result = await asyncio.wait_for(handle.result(), float(os.environ.get("DEWPOINT_PROBE_WITHIN", within)))
        except TimeoutError:
            for history in await executions(env.client, handle.id, handle.first_execution_run_id or ""):
                tail = [EventType.Name(e.event_type)[11:] for e in history.events[-8:]]
                print(f"\n{history.workflow_id[-30:]} {len(history.events)} events, ending {tail}")
            raise
    return store, handle, result, time.monotonic() - began


@pytest.mark.parametrize("batches", [True, False], ids=["batches", "inline"])
@pytest.mark.parametrize("shape", list(SHAPES))
async def test_a_loop_shape_measured_with_and_without_batches(
    own_env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch, shape: str, batches: bool
) -> None:
    if not batches:
        monkeypatch.setattr(nodes, "INLINE_ITEMS", 1_000_000)  # every loop runs inline
    build, iterations, failed = SHAPES[shape]
    g, trigger = build()
    store, handle, result, seconds = await ran(own_env, g, trigger)
    assert handle.first_execution_run_id is not None
    m = measured(await executions(own_env.client, handle.id, handle.first_execution_run_id))
    rows = sum(1 for k in store.rows if k[0] == run_id_of(handle))
    line = {
        "shape": shape, "mode": "batches" if batches else "inline", "status": result.status,
        "error": (result.error or {}).get("code"), "iterations": result.iterations, "rows": rows,
        "seconds": round(seconds, 1), **m,
    }  # fmt: skip
    record(line)
    if result.status == "succeeded":
        assert result.iterations == iterations
        if isinstance(result.outputs["failed"], list):  # else one claim of the whole list
            assert len(result.outputs["failed"]) == failed
    assert m["longest"] < WARN_EVENTS and m["largest"] < WARN_BYTES
    assert m["continued_input"] <= size.SNAPSHOT_BYTES and m["payload"] <= size.PAYLOAD_BYTES


@pytest.mark.parametrize("batches", [True, False], ids=["batches", "inline"])
async def test_the_iteration_cap_ends_a_loop_with_and_without_batches(
    dev_env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch, batches: bool
) -> None:
    """The run's budget lowered to 2,500 iterations: a loop of 3,000 fails `iteration_cap_exceeded` at its 2,501st.
    On the dev server: inline, the loop ends while its other iterations' activities run, and the test server refuses
    the cancel of one that completes meanwhile."""
    monkeypatch.setattr(run_workflow, "ITERATION_CAP", 2_500)
    if not batches:
        monkeypatch.setattr(nodes, "INLINE_ITEMS", 1_000_000)
    g, trigger = three(3_000)
    # outside the sandbox, where the workflow module's cap is the one patched here
    _, handle, result, _ = await ran(dev_env, g, trigger, runner=UnsandboxedWorkflowRunner())
    assert handle.first_execution_run_id is not None
    m = measured(await executions(dev_env.client, handle.id, handle.first_execution_run_id))
    code = (result.error or {}).get("code")
    record({"shape": "cap_2500_of_3000", "mode": "batches" if batches else "inline", "status": result.status,
            "error": code, "iterations": result.iterations, **m})  # fmt: skip
    assert (result.status, code, result.iterations) == ("failed", scheduler.ITERATION_CAP_EXCEEDED, 2_500)


@pytest.mark.parametrize("batches", [True, False], ids=["batches", "inline"])
async def test_a_cancel_mid_loop_with_and_without_batches(
    dev_env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch, batches: bool
) -> None:
    """Cancelled once 1,500 of 3,000 iterations have ended (inline, past its fourth continue), on the dev server, which
    records the cancel of an activity that completes meanwhile: the run ends cancelled, and no row stays `running`."""
    if not batches:
        monkeypatch.setattr(nodes, "INLINE_ITEMS", 1_000_000)
    g, trigger = three(3_000)
    store, run_id = MemoryStore(), str(uuid.uuid4())
    trigger = store.admit(trigger, trigger_schema(g.settings), run_id)
    async with workers(dev_env.client, store):
        handle = await start_version(dev_env.client, store.add(g), trigger, run_id=run_id)
        for _ in range(6_000):
            if (
                sum(1 for row in list(store.rows.values()) if row.node_key == "z" and row.status == "succeeded")
                >= 1_500
            ):
                break
            await asyncio.sleep(0.05)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle.result(), 120)
    assert handle.first_execution_run_id is not None
    m = measured(await executions(dev_env.client, handle.id, handle.first_execution_run_id))
    statuses: dict[str, int] = {}
    for row in store.rows.values():
        statuses[row.status] = statuses.get(row.status, 0) + 1
    run = store.runs[run_id]
    record({"shape": "cancel_at_1500_of_3000", "mode": "batches" if batches else "inline", "status": run.status,
            "iterations": run.iterations, "row_statuses": statuses, **m})  # fmt: skip
    assert run.status == "cancelled" and "running" not in statuses and 1_500 <= run.iterations < 3_000


@pytest.mark.parametrize("batches", [True, False], ids=["batches", "inline"])
async def test_a_loop_whose_iterations_wait_with_and_without_batches(
    dev_env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch, batches: bool
) -> None:
    """1,000 iterations that each sleep a second between two steps, on the dev server, where the second is real: an
    inline run continues as new with its iterations asleep (the time-skipping server refuses a workflow task that
    cancels a timer it fired meanwhile, and such a run stalls there)."""
    if not batches:
        monkeypatch.setattr(nodes, "INLINE_ITEMS", 1_000_000)
    g, trigger = waiting(1_000, seconds=1)
    _, handle, result, seconds = await ran(dev_env, g, trigger)
    assert handle.first_execution_run_id is not None
    m = measured(await executions(dev_env.client, handle.id, handle.first_execution_run_id))
    record({"shape": "wait_1000", "mode": "batches" if batches else "inline", "status": result.status,
            "iterations": result.iterations, "seconds": round(seconds, 1), **m})  # fmt: skip
    assert (result.status, result.iterations) == ("succeeded", 1_000)


@pytest.mark.parametrize("batches", [True, False], ids=["batches", "inline"])
@pytest.mark.parametrize("count", [1_000, 3_000, 10_000])
async def test_a_loops_wall_time_on_a_real_server_with_and_without_batches(
    dev_env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch, count: int, batches: bool
) -> None:
    """Time runs for real on the dev server, and it enforces its limits: the same loop's seconds, each way."""
    if not batches:
        monkeypatch.setattr(nodes, "INLINE_ITEMS", 1_000_000)
    g, trigger = three(count)
    _, handle, result, seconds = await ran(dev_env, g, trigger)
    assert handle.first_execution_run_id is not None
    m = measured(await executions(dev_env.client, handle.id, handle.first_execution_run_id))
    record({"shape": f"wall_{count}", "mode": "batches" if batches else "inline", "status": result.status,
            "iterations": result.iterations, "seconds": round(seconds, 1), **m})  # fmt: skip
    assert (result.status, result.iterations) == ("succeeded", count)
