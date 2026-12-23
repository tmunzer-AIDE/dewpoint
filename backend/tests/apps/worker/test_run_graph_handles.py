# SPDX-License-Identifier: Apache-2.0
"""Reading handles in a run. A value over 64 KiB is claimed where it is made (a trigger at admission, a step's
output, a CEL result), and the workflow holds its handle. The workflow never reads a claim: a reference past a handle
extends its pointer (and a pointer past POINTER_MAX derives a claim in an activity); CEL and templates over handles go
to `cel.evaluate`, whose activity resolves them against their rows, and claims a result past the inline limit."""

import uuid
from typing import Any

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner

from dewpoint.engine.handles import POINTER_MAX, ClaimRef, tokens
from dewpoint.engine.runtime import workflow as run_graph
from tests.apps.worker.harness import EVALUATOR_ONLY, MemoryStore, run, workers
from tests.support.graphs import G, cel, ref, template

TEXT = {"type": "string"}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"blob": TEXT, "name": TEXT},
    "required": ["blob", "name"],
    "additionalProperties": False,
}
BLOB = "b10b-" + "x" * 70_000  # past 64 KiB: claimed at admission, a handle in the run
TRIGGER = {"blob": BLOB, "name": "ann"}
PAD = "p" * 30_000


def large(**fields: Any) -> dict[str, Any]:
    """An object past 64 KiB none of whose fields is: claimed whole, its fields read through its handle."""
    return {**fields, "pad1": PAD, "pad2": PAD, "pad3": PAD}


def large_schema(*optional: tuple[str, Any], **properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {**properties, **dict(optional), "pad1": TEXT, "pad2": TEXT, "pad3": TEXT},
        "required": list(properties),
    }


def graph(**outputs: Any) -> G:
    g = G()
    g.settings = {"input_schema": SCHEMA, "outputs": outputs}
    return g


def claimed(store: MemoryStore, value: Any) -> Any:
    """A whole claim's value, as the store holds it, from its handle."""
    found = ClaimRef.of(value)
    assert found is not None and found.pointer == "", value
    return store.claims[found.id].value


def plain(store: MemoryStore, value: Any) -> Any:
    """`value` with every handle in it read from the store."""
    found = ClaimRef.of(value)
    if found is not None:
        node = store.claims[found.id].value
        for token in tokens(found.pointer):
            node = node[int(token)] if isinstance(node, list) else node[token]
        return plain(store, node)
    if isinstance(value, dict):
        return {k: plain(store, v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(store, v) for v in value]
    return value


async def test_cel_over_a_handle_runs_in_the_evaluator_and_its_result_comes_back_plain(
    env: WorkflowEnvironment,
) -> None:
    store = MemoryStore()
    g = graph(n=ref("steps.t.output.n"), plain=ref("steps.t.output.plain"))
    g.node("t", "flow.transform@1", {"fields": {"n": cel("size(trigger.blob)"), "plain": cel("size(trigger.name)")}})
    async with workers(env.client, store):
        result = await run(env.client, store, g, TRIGGER, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs == {"n": len(BLOB), "plain": 3}
    [row] = [r for r in store.steps(result_run(store)) if r.node_key == "t"]
    assert row.cel_mode == "activity"


async def test_a_template_over_a_handle_is_joined_in_the_activity(env: WorkflowEnvironment) -> None:
    """Its text comes back plain, or as a claim's handle past the inline limit."""
    store = MemoryStore()
    g = G()
    g.settings = {
        "input_schema": {
            "type": "object",
            "properties": {"blob": TEXT, "doc": large_schema(user=TEXT)},
            "required": ["blob", "doc"],
        },
        "outputs": {"auth": ref("steps.t.output.auth"), "hi": ref("steps.t.output.hi")},
    }
    fields = {"auth": template("Bearer ", {"ref": "trigger.blob"}), "hi": template("hi ", {"ref": "trigger.doc.user"})}
    g.node("t", "flow.transform@1", {"fields": fields})
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"blob": BLOB, "doc": large(user="ann")}, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs is not None and result.outputs["hi"] == "hi ann"
    assert claimed(store, result.outputs["auth"]) == "Bearer " + BLOB


async def test_a_reference_past_a_handle_extends_it_and_a_long_one_derives_a_claim(env: WorkflowEnvironment) -> None:
    long_key = "k" * POINTER_MAX
    store = MemoryStore()
    g = G()
    g.settings = {
        "input_schema": {
            "type": "object",
            "properties": {"login": large_schema(**{"user": TEXT, long_key: TEXT})},
            "required": ["login"],
            "additionalProperties": False,
        },
        "outputs": {"user": ref("trigger.login.user"), "deep": ref(f"trigger.login.{long_key}")},
    }
    g.node("e", "testkit.echo@1", {"value": 1})
    async with workers(env.client, store):
        trigger = {"login": large(**{"user": "ops", long_key: "pa55word"})}
        result = await run(env.client, store, g, trigger, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs is not None
    user = ClaimRef.of(result.outputs["user"])
    assert user is not None and user.pointer == "/user"  # extended: the workflow never read the claim
    assert claimed(store, result.outputs["deep"]) == "pa55word"  # derived: a claim of its own


async def test_a_handle_to_a_claim_the_run_may_not_read_fails_its_step(env: WorkflowEnvironment) -> None:
    store = MemoryStore()
    other = store.claim("someone else's", owner=str(uuid.uuid4()))  # another run's claim
    g = graph(n=ref("steps.t.output.n", default=-1))
    g.node("t", "flow.transform@1", {"fields": {"n": cel("size(trigger.blob)")}}, on_error="continue")
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"blob": other, "name": "ann"})
    assert result.status == "succeeded", result.error
    [row] = [r for r in store.steps(result_run(store)) if r.node_key == "t"]
    assert row.error_code == "claim_unavailable"
    assert result.outputs == {"n": -1}


def result_run(store: MemoryStore) -> str:
    [run_id] = list(store.runs)
    return run_id


async def test_a_reference_past_a_handle_gets_its_default_where_the_claim_has_nothing(
    env: WorkflowEnvironment,
) -> None:
    """Whether a part of a claim is missing or null is known only where the claim is read: a reference with a default
    asks there (`claims.derive`)."""
    login = large_schema(("opt", {"type": ["string", "null"]}), user=TEXT)
    store = MemoryStore()
    g = G()
    g.settings = {
        "input_schema": {"type": "object", "properties": {"login": login}, "required": ["login"],
                         "additionalProperties": False},
        "outputs": {"opt": ref("trigger.login.opt", default="none"), "user": ref("trigger.login.user", default="?")},
    }  # fmt: skip
    g.node("e", "testkit.echo@1", {"value": 1})
    async with workers(env.client, store):
        missing = await run(env.client, store, g, {"login": large(user="ops")}, claimed=True)
        null = await run(env.client, store, g, {"login": large(user="ops", opt=None)}, claimed=True)
    assert missing.status == null.status == "succeeded", (missing.error, null.error)
    assert missing.outputs is not None and null.outputs is not None
    assert missing.outputs["opt"] == null.outputs["opt"] == "none"
    user = ClaimRef.of(missing.outputs["user"])
    assert user is not None and user.pointer == "/user"  # present: the same handle, no claim made


async def test_a_condition_over_a_handle_decides_plainly(env: WorkflowEnvironment) -> None:
    store = MemoryStore()
    g = graph()
    g.node("c", "flow.if@1", {"condition": cel("size(trigger.blob) > 8")})
    g.node("a", "testkit.echo@1", {"value": 1}).node("b", "testkit.echo@1", {"value": 2})
    g.edge("c", "a", "true").edge("c", "b", "false")
    async with workers(env.client, store):
        result = await run(env.client, store, g, TRIGGER, claimed=True)
    assert result.status == "succeeded", result.error
    ran = {r.node_key for r in store.steps(result_run(store)) if r.status != "skipped"}  # the other side has a row too
    assert "a" in ran and "b" not in ran


FLAGS: dict[str, Any] = {
    "type": "object",
    "properties": {"flags": large_schema(vip={"type": "boolean"}, tier={"type": "integer"})},
    "required": ["flags"],
    "additionalProperties": False,
}


async def test_a_reference_through_a_handle_decides_a_branch_and_a_case_plainly(env: WorkflowEnvironment) -> None:
    """A decision that reads a handle is resolved where the claim is read: a branch's condition and a switch case's
    `when` come back as the plain decision."""
    store = MemoryStore()
    g = G()
    g.settings = {"input_schema": FLAGS, "outputs": {}}
    g.node("c", "flow.if@1", {"condition": ref("trigger.flags.vip")})
    g.node("y", "testkit.echo@1", {"value": 1}).node("n", "testkit.echo@1", {"value": 2})
    g.node("s", "flow.switch@1", {"cases": [{"port": "gold", "when": cel("trigger.flags.tier > 2")}]})
    g.node("g", "testkit.echo@1", {"value": 3}).node("d", "testkit.echo@1", {"value": 4})
    g.edge("c", "y", "true").edge("c", "n", "false").edge("s", "g", "gold").edge("s", "d", "default")
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"flags": large(vip=True, tier=1)}, claimed=True)
    assert result.status == "succeeded", result.error
    ran = {r.node_key for r in store.steps(result_run(store)) if r.status != "skipped"}  # the other side has a row too
    assert {"y", "d"} <= ran and not {"n", "g"} & ran


KEYS: dict[str, Any] = {
    "type": "object",
    "properties": {"keys": {"type": "array", "items": TEXT}},
    "required": ["keys"],
    "additionalProperties": False,
}


def key(name: str) -> str:
    """One item of a list that is past 64 KiB with three of them, none of them alone."""
    return name + "-" + PAD


async def test_a_loop_over_a_handle_counts_it_in_an_activity_and_iterates_item_handles(
    env: WorkflowEnvironment,
) -> None:
    """The count comes from an activity; each item is a handle into the list; a body step gets its item resolved in
    its activity."""
    store = MemoryStore()
    g = G()
    g.settings = {
        "input_schema": KEYS,
        "outputs": {"count": ref("steps.l.output.count"), "items": ref("steps.l.output.items")},
    }
    g.node("l", "flow.loop@1", {"items": ref("trigger.keys"), "collect": ref("steps.e.output.value")})
    g.node("e", "testkit.echo@1", {"value": ref("item")}).edge("l", "e", "body")
    keys = [key("one"), key("two"), key("three")]
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"keys": keys}, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs is not None and result.outputs["count"] == 3
    assert plain(store, result.outputs["items"]) == keys


async def test_a_loop_over_a_list_too_large_to_carry_runs_in_batches_of_item_handles(env: WorkflowEnvironment) -> None:
    """A list over 64 KiB is claimed: its count comes back plain, and its batches carry item handles."""
    lines = {"type": "array", "items": {"type": "string"}}
    store = MemoryStore()
    g = G()
    g.settings = {
        "input_schema": {"type": "object", "properties": {"lines": lines}, "required": ["lines"],
                         "additionalProperties": False},
        "outputs": {"count": ref("steps.l.output.count")},
    }  # fmt: skip
    g.node("l", "flow.loop@1", {"items": ref("trigger.lines"), "concurrency": 5})
    g.node("e", "testkit.blob@1", {"size": 1}).edge("l", "e", "body")
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"lines": [f"{i:04d}" + "x" * 700 for i in range(150)]}, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs == {"count": 150}


async def test_a_filter_over_a_handle_runs_whole_in_one_activity_and_charges_every_item(
    env: WorkflowEnvironment,
) -> None:
    """No per-item decision enters the workflow: the kept items come back as a claim's handle, with the two counts."""
    store = MemoryStore()
    g = G()
    g.settings = {
        "input_schema": KEYS,
        "outputs": {"count": ref("steps.f.output.count"), "kept": ref("steps.f.output.items")},
    }
    g.node("f", "flow.filter@1", {"items": ref("trigger.keys"), "predicate": cel("item.startsWith('k')")})
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"keys": [key("k-a"), key("x-b"), key("k-c")]}, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs is not None and result.outputs["count"] == 2 and result.iterations == 3
    assert claimed(store, result.outputs["kept"]) == [key("k-a"), key("k-c")]
    [made] = [c for c in store.claims.values() if c.kind == "filter"]
    assert made.value == [key("k-a"), key("k-c")]


async def test_a_handle_crosses_into_a_sub_flow_and_its_result_back_through_grants(env: WorkflowEnvironment) -> None:
    """The parent grants the child the handles it passes, before the start; the child grants its parent the handles
    in its outputs, before its result returns. Each reads the other's claims only through those grants."""
    store = MemoryStore()
    child = G()
    child.settings = {
        "input_schema": {"type": "object", "properties": {"key": TEXT}, "required": ["key"],
                         "additionalProperties": False},
        "outputs": {"n": ref("steps.t.output.n"), "text": ref("steps.t.output.text")},
    }  # fmt: skip
    fields = {"n": cel("size(trigger.key)"), "text": template("Bearer ", {"ref": "trigger.key"})}
    child.node("t", "flow.transform@1", {"fields": fields})
    g = graph(n=ref("steps.r.output.n"), more=ref("steps.p.output.more"))
    g.node(
        "r", "flow.run_workflow@1", {"workflow_id": str(store.publish(child)), "input": {"key": ref("trigger.blob")}}
    )
    g.node("p", "flow.transform@1", {"fields": {"more": cel("size(steps.r.output.text) + 1")}}).edge("r", "p")
    async with workers(env.client, store):
        result = await run(env.client, store, g, TRIGGER, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs == {"n": len(BLOB), "more": len("Bearer " + BLOB) + 1}  # the child's claim, read by a grant
    [(child_run, _)] = store.starts.items()
    [parent_run] = [r for r in store.runs if r != child_run]
    [blob_claim] = [cid for cid, c in store.claims.items() if c.value == BLOB]
    [text_claim] = [cid for cid, c in store.claims.items() if c.value == "Bearer " + BLOB]
    assert store.claims[blob_claim].owner == parent_run and (blob_claim, child_run) in store.grants  # parent -> child
    assert store.claims[text_claim].owner == child_run and (text_claim, parent_run) in store.grants  # child -> parent


async def test_cel_over_a_size_claim_in_the_outputs_resolves_it(env: WorkflowEnvironment) -> None:
    """A value claimed for its size is plain data behind a handle: an expression over it goes to `cel.evaluate`,
    which resolves it, and its result comes back plain. Binding sets travel as a tuple, which the marker check must
    look into: otherwise the evaluator gets the handle itself and gives `size()` of it."""
    big = {"type": "object", "properties": {"v": {"type": "string"}}, "required": ["v"], "additionalProperties": False}
    store = MemoryStore()
    g = G()
    g.settings = {"input_schema": big, "outputs": {"n": cel("size(trigger.v)")}}
    g.node("e", "testkit.echo@1", {"value": 1})
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"v": "x" * 100_000}, claimed=True)
    assert (result.status, result.outputs) == ("succeeded", {"n": 100_000}), result.error


async def test_a_cel_value_that_builds_the_marker_is_refused_wherever_it_runs(env: WorkflowEnvironment) -> None:
    """A map CEL builds with the marker key is no handle: the step fails, in the workflow and in the evaluator alike,
    rather than take it for one."""
    store = MemoryStore()
    forged = "{'$claim': '00000000-0000-0000-0000-000000000007'}"
    g = graph(local=ref("steps.a.error.code", default="none"), remote=ref("steps.b.error.code", default="none"))
    g.node("a", "flow.transform@1", {"fields": {"v": cel(forged)}}, on_error="continue")
    g.node("b", "flow.transform@1", {"fields": {"v": cel(f"{EVALUATOR_ONLY} > 0 ? {forged} : {{}}")}},
           on_error="continue")  # fmt: skip
    async with workers(env.client, store):
        result = await run(env.client, store, g, TRIGGER, claimed=True)
    assert (result.status, result.outputs) == ("succeeded", {"local": "evaluation_error", "remote": "evaluation_error"})


async def test_a_parents_size_claim_entering_a_childs_sensitive_field_is_indexed_and_never_shown(
    env: WorkflowEnvironment,
) -> None:
    """A parent's claim made for its size is plain, and nothing indexed its text. Where it enters a child field marked
    sensitive, the crossing indexes it: the child's step that echoes it gets it whole, and no row shows it."""
    notes = "n0tes-" + "x" * 70_000  # past 64 KiB: claimed at admission for its size
    parent_input = {"type": "object", "properties": {"notes": {"type": "string"}}, "required": ["notes"],
                    "additionalProperties": False}  # fmt: skip
    store = MemoryStore()
    child = G()
    child.settings = {
        "input_schema": {"type": "object", "properties": {"key": {"type": "string", "x-sensitive": True}},
                         "required": ["key"], "additionalProperties": False},
        "outputs": {"echoed": ref("steps.e.output.value")},
    }  # fmt: skip
    child.node("e", "testkit.echo@1", {"value": ref("trigger.key")})
    g = G()
    g.settings = {"input_schema": parent_input, "outputs": {"echoed": ref("steps.r.output.echoed")}}
    g.node(
        "r", "flow.run_workflow@1", {"workflow_id": str(store.publish(child)), "input": {"key": ref("trigger.notes")}}
    )
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"notes": notes}, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs is not None and plain(store, result.outputs["echoed"]) == notes
    [index] = store.index_of.values()
    assert notes in index
    assert "n0tes-" not in repr(store.rows)


async def test_a_filter_the_budget_refuses_after_its_activity_returns_no_output(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The input count of a filter run in one activity is known only once it ran, so the budget is charged then.
    Refused, the filter fails `iteration_cap_exceeded` and gives nothing: its kept items stay in a claim the run
    never reads."""
    monkeypatch.setattr(run_graph, "ITERATION_CAP", 2)
    store = MemoryStore()
    g = G()
    g.settings = {
        "input_schema": KEYS,
        "outputs": {
            "kept": ref("steps.f.output.items", default="none"),
            "count": ref("steps.f.output.count", default=-1),
            "code": ref("steps.f.error.code", default="none"),
        },
    }
    g.node("f", "flow.filter@1", {"items": ref("trigger.keys"), "predicate": cel("item.startsWith('k')")},
           on_error="continue")  # fmt: skip
    async with workers(env.client, store, runner=UnsandboxedWorkflowRunner()):
        result = await run(env.client, store, g, {"keys": [key("k-a"), key("x-b"), key("k-c")]}, claimed=True)
    assert (result.status, result.outputs) == (
        "succeeded",
        {"kept": "none", "count": -1, "code": "iteration_cap_exceeded"},
    )
    assert [c.value for c in store.claims.values() if c.kind == "filter"] == [[key("k-a"), key("k-c")]]  # it ran


async def test_a_loop_over_cel_items_too_large_to_carry_counts_their_claim(env: WorkflowEnvironment) -> None:
    """A loop whose `items` is CEL whose result is claimed for its size (past 64 KiB) loops over the claim as over a
    reference's: its count from an activity, its items a cursor into the claim."""
    lines = {"type": "array", "items": {"type": "string"}}
    store = MemoryStore()
    g = G()
    g.settings = {
        "input_schema": {"type": "object", "properties": {"lines": lines}, "required": ["lines"],
                         "additionalProperties": False},
        "outputs": {"count": ref("steps.l.output.count")},
    }  # fmt: skip
    g.node("l", "flow.loop@1", {"items": cel("trigger.lines.filter(x, size(x) > 0)"), "collect": ref("index")})
    g.node("e", "testkit.echo@1", {"value": 1}).edge("l", "e", "body")
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"lines": ["y" * 400] * 200})
    assert result.status == "succeeded", result.error
    assert result.outputs == {"count": 200}
