# SPDX-License-Identifier: Apache-2.0
"""The activity boundary. A plugin step's activity resolves the handles in its input, and before it returns its
output adds the strings at positions the node's output schema marks sensitive to the run tree's secret index, then
claims what is past 64 KiB. Output that holds the handle marker is refused. Every message leaving the activity is
masked against the index, and so is every row the projection writes."""

import uuid
from typing import Any

from temporalio.testing import WorkflowEnvironment

from dewpoint.apps.worker.activities import MESSAGE_WITHHELD
from tests.apps.worker.harness import EVALUATOR_ONLY, MemoryStore, decoded, run, run_id_of, start, workers
from tests.engine.replay.record import executions
from tests.support.graphs import G, cel, ref, template

SECRET = {"type": "string", "x-sensitive": True}


def graph(schema: dict[str, Any] | None = None, **outputs: Any) -> G:
    g = G()
    g.settings = {"input_schema": schema or {"type": "object", "additionalProperties": False}, "outputs": outputs}
    return g


def only_run(store: MemoryStore) -> str:
    [run_id] = list(store.runs)
    return run_id


async def test_a_steps_sensitive_output_is_indexed_and_reaches_the_next_step_whole(env: WorkflowEnvironment) -> None:
    store = MemoryStore()
    g = graph(public=ref("steps.s.output.public"), secret=ref("steps.s.output.secret_value"),
              echoed=ref("steps.e.output.value"))  # fmt: skip
    g.node("s", "testkit.sensitive@1").node("e", "testkit.echo@1", {"value": ref("steps.s.output.secret_value")})
    g.edge("s", "e")
    async with workers(env.client, store):
        result = await run(env.client, store, g, {})
    assert result.status == "succeeded", result.error
    # the echo got the value itself, and returned it: the run's outputs hold it, inline
    assert result.outputs == {"public": "visible", "secret": "s3cr3t-value", "echoed": "s3cr3t-value"}
    assert store.claims == {}
    assert {"s3cr3t-value", "pa55word"} <= store.index_of[only_run(store)]
    rows = {r.node_key: r for r in store.steps(only_run(store))}
    assert "s3cr3t-value" not in repr(rows) and "pa55word" not in repr(rows)
    assert rows["s"].output_preview == {
        "public": "visible", "secret_value": "[redacted]", "login": {"user": "ops", "password": "[redacted]"},
    }  # fmt: skip
    # the echo's schema marks nothing: its row is masked where it repeats the indexed secret
    assert (rows["e"].input_preview, rows["e"].output_preview) == ({"value": "[redacted]"}, {"value": "[redacted]"})


async def test_output_that_holds_the_marker_is_refused(env: WorkflowEnvironment) -> None:
    store = MemoryStore()
    g = graph(
        {"type": "object", "properties": {"x": {}}, "required": ["x"]}, code=ref("steps.e.error.code", default="none")
    )
    g.node("e", "testkit.echo@1", {"value": ref("trigger.x")}, on_error="continue")
    async with workers(env.client, store):  # unclaimed, as admission would refuse it: a node's output may hold it
        result = await run(env.client, store, g, {"x": {"$claim": "not a claim"}})
    assert result.status == "succeeded", result.error
    assert result.outputs == {"code": "output_schema_violation"}


async def test_a_message_a_node_computed_from_a_secret_never_leaves_the_activity(
    env: WorkflowEnvironment,
) -> None:
    """A node's failure message is shown only when it's a constant of its code: one it built from its input, here
    quoting the token it was sent, is replaced by the generic message; its code stays."""
    store = MemoryStore()
    schema = {"type": "object", "properties": {"tok": SECRET}, "required": ["tok"], "additionalProperties": False}
    g = graph(schema)
    g.node("p", "testkit.ambiguous_send@1", {"outcome": "rejected", "token": ref("trigger.tok")}, on_error="continue")
    async with workers(env.client, store):
        handle = await start(env.client, store, g, {"tok": "hunter2-hunter2"}, claimed=True)
        result = await handle.result()
    assert result.status == "succeeded", result.error
    [row] = [r for r in store.steps(run_id_of(handle)) if r.node_key == "p"]
    assert (row.error_code, row.error_message) == ("testkit.rejected", MESSAGE_WITHHELD)
    assert "hunter2-hunter2" not in repr(store.rows) + repr(store.runs)


async def test_a_secret_indexed_while_a_step_runs_is_masked_in_its_row_at_its_end(env: WorkflowEnvironment) -> None:
    """The index a step read before its attempt can be stale at its end, when another activity indexed a secret
    meanwhile. Its row is masked against the index as it is when the row is written; its message, computed from its
    input, isn't shown at all. Its output itself is the plain data it was given."""
    store = MemoryStore()
    note = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"],
            "additionalProperties": False}  # fmt: skip
    g = graph(note, echoed=ref("steps.a.output.value"), said=ref("steps.f.error.message", default="none"))
    g.node("a", "testkit.slow_echo@1", {"seconds": 3, "value": ref("trigger.note")})
    g.node("f", "testkit.slow_echo@1", {"seconds": 3, "value": ref("trigger.note"), "fail": True}, on_error="continue")
    g.node("w", "testkit.slow@1", {"seconds": 1})  # `a` and `f` have read the index by then
    g.node("s", "testkit.secret_blob@1", {"seed": "hunter2-hunter2", "size": 15}).edge("w", "s")  # indexes it
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"note": "hunter2-hunter2"}, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs == {"echoed": "hunter2-hunter2", "said": MESSAGE_WITHHELD}  # computed: never shown
    rows = {r.node_key: r for r in store.steps(only_run(store))}
    assert rows["a"].output_preview == {"value": "[redacted]"}
    assert "hunter2-hunter2" not in repr(rows["a"]) + repr(rows["f"])


async def test_a_failure_message_that_repeats_a_secret_is_masked_in_the_result_and_for_its_handler(
    env: WorkflowEnvironment,
) -> None:
    """A failure's message is built in the workflow (`flow.fail`), from data no schema marks sensitive: here a field
    claimed for its size, whose text holds a secret the run learns later. The text is resolved where the claim is
    read, and masked against the index before it becomes the run's error, its result's and its failure handler's
    trigger's. Neither the result, nor a row, nor any payload of the handler's history holds the secret, decrypted."""
    notes = "s3cr3t-value then " + "x" * 70_000  # past 64 KiB: claimed for its size at admission
    schema = {"type": "object", "properties": {"notes": {"type": "string"}}, "required": ["notes"],
              "additionalProperties": False}  # fmt: skip
    store = MemoryStore()
    g = graph(schema)
    g.settings["failure_handler"] = str(store.publish(graph().node("h", "testkit.echo@1", {"value": 1})))
    g.node("s", "testkit.sensitive@1")  # the run learns s3cr3t-value here
    g.node("f", "flow.fail@1", {"message": template("gave up: ", {"ref": "trigger.notes"})}).edge("s", "f")
    async with workers(env.client, store):
        handle = await start(env.client, store, g, {"notes": notes}, claimed=True)
        result = await handle.result()
        histories = await executions(env.client, handle.id, handle.first_execution_run_id or "")
    assert result.status == "failed" and result.error is not None and result.error["code"] == "workflow_failed"
    assert result.error["message"].startswith("gave up: [redacted] then xxx")
    assert "s3cr3t-value" not in repr(result) + repr(store.rows) + repr(store.runs)
    handler = [h for h in histories if h.workflow_id != handle.id]  # the run's own holds the step's output, encrypted
    assert handler
    plain = await decoded(handler)
    assert "workflow_failed" in plain and "gave up: [redacted]" in plain  # decrypted: the handler's trigger
    assert "s3cr3t-value" not in plain
    raw = b"".join(e.SerializeToString() for h in histories for e in h.events)  # as Temporal holds them
    assert b"s3cr3t-value" not in raw


def known_secret(g: G) -> G:
    """A step that makes the run index `hunter2-hunter2` (a sensitive output), before `w` runs: what follows can
    repeat it in plain text."""
    g.node("s", "testkit.secret_blob@1", {"seed": "hunter2-hunter2", "size": 15})
    return g.node("w", "testkit.echo@1", {"value": 1}).edge("s", "w")


NOTE = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"],
        "additionalProperties": False}  # fmt: skip


async def test_a_literal_failure_message_is_masked_too(env: WorkflowEnvironment) -> None:
    """A literal can repeat a secret the run learned since it was written: it's masked before it becomes the run's
    error, its result's and its failure handler's trigger's."""
    store = MemoryStore()
    g = known_secret(graph())
    g.settings["failure_handler"] = str(store.publish(graph().node("h", "testkit.echo@1", {"value": 1})))
    g.node("f", "flow.fail@1", {"message": "gave up on hunter2-hunter2"}).edge("w", "f")
    async with workers(env.client, store):
        handle = await start(env.client, store, g, {})
        result = await handle.result()
        histories = await executions(env.client, handle.id, handle.first_execution_run_id or "")
    assert result.error is not None and (result.error["code"], result.error["message"]) == (
        "workflow_failed",
        "gave up on [redacted]",
    )
    handler = [h for h in histories if h.workflow_id != handle.id]  # the run's own holds its graph, literal and all
    assert handler and "hunter2-hunter2" not in await decoded(handler)


async def test_a_failure_message_that_cant_be_read_fails_with_its_own_code(env: WorkflowEnvironment) -> None:
    """A message the masking boundary can't read is no intentional failure: the step fails with the boundary's safe
    code, `claim_unavailable` here, never `workflow_failed`."""
    store = MemoryStore()
    other = store.claim("someone else's", owner=str(uuid.uuid4()))
    g = graph({"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]})  # plain, as published
    g.node("f", "flow.fail@1", {"message": ref("trigger.x")})  # the handle reaches the message boundary as it is
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"x": other})  # unclaimed: a handle to a claim it may not read
    assert result.error is not None and result.error["code"] == "claim_unavailable"


async def test_a_cel_error_that_repeats_a_secret_is_masked_and_so_is_a_row_that_repeats_it(
    env: WorkflowEnvironment,
) -> None:
    """A CEL error's message is masked against the index where it's made, in the evaluator and in the workflow alike.
    A result that repeats a secret is the plain data it was computed from: its row is masked."""
    store = MemoryStore()
    g = known_secret(graph(NOTE, remote=ref("steps.r.output.v"), remote_error=ref("steps.e.error.message", default=""),
                           local_error=ref("steps.l.error.message", default="")))  # fmt: skip
    g.node("r", "flow.transform@1", {"fields": {"v": cel(f"{EVALUATOR_ONLY} > 0 ? trigger.note : ''")}}).edge("w", "r")
    lookup = "{'a': 1}[trigger.note] > 0"  # CEL's message quotes the missing key
    g.node("e", "flow.transform@1", {"fields": {"v": cel(f"{EVALUATOR_ONLY} > 0 && {lookup}")}}, on_error="continue")
    g.node("l", "flow.transform@1", {"fields": {"v": cel(lookup)}}, on_error="continue")
    g.edge("w", "e").edge("w", "l")
    async with workers(env.client, store):
        result = await run(env.client, store, g, {"note": "hunter2-hunter2"}, claimed=True)
    assert result.status == "succeeded", result.error
    assert result.outputs is not None and result.outputs["remote"] == "hunter2-hunter2"
    for said in (result.outputs["remote_error"], result.outputs["local_error"]):
        assert "[redacted]" in said and "hunter2-hunter2" not in said, said
    rows = {r.node_key: r for r in store.steps(only_run(store))}
    assert rows["r"].output_preview == {"v": "[redacted]"}
    assert "hunter2-hunter2" not in repr([rows[k] for k in "rel"])
