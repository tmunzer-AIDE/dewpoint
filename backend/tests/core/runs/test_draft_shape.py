# SPDX-License-Identifier: Apache-2.0
"""What a draft snapshot's request and run may be: a simulation, of the draft or of one step; or live, only for one
step. The database refuses a live run of a whole draft, whatever wrote the row."""

import uuid
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError

from tests.core.retention.support import count, snapshot, sql, tenant

REQUEST = (
    "insert into run_requests (id, tenant_id, workflow_id, draft_snapshot_id, draft_revision, target_step_id, source, "
    "mode, idempotency_key, digest, digest_key_version, status, reason, ended_at) "
    "values (:i, :t, :w, :snap, 1, :target, 'manual', :m, :k, :d, 1, 'refused', 'r', now())"
)
RUN = (
    "insert into runs (id, tenant_id, workflow_id, draft_snapshot_id, target_step_id, mode, status) "
    "values (:i, :t, :w, :snap, :target, :m, 'running')"
)


async def _insert(owner: Any, statement: str, ctx: dict[str, Any], snap: uuid.UUID, mode: str, target: Any) -> None:
    await sql(owner, statement, i=uuid.uuid4(), t=ctx["t"], w=ctx["w"], snap=snap, target=target, m=mode,
              k=uuid.uuid4().hex, d=b"\x00" * 32)  # fmt: skip


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [(REQUEST, "run_requests_draft_shape"), (RUN, "runs_draft_shape")],
    ids=["request", "run"],
)
async def test_a_draft_runs_live_only_as_one_step(owner_sessionmaker, statement: str, constraint: str) -> None:
    ctx = await tenant(owner_sessionmaker)
    snap = await snapshot(owner_sessionmaker, ctx)
    step = uuid.uuid4()
    await _insert(owner_sessionmaker, statement, ctx, snap, "simulate", None)
    await _insert(owner_sessionmaker, statement, ctx, snap, "simulate", step)
    await _insert(owner_sessionmaker, statement, ctx, snap, "live", step)
    with pytest.raises(IntegrityError, match=constraint):
        await _insert(owner_sessionmaker, statement, ctx, snap, "live", None)


# A published version's row or a draft's, saying whether a write was confirmed.
CONFIRMED_REQUEST = (
    "insert into run_requests (id, tenant_id, workflow_id, workflow_version_id, draft_snapshot_id, draft_revision, "
    "target_step_id, source, mode, idempotency_key, digest, digest_key_version, status, reason, ended_at, "
    "write_confirmed) values (:i, :t, :w, :v, :snap, :rev, :target, 'manual', :m, :k, :d, 1, 'refused', 'r', now(), "
    ":c)"
)
CONFIRMED_RUN = (
    "insert into runs (id, tenant_id, workflow_id, workflow_version_id, draft_snapshot_id, target_step_id, mode, "
    "status, write_confirmed) values (:i, :t, :w, :v, :snap, :target, :m, 'running', :c)"
)


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [(CONFIRMED_REQUEST, "run_requests_draft_shape"), (CONFIRMED_RUN, "runs_draft_shape")],
    ids=["request", "run"],
)
async def test_only_a_drafts_live_step_records_a_confirmed_write(
    owner_sessionmaker, statement: str, constraint: str
) -> None:
    ctx = await tenant(owner_sessionmaker)
    snap = await snapshot(owner_sessionmaker, ctx)
    step = uuid.uuid4()

    async def insert(*, snap: uuid.UUID | None, mode: str, target: uuid.UUID | None) -> None:
        await sql(owner_sessionmaker, statement, i=uuid.uuid4(), t=ctx["t"], w=ctx["w"], snap=snap,
                  v=None if snap else ctx["v"], rev=1 if snap else None, target=target, m=mode, c=True,
                  k=uuid.uuid4().hex, d=b"\x00" * 32)  # fmt: skip

    await insert(snap=snap, mode="live", target=step)
    with pytest.raises(IntegrityError, match=constraint):
        await insert(snap=None, mode="live", target=None)
    with pytest.raises(IntegrityError, match=constraint):
        await insert(snap=snap, mode="simulate", target=step)


@pytest.mark.parametrize(("statement", "table"), [(REQUEST, "run_requests"), (RUN, "runs")], ids=["request", "run"])
async def test_a_write_is_unconfirmed_unless_the_row_says_so(owner_sessionmaker, statement: str, table: str) -> None:
    ctx = await tenant(owner_sessionmaker)
    snap = await snapshot(owner_sessionmaker, ctx)
    await _insert(owner_sessionmaker, statement, ctx, snap, "live", uuid.uuid4())
    assert await count(owner_sessionmaker, f"select count(*) from {table} where write_confirmed is false") == 1  # noqa: S608
