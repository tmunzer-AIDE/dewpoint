# SPDX-License-Identifier: Apache-2.0
"""The largest loop's state, counted in bytes: 10,000 items, collecting as much as a loop may hold. What it holds
when it continues as new fits a continued run's input, and what it sends to be claimed when it ends fits one payload,
with the constants as they ship."""

import uuid

from temporalio.converter import DataConverter

from dewpoint.engine.handles import HANDLE_MAX, ClaimRef
from dewpoint.engine.runtime import scheduler as S
from dewpoint.engine.runtime import size
from dewpoint.engine.runtime.activities import RunInput, SpillInput
from dewpoint.engine.runtime.ids import ITEM_CAP_MAX
from dewpoint.engine.runtime.scheduler import BatchOutcome, Instance, Scheduler
from dewpoint.engine.split import TRIGGER_INLINE
from tests.engine.runtime.support import program
from tests.support.graphs import G

ECHO, LOOP = "testkit.echo@1", "flow.loop@1"
CONVERTER = DataConverter.default.payload_converter
U = str(uuid.UUID(int=(1 << 128) - 1))
ISO = "2026-09-30T23:59:59.999999+00:00"
ROWS = ClaimRef("00000000-0000-4000-8000-000000000007")


def at_loop() -> tuple[Scheduler, Instance]:
    """A loop over a claimed list of 10,000 rows (a CSV's), in batches, between two steps."""
    g = G().node("a", ECHO).node("l", LOOP, {"items": [1]}).node("x", ECHO).node("after", ECHO)
    g.edge("a", "l").edge("l", "x", "body").edge("l", "after", "done")
    s = Scheduler(program(g), prefix=f"t:{U}:run:{U}")
    s.start()
    [a] = s.take_ready()
    s.succeed(a, {"value": "x" * 1_000})
    [loop] = s.take_ready()
    s.open_loop(loop, S.ItemsRef(ROWS.to_json(), ITEM_CAP_MAX), concurrency=10, stop_on_error=False, batch=100)
    return s, loop


def continued(s: Scheduler) -> RunInput:
    """The run's continued input, as `RunGraph` builds it: the scheduler's snapshot in its envelope, with the largest
    trigger a run starts with."""
    drained = {"at": ISO, "events": [99_999_999] * 2, "bytes": [999_999_999_999] * 2, "units": {"children": 100}}
    snapshot = {
        "snapshot_format": S.SNAPSHOT_FORMAT, "scheduler": s.to_json(check=True), "run_started_at": ISO,
        "deadline": ISO, "drained": drained, "timers": [], "loops": [[[], U, ISO, "activity"]],
    }  # fmt: skip
    trigger = {"rows": ROWS.to_json(), "row_count": ITEM_CAP_MAX, "note": "n" * (TRIGGER_INLINE - HANDLE_MAX)}
    return RunInput(U, U, U, trigger, snapshot=snapshot, iterations=ITEM_CAP_MAX)


def test_a_10_000_item_loop_holding_all_it_may_fits_a_continued_run_and_one_claim() -> None:
    s, loop = at_loop()
    each = S.LOOP_OUTPUT_MAX // ITEM_CAP_MAX - S.Collection.entry_bytes(9_999, "")  # a value's characters, at the cap
    values = ["v" * each] * 100
    for _ in range(ITEM_CAP_MAX // 100 - 1):
        [b] = s.take_batches()
        s.batch_done(loop, b.start, BatchOutcome(values, []))
    [last] = s.take_batches()  # the last batch is out: the loop holds 9,900 collected values
    s.give_back([], [], [last])
    s.take_settled()
    held = s.loops[loop].coll.bytes
    assert S.LOOP_OUTPUT_MAX * 0.98 < held <= S.LOOP_OUTPUT_MAX and s.live == s.recount()
    carried = size.encoded_bytes(continued(s), CONVERTER)
    print(f"\n10,000-item loop at its cap: collected {held:,} bytes, live {s.live:,}, continued input {carried:,}")
    assert carried <= size.SNAPSHOT_BYTES
    assert size.SNAPSHOT_BYTES - carried > 256 * 1024  # with room for the rest of a run's state
    [last] = s.take_batches()
    s.batch_done(loop, last.start, BatchOutcome(values, []))
    assert loop in s.loops and s.ended is None  # within the cap: it carries on
    [out] = s.take_outputs()
    [claim] = out.claims
    assert len(claim["value"]) == ITEM_CAP_MAX
    sent = size.encoded_bytes(SpillInput(out.claims, U, U, ""), CONVERTER)
    print(f"its collected list, sent to be claimed: {sent:,} bytes")
    assert sent <= size.PAYLOAD_BYTES
    s.output_claimed(loop)
    output = s.scopes[()].results["l"]["output"]
    assert ClaimRef.of(output["items"]) is not None and output["count"] == ITEM_CAP_MAX
    assert s.live < 4_096  # the loop's state left the workflow: a handle is what the run carries on with


def test_one_value_past_the_cap_fails_the_loop() -> None:
    s, loop = at_loop()
    each = S.LOOP_OUTPUT_MAX // ITEM_CAP_MAX
    for _ in range(ITEM_CAP_MAX // 100):
        if loop not in s.loops:
            break
        [b] = s.take_batches()
        s.batch_done(loop, b.start, BatchOutcome(["v" * each] * 100, []))
    assert s.ended is not None and s.ended.failure is not None
    assert s.ended.failure.code == S.LOOP_OUTPUT_TOO_LARGE
