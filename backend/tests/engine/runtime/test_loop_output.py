# SPDX-License-Identifier: Apache-2.0
"""What a loop collects, within fixed caps. Its collected values and its failures are held whole until it ends, and
together weigh at most LOOP_OUTPUT_MAX: past it the loop fails `loop_output_too_large`, inline or in a batch child,
and its own `on_error` applies. When it ends, a list past the inline limit is written as one claim before the loop
succeeds, and its handle addresses each item by position. The limits are lowered here so small values show it."""

import json

import pytest

from dewpoint.engine.handles import ClaimRef
from dewpoint.engine.runtime import scheduler as S
from dewpoint.engine.runtime import size
from dewpoint.engine.runtime.budget import Budget
from dewpoint.engine.runtime.scheduler import BatchOutcome, Failure, Instance, Scheduler
from tests.engine.runtime.support import name, program
from tests.support.graphs import G

ECHO, LOOP = "testkit.echo@1", "flow.loop@1"
CAP, INLINE = 400, 100
BOOM = Failure("testkit.boom", "it broke")


@pytest.fixture(autouse=True)
def lowered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(S, "LOOP_OUTPUT_MAX", CAP)
    monkeypatch.setattr(size, "INLINE_LIMIT", INLINE)


def graph(on_error: str = "fail") -> G:
    g = G().node("l", LOOP, {"items": [1]}, on_error=on_error).node("x", ECHO).node("after", ECHO)
    return g.edge("l", "x", "body").edge("l", "after", "done")


def at_loop(items: int, *, batch: int = 0, stop: bool = True, on_error: str = "fail") -> tuple[Scheduler, Instance]:
    s = Scheduler(program(graph(on_error)), prefix="t:1:run:2")
    s.start()
    [loop] = s.take_ready()
    s.open_loop(loop, list(range(items)), concurrency=1, stop_on_error=stop, batch=batch)
    return s, loop


def iterate(s: Scheduler, value: str | None = None, *, fail: bool = False) -> None:
    """The open iteration's one step ends; a success collects `value`."""
    [x] = s.take_ready()
    if fail:
        s.fail(x, BOOM)
        return
    s.succeed(x, {})
    [c] = s.take_collects()
    s.collected(c.loop, c.index, value)


def test_a_loop_that_collects_within_the_inline_limit_ends_with_plain_lists() -> None:
    s, _ = at_loop(3, stop=False)
    iterate(s, "a")
    iterate(s, fail=True)
    iterate(s, "c")
    assert s.take_outputs() == []
    assert s.scopes[()].results["l"]["output"] == {
        "items": ["a", None, "c"],
        "failures": [{"index": 1, "code": "testkit.boom", "message": "it broke"}],
        "count": 3,
    }


def test_a_list_past_the_inline_limit_is_claimed_as_one_value_before_the_loop_succeeds() -> None:
    s, loop = at_loop(3)
    for _ in range(3):
        iterate(s, "v" * 40)
    [out] = s.take_outputs()
    assert s.take_outputs() == [] and "l" not in s.scopes[()].results  # the loop waits for its claim
    [claim] = out.claims  # its collected values, whole; its failures (none) stay inline
    assert out.loop == loop and claim["value"] == ["v" * 40] * 3
    s.output_claimed(loop)
    output = s.scopes[()].results["l"]["output"]
    handle = ClaimRef.of(output["items"])
    assert handle is not None and handle.id == claim["id"]
    assert (output["failures"], output["count"]) == ([], 3)
    assert [name(s, i) for i in s.take_ready()] == ["after"]
    assert s.live == s.recount() and loop not in s.loops


def test_failures_past_the_inline_limit_are_claimed_too() -> None:
    s, loop = at_loop(4, stop=False)
    for _ in range(4):
        iterate(s, fail=True)
    [out] = s.take_outputs()
    [claim] = out.claims
    assert [f["index"] for f in claim["value"]] == [0, 1, 2, 3]
    s.output_claimed(loop)
    output = s.scopes[()].results["l"]["output"]
    assert ClaimRef.of(output["failures"]) is not None and output["items"] == [None] * 4


def test_a_claim_that_cant_be_written_fails_the_loop_step() -> None:
    s, loop = at_loop(3, on_error="continue")
    for _ in range(3):
        iterate(s, "v" * 40)
    s.take_outputs()
    s.output_failed(loop, Failure("claim_unavailable", "no store"))
    assert s.scopes[()].results["l"] == {"error": {"code": "claim_unavailable", "message": "no store", "attempt": 1}}
    assert [name(s, i) for i in s.take_ready()] == ["after"] and loop not in s.loops


def test_a_loop_waiting_for_its_claim_survives_a_snapshot_and_a_give_back() -> None:
    s, loop = at_loop(3)
    for _ in range(3):
        iterate(s, "v" * 40)
    outputs = s.take_outputs()
    s.take_settled()
    s.give_back([], [], [], outputs)  # never started: a drain, or the in-flight cap
    restored = Scheduler.from_json(s.program, json.loads(json.dumps(s.to_json(check=True))), prefix="t:1:run:2")
    [again] = restored.take_outputs()
    assert again == outputs[0] and restored.live == s.live
    restored.output_claimed(loop)
    assert ClaimRef.of(restored.scopes[()].results["l"]["output"]["items"]) is not None


def test_a_loop_that_collects_past_its_cap_fails_with_its_code() -> None:
    s, loop = at_loop(20, on_error="continue")
    for _ in range(20):
        if loop not in s.loops:
            break
        iterate(s, "v" * 90)
    error = s.scopes[()].results["l"]["error"]
    assert (error["code"], error["message"]) == (S.LOOP_OUTPUT_TOO_LARGE, S.OUTPUT_MESSAGE)
    assert s.loops == {} and [k for k in s.scopes if k] == []  # nothing the loop opened outlives it
    assert [name(s, i) for i in s.take_ready()] == ["after"] and s.live == s.recount()


def test_failures_count_towards_the_cap() -> None:
    s, loop = at_loop(20, stop=False)
    for _ in range(20):
        if loop not in s.loops:
            break
        iterate(s, fail=True)
    assert s.ended is not None and s.ended.failure is not None
    assert s.ended.failure.code == S.LOOP_OUTPUT_TOO_LARGE


def test_a_batched_loop_counts_what_its_batches_return() -> None:
    s, loop = at_loop(300, batch=100)
    [b] = s.take_batches()
    s.batch_done(loop, b.start, BatchOutcome(["v"] * 100, []))  # 100 entries of about 9 bytes: past 400
    assert s.ended is not None and s.ended.failure is not None
    assert s.ended.failure.code == S.LOOP_OUTPUT_TOO_LARGE and s.take_batches() == []


def test_a_batch_child_past_the_cap_stops_its_slice_with_the_code() -> None:
    g = graph()
    loop = Instance((), program(g).by_key["l"])
    child = Scheduler(program(g), budget=Budget(100, root=False), prefix="t:1:run:2/batch")
    child.start_batch(loop.step, [S.OuterScope((), {})], list(range(20)), offset=0, concurrency=1, stop_on_error=False)
    while child.ended is None:
        iterate(child, "v" * 90)
    assert child.outcome is not None and child.outcome.stopped is not None
    assert child.outcome.stopped.code == S.LOOP_OUTPUT_TOO_LARGE


def test_a_loop_over_a_claimed_list_is_a_cursor_and_its_batches_are_slices() -> None:
    """No item list is ever built: a count, and each item a handle into the list's claim. A batch carries its slice
    the same way."""
    g = G().node("l", LOOP, {"items": [1]}).node("x", ECHO).edge("l", "x", "body")
    s = Scheduler(program(g), prefix="t:1:run:2")
    s.start()
    [loop] = s.take_ready()
    listed = ClaimRef("00000000-0000-4000-8000-000000000007")
    s.open_loop(loop, S.ItemsRef(listed.to_json(), 250), concurrency=1, stop_on_error=True, batch=100)
    [b] = s.take_batches()
    assert (b.start, b.items) == (0, S.ItemsRef(listed.to_json(), 100, 0))
    child = Scheduler(program(g), budget=Budget(100, root=False), prefix="t:1:run:2/batch")
    child.start_batch(loop.step, [S.OuterScope((), {})], S.ItemsRef(listed.to_json(), 50, 200), offset=200,
                      concurrency=1, stop_on_error=True)  # fmt: skip
    [x] = child.take_ready()
    assert child.scopes[x.scope].item == listed.extend(200).to_json()
