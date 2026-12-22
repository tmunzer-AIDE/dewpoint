# SPDX-License-Identifier: Apache-2.0
"""A sweep's counts per tenant and an audit chain's checkpoints hold a tenant's rows: they force row-level security
scoped to that tenant. The platform's own tables hold no tenant's rows and have no policies: their grants are their
boundary."""

import uuid
from typing import Any

from sqlalchemy import text

from dewpoint.core.db import tenant_scope
from tests.support.workflows import seed_workflow

SCOPED = {  # table: the column naming its tenant
    "retention_sweep_tenants": "tenant_id", "audit_checkpoints": "scope",
}  # fmt: skip
PLATFORM = ("retention_sweeps", "run_duration_limits", "tick_cutover")
READS = {  # what each role reads of them
    "api": ("audit_checkpoints",),
    "retention": ("retention_sweep_tenants",),
}


async def test_the_new_tables_holding_a_tenants_rows_force_row_level_security(owner_sessionmaker) -> None:
    async with owner_sessionmaker() as s:
        query = text("select relname from pg_class where relname = any(:t) and relrowsecurity and relforcerowsecurity")
        forced = set((await s.execute(query, {"t": list(SCOPED)})).scalars())
    assert forced == set(SCOPED)


async def test_the_platform_tables_hold_no_tenants_rows(owner_sessionmaker) -> None:
    """The documented exceptions: no column names a tenant, so there's nothing to scope."""
    async with owner_sessionmaker() as s:
        query = text("select table_name, column_name from information_schema.columns where table_name = any(:t)")
        columns = (await s.execute(query, {"t": list(PLATFORM)})).all()
    assert {table for table, _ in columns} == set(PLATFORM)
    assert [c for c in columns if c.column_name in ("tenant_id", "scope")] == []


async def _rows(owner: Any) -> uuid.UUID:
    """A tenant with a row in each of the tables."""
    tenant, _, _ = await seed_workflow(owner)
    async with owner() as s, s.begin():
        sweep = (await s.execute(text("insert into retention_sweeps default values returning id"))).scalar_one()
        await s.execute(text("insert into retention_sweep_tenants (sweep_id, tenant_id) values (:s, :t)"),
                        {"s": sweep, "t": tenant})  # fmt: skip
        await s.execute(text("insert into audit_checkpoints (scope, seq, hash, sink, sink_ref) "
                             "values (:t, 1, '\\x00', 'file', 'r')"), {"t": str(tenant)})  # fmt: skip
    return tenant


async def test_each_role_reads_only_its_tenants_lifecycle_rows(
    owner_sessionmaker, api_sessionmaker, retention_sessionmaker
) -> None:
    a, b = await _rows(owner_sessionmaker), await _rows(owner_sessionmaker)
    for role, maker in (("api", api_sessionmaker), ("retention", retention_sessionmaker)):
        for table in READS[role]:
            column = SCOPED[table]
            async with maker() as s, s.begin():
                unscoped = (await s.execute(text(f"select count(*) from {table}"))).scalar_one()  # noqa: S608
                await tenant_scope(s, a)
                seen = set((await s.execute(text(f"select {column}::text from {table}"))).scalars())  # noqa: S608
            assert (role, table, unscoped, seen) == (role, table, 0, {str(a)})
    assert b != a


async def test_a_role_scoped_to_one_tenant_writes_none_of_anothers(owner_sessionmaker, retention_sessionmaker) -> None:
    a, b = await _rows(owner_sessionmaker), await _rows(owner_sessionmaker)
    async with retention_sessionmaker() as s, s.begin():
        await tenant_scope(s, a)
        counted = await s.execute(text("update retention_sweep_tenants set runs = runs + 1 where tenant_id = :t"),
                                  {"t": b})  # fmt: skip
    assert counted.rowcount == 0  # type: ignore[attr-defined]


async def test_the_retention_process_reads_a_sweeps_tenants_across_tenants_only_as_ids_and_counts(
    owner_sessionmaker, retention_sessionmaker
) -> None:
    a, b = await _rows(owner_sessionmaker), await _rows(owner_sessionmaker)
    async with owner_sessionmaker() as s, s.begin():
        sweep = (await s.execute(text("select max(sweep_id) from retention_sweep_tenants"))).scalar_one()
        await s.execute(text("update retention_sweep_tenants set audited_at = now(), runs = 3 where tenant_id = :b"),
                        {"b": b})  # fmt: skip
        await s.execute(text("update retention_sweep_tenants set sweep_id = :s"), {"s": sweep})
    async with retention_sessionmaker() as s:
        unaudited = list((await s.execute(text("select retention_sweep_unaudited(:s)"), {"s": sweep})).scalars())
        summary = (await s.execute(text("select * from retention_sweep_summary(:s)"), {"s": sweep})).one()
    assert unaudited == [a]
    assert tuple(summary) == (1, 1, False, 0.0)


async def test_an_old_sweeps_record_still_takes_its_tenants_counts_with_it(
    owner_sessionmaker, retention_sessionmaker
) -> None:
    """The key's cascade runs as the table's owner: the tenant scope doesn't hold it."""
    tenant, _, _ = await seed_workflow(owner_sessionmaker)
    async with owner_sessionmaker() as s, s.begin():
        sweep = (await s.execute(text("insert into retention_sweeps (started_at, ended_at, succeeded) values "
                                      "(now() - interval '40 days', now() - interval '40 days', true) returning id"))
                 ).scalar_one()  # fmt: skip
        await s.execute(text("insert into retention_sweep_tenants (sweep_id, tenant_id, audited_at) "
                             "values (:s, :t, now())"), {"s": sweep, "t": tenant})  # fmt: skip
    async with retention_sessionmaker() as s, s.begin():
        await s.execute(text("delete from retention_sweeps where ended_at < now() - interval '30 days'"))
    async with owner_sessionmaker() as s:
        left = (await s.execute(text("select count(*) from retention_sweep_tenants"))).scalar_one()
    assert left == 0
