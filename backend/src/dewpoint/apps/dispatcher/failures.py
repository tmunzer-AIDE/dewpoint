# SPDX-License-Identifier: Apache-2.0
"""Bounded retry for a deterministic per-item failure: an item's consecutive unexpected failures, counted for one kind
of work, so a hold on one kind never stops
another's work on the same item. A reconciliation's are counted by its request's phase (starting, open, slot): a
request that moved on starts its next phase's count afresh.

After a failure the item waits 1, 2, 4, 8, 16 and then 30 minutes; the 7th consecutive one, about 61 minutes after the
first, holds it, alerting once: no pass takes it again until its row in `work_failures` is deleted (by hand, or with the
item once it settles another way, a cancel say). A success clears its kind's count. What isn't a failure
of the item is never counted: a database or network outage, an uncertain Temporal answer (each keeps its own handling),
and a confirmed refusal or an event's own failure, which the item's attempts count. A failure's record keeps the
error's type, never its text. Of Temporal's answers, only a refusal of this item (an invalid argument, a failed
precondition) counts: an authorizer's or its own fault would hold every item alike."""

import uuid
from collections.abc import Iterable
from datetime import timedelta

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.service import RPCError, RPCStatusCode

from dewpoint.core.db import tenant_scope, unavailable

log = structlog.get_logger("dewpoint.dispatcher")

DISPATCH, CANCEL, MATCH, SUBRUN = "dispatch", "cancel", "match", "subrun"
RECONCILE = {"starting": "reconcile_starting", "open": "reconcile_open", "slot": "reconcile_slot"}
BOUND = 7
DELAYS = tuple(timedelta(minutes=m) for m in (1, 2, 4, 8, 16, 30))  # after the 1st to the 6th
# What Temporal says of this item alone: anything else it answers (not answering, too late, an authorizer's or its own
# fault) is the platform's or uncertain, and holds no item
REFUSED = frozenset({RPCStatusCode.INVALID_ARGUMENT, RPCStatusCode.FAILED_PRECONDITION, RPCStatusCode.OUT_OF_RANGE,
                     RPCStatusCode.ALREADY_EXISTS})  # fmt: skip

_FAILED = text(
    "INSERT INTO work_failures AS f (tenant_id, kind, item_id, errors, last_error, due_at) "
    "VALUES (:t, :k, :i, 1, :e, statement_timestamp() + make_interval(secs => :first)) "
    "ON CONFLICT (tenant_id, item_id, kind) DO UPDATE SET errors = f.errors + 1, last_error = EXCLUDED.last_error, "
    "due_at = statement_timestamp() + make_interval(secs => (CAST(:delays AS float8[]))[least(f.errors + 1, :n)]), "
    "held_at = CASE WHEN f.errors + 1 >= :bound THEN coalesce(f.held_at, statement_timestamp()) END "
    "RETURNING errors"
)
_CLEARED = text("SELECT work_failures_clear(:k, :t, :i)")  # by tenant and item, across tenants
SETTLED = 500  # settled items' counts cleared a cycle, at most
_SETTLED = text("SELECT work_settled_clear(:n)")


def counted(e: BaseException) -> bool:
    """Whether `e` is a failure of the item's own: a bug, anything unclassified, or Temporal refusing this item."""
    if unavailable(e) or isinstance(e, TimeoutError):
        return False
    return e.status in REFUSED if isinstance(e, RPCError) else True


async def failed(
    sessionmaker: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, kind: str, item_id: uuid.UUID,
    error: BaseException,
) -> None:  # fmt: skip
    """`error` stopped `kind`'s work on the item: counted, in a transaction of its own, if it's the item's own."""
    if not counted(error):
        return
    seconds = [d.total_seconds() for d in DELAYS]
    try:
        async with sessionmaker() as s, s.begin():
            await tenant_scope(s, tenant_id)
            errors: int = (await s.execute(_FAILED, {"t": tenant_id, "k": kind, "i": item_id, "e": type(error).__name__,
                                                "first": seconds[0], "delays": seconds, "n": len(seconds),
                                                "bound": BOUND})).scalar_one()  # fmt: skip
    except (DBAPIError, OSError) as e:  # in the item's own handler: never ends the pass
        log.error("failure_unrecorded", kind=kind, item_id=str(item_id), error=type(e).__name__)
        return
    if errors == BOUND:
        log.error(f"{kind}_held", tenant_id=str(tenant_id), item_id=str(item_id), errors=errors,
                  error=type(error).__name__)  # fmt: skip


async def cleared(
    sessionmaker: async_sessionmaker[AsyncSession], kinds: Iterable[str], done: Iterable[tuple[uuid.UUID, uuid.UUID]]
) -> None:  # fmt: skip
    """`kinds`' work succeeded on each `(tenant, item)` of a pass: their counts go, in one statement (none for none)."""
    pairs = list(done)
    if not pairs:
        return
    try:
        async with sessionmaker() as s, s.begin():
            await s.execute(_CLEARED, {"k": list(kinds), "t": [t for t, _ in pairs], "i": [i for _, i in pairs]})
    except (DBAPIError, OSError) as e:  # a count left over: the next success clears it
        log.error("failures_uncleared", kinds=list(kinds), error=type(e).__name__)


async def settled(sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    """The failure counts and holds of items that have settled (a request no longer queued, a run that ended),
    cleared: how many. The database failing clears none: the next cycle does."""
    try:
        async with sessionmaker() as s, s.begin():
            return int((await s.execute(_SETTLED, {"n": SETTLED})).scalar_one())
    except (DBAPIError, OSError) as e:
        log.error("settled_entries_uncleared", error=type(e).__name__)
        return 0
