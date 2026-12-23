# SPDX-License-Identifier: Apache-2.0
"""A control step's row is redacted where the schema the validator computed for it marks a position: the variables a
`set_variables` assigns, a transform's fields, a sub-flow's outputs, a filter's and a loop's items, a simulated
timer's config. The values here are numbers and two-character strings, which the secret index never masks."""

import asyncio
from typing import Any

from temporalio.testing import WorkflowEnvironment

from tests.apps.worker.harness import RESULT_TIMEOUT_S, MemoryStore, run_id_of, start, workers
from tests.support.graphs import G, cel, ref

SHOWN = "[redacted]"
INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "pin": {"type": "integer", "x-sensitive": True},
        "code": {"type": "string", "x-sensitive": True},
        "n": {"type": "integer"},
        "s": {"type": "string"},
        "keys": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "pin": {"type": "integer", "x-sensitive": True}},
                "required": ["name", "pin"],
            },
        },
    },
    "required": ["pin", "code", "n", "s", "keys"],
}
TRIGGER: dict[str, Any] = {
    "pin": 4242,
    "code": "zq",
    "n": 7,
    "s": "ab",
    "keys": [{"name": "front", "pin": 11}, {"name": "back", "pin": 22}],
}
FIELDS = {"secret": ref("trigger.pin"), "shown": ref("trigger.n"), "nested": {"deep": [ref("trigger.code"), "lit"]}}
REDACTED_FIELDS = {"secret": SHOWN, "shown": 7, "nested": {"deep": [SHOWN, "lit"]}}


def graph(**outputs: Any) -> G:
    g = G()
    g.settings = {"input_schema": INPUT, "outputs": outputs}
    return g


async def rows_of(env: WorkflowEnvironment, store: MemoryStore, g: G, **options: Any) -> tuple[Any, dict[str, Any]]:
    async with workers(env.client, store):
        handle = await start(env.client, store, g, TRIGGER, **options)
        result = await asyncio.wait_for(handle.result(), RESULT_TIMEOUT_S)
    assert result.status == "succeeded", result.error
    return result, {r.node_key: r for r in store.steps(run_id_of(handle)) if not r.iteration_key}


async def test_an_assignment_to_a_sensitive_variable_is_redacted_whatever_its_value(env: WorkflowEnvironment) -> None:
    """A number and a two-character string assigned to variables the variables schema marks, one behind a `$ref`."""
    store = MemoryStore()
    g = graph()
    g.settings["vars_schema"] = {
        "type": "object",
        "properties": {
            "pin": {"type": ["integer", "null"], "x-sensitive": True},
            "code": {"$ref": "#/$defs/Code"},
            "plain": {"type": "integer", "default": 0},
        },
        "$defs": {"Code": {"type": ["string", "null"], "x-sensitive": True}},
    }
    assignments = {"pin": ref("trigger.n"), "code": ref("trigger.s"), "plain": ref("trigger.n")}
    g.node("v", "flow.set_variables@1", {"assignments": assignments})
    _, rows = await rows_of(env, store, g)
    assert rows["v"].effect_preview == {"assignments": {"pin": SHOWN, "code": SHOWN, "plain": 7}}


async def test_a_transform_field_read_from_a_sensitive_position_is_redacted(env: WorkflowEnvironment) -> None:
    """At its field, and where a field's written object or list holds the reference; the other fields are shown. The
    run's outputs and a step that reads the transform get the values themselves."""
    store = MemoryStore()
    g = graph(secret=ref("steps.t.output.secret")).node("t", "flow.transform@1", {"fields": FIELDS})
    g.node("e", "testkit.echo@1", {"value": ref("steps.t.output.shown")}).edge("t", "e")
    result, rows = await rows_of(env, store, g)
    assert rows["t"].output_preview == REDACTED_FIELDS
    assert rows["e"].output_preview == {"value": 7} and result.outputs == {"secret": 4242}


async def test_a_sub_flow_output_its_schema_marks_is_redacted_on_the_step_that_ran_it(env: WorkflowEnvironment) -> None:
    store = MemoryStore()
    sub = graph(pin=ref("trigger.pin"), n=ref("trigger.n"))
    sub_id = store.publish(sub)
    g = graph(pin=ref("steps.r.output.pin"))
    g.node("r", "flow.run_workflow@1", {"workflow_id": str(sub_id), "input": ref("trigger")})
    result, rows = await rows_of(env, store, g)
    assert rows["r"].output_preview == {"pin": SHOWN, "n": 7}
    assert result.outputs == {"pin": 4242}


async def test_a_transform_in_a_batched_loop_is_redacted_and_so_are_the_items_the_loop_collects(
    env: WorkflowEnvironment,
) -> None:
    """101 items run in batch children, which load the same version: each iteration's row is redacted as the parent's
    would be, and so is the loop's own output, by what `collect` reads."""
    store = MemoryStore()
    g = graph().node("l", "flow.loop@1", {"items": list(range(101)), "collect": ref("steps.t.output")})
    g.node("t", "flow.transform@1", {"fields": {"secret": ref("trigger.pin"), "i": ref("item")}}).edge("l", "t", "body")
    async with workers(env.client, store):
        handle = await start(env.client, store, g, TRIGGER)
        result = await asyncio.wait_for(handle.result(), RESULT_TIMEOUT_S)
    assert result.status == "succeeded", result.error
    rows = store.steps(run_id_of(handle))
    body = {r.iteration_key: r.output_preview for r in rows if r.node_key == "t"}
    assert body == {f"l:{i}": {"secret": SHOWN, "i": i} for i in range(101)}
    [loop] = [r for r in rows if r.node_key == "l"]
    assert loop.output_preview == {
        "items": [{"secret": SHOWN, "i": i} for i in range(101)],
        "failures": [],
        "count": 101,
    }
    assert "4242" not in repr(store.rows)


async def test_a_filter_keeps_its_items_redaction(env: WorkflowEnvironment) -> None:
    """A filter's output is some of its input's items: each is redacted where the list's schema marks an item."""
    store = MemoryStore()
    g = graph().node("f", "flow.filter@1", {"items": ref("trigger.keys"), "predicate": cel("item.name == 'back'")})
    _, rows = await rows_of(env, store, g)
    assert rows["f"].output_preview == {"items": [{"name": "back", "pin": SHOWN}], "count": 1}


async def test_a_simulated_run_is_redacted_the_same_way_and_so_is_a_timer_it_did_not_wait(
    env: WorkflowEnvironment,
) -> None:
    """A simulation shows a timer's resolved config as its row's input: redacted where it was read from a sensitive
    position."""
    store = MemoryStore()
    g = graph().node("t", "flow.transform@1", {"fields": FIELDS})
    g.node("d", "flow.delay@1", {"duration_s": ref("trigger.pin")}).node("w", "flow.delay@1", {"duration_s": 5})
    _, rows = await rows_of(env, store, g, mode="simulate")
    assert rows["t"].output_preview == REDACTED_FIELDS
    assert (rows["d"].input_preview, rows["d"].outcome) == ({"duration_s": SHOWN}, "simulated")
    assert rows["w"].input_preview == {"duration_s": 5}


def test_a_version_stores_only_the_schemas_that_mark_something() -> None:
    """Publish keeps a control step's schema only when it can redact something: most versions keep none."""
    store = MemoryStore()
    g = graph().node("t", "flow.transform@1", {"fields": {"shown": ref("trigger.n"), "lit": 1}})
    g.node("i", "flow.if@1", {"condition": cel("trigger.n > 1")}).node("d", "flow.delay@1", {"duration_s": 1})
    g.node("l", "flow.loop@1", {"items": [1, 2], "collect": ref("item")})
    g.node("e", "testkit.sensitive@1").edge("l", "e", "body")  # a plugin step: its manifest's schema redacts it
    assert store.versions[store.add(g)].step_schemas == {}
