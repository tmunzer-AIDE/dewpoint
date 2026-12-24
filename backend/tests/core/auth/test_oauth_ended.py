# SPDX-License-Identifier: Apache-2.0
"""Grants ended by something else (the MCP design §7.6): a member removed, a password set by someone else, the tenant's
passkey rule turned on. Whichever comes first, the change or a consent, no grant outlives the change. As the API's role
throughout."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text

from dewpoint.core.audit.service import record, verify_chain
from dewpoint.core.auth import oauth
from dewpoint.core.auth.users import PasswordPolicyError, set_password
from dewpoint.core.db import tenant_scope
from dewpoint.core.tenancy import service
from tests.core.auth.test_oauth import CLIENT, REDIRECT, Person, consent, new_person, rows, run, waiting

NEW = "copper-lantern-meadow-77"
type Change = Callable[[Any, Person, uuid.UUID], Awaitable[object]]


async def joins(owner: Any, person: Person, role: str = "editor") -> Person:
    """The person in another tenant too, new and theirs alone."""
    tenant = uuid.uuid4()
    await run(owner, "insert into tenants (id, name, slug) values (:t, 'T', :s)", t=tenant, s=tenant.hex[:12])
    await run(owner, "insert into memberships (tenant_id, user_id, role) values (:t, :u, :r)",
              t=tenant, u=person.user.id, r=role)  # fmt: skip
    return Person(tenant, person.user, person.session)


async def an_owner(owner: Any, settings: Any, tenant: uuid.UUID) -> uuid.UUID:
    actor = (await new_person(owner, settings, tenant=tenant)).user.id
    await run(owner, "update memberships set role = 'owner' where user_id = :u", u=actor)
    return actor


async def _removed(s: Any, person: Person, by: uuid.UUID) -> None:
    await tenant_scope(s, person.tenant)
    await service.remove_member(s, person.tenant, person.user.id, by)


async def _password_set(s: Any, person: Person, by: uuid.UUID) -> None:
    assert await set_password(s, person.user.id, NEW, by=by) is not None


async def _passkey_required(s: Any, person: Person, by: uuid.UUID) -> None:
    await tenant_scope(s, person.tenant)
    await service.set_require_passkey(s, person.tenant, True, by)


CHANGES = [
    (_removed, "member_removed", oauth.NotAMemberError),
    (_password_set, "password_set", oauth.SessionEndedError),
    (_passkey_required, "passkey_required", oauth.StepUpRequiredError),
]
each_change = pytest.mark.parametrize(("change", "reason", "refusal"), CHANGES, ids=[c[1] for c in CHANGES])


async def _in_its_own(api: Any, change: Change, person: Person, by: uuid.UUID) -> None:
    async with api() as s, s.begin():
        await change(s, person, by)


@each_change
async def test_a_change_waits_for_a_consent_then_ends_its_grant(
    change, reason, refusal, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    person = await new_person(owner_sessionmaker, api_settings)
    by = await an_owner(owner_sessionmaker, api_settings, person.tenant)
    async with api_sessionmaker() as s, s.begin():
        await oauth.create_grant(s, tenant_id=person.tenant, user=person.user, session=person.session,
                                 client=CLIENT, redirect_uri=REDIRECT, scopes=["read"], challenge="c",
                                 settings=api_settings)  # fmt: skip
        changing = asyncio.create_task(_in_its_own(api_sessionmaker, change, person, by))
        await waiting(owner_sessionmaker, 1)
    await changing
    (grant,) = await rows(owner_sessionmaker, "select end_reason, ended_by from oauth_grants")
    assert tuple(grant) == (reason, by)
    assert await rows(owner_sessionmaker, "select 1 from oauth_codes") == []


@each_change
async def test_a_consent_waits_for_a_change_then_is_refused(
    change, reason, refusal, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    person = await new_person(owner_sessionmaker, api_settings)
    by = await an_owner(owner_sessionmaker, api_settings, person.tenant)
    async with api_sessionmaker() as s, s.begin():
        await change(s, person, by)
        consenting = asyncio.create_task(consent(api_sessionmaker, person, api_settings))
        await waiting(owner_sessionmaker, 1)
    with pytest.raises(refusal):
        await consenting
    assert await rows(owner_sessionmaker, "select 1 from oauth_grants") == []


@each_change
async def test_a_consent_and_a_change_waiting_together_both_finish_and_the_grant_ends(
    change, reason, refusal, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    person = await new_person(owner_sessionmaker, api_settings)
    await consent(api_sessionmaker, person, api_settings)  # so that every change has a grant to end
    by = await an_owner(owner_sessionmaker, api_settings, person.tenant)
    async with owner_sessionmaker() as s, s.begin():
        await oauth.person_lock(s, person.user.id)
        consenting = asyncio.create_task(consent(api_sessionmaker, person, api_settings))
        await waiting(owner_sessionmaker, 1)  # first in line for the person's lock
        changing = asyncio.create_task(_in_its_own(api_sessionmaker, change, person, by))
        await waiting(owner_sessionmaker, 2)
    consented, changed = await asyncio.gather(consenting, changing, return_exceptions=True)
    assert (type(consented).__name__, changed) == ("Asked", None)  # a deadlock would have failed one of them
    assert {tuple(r) for r in await rows(owner_sessionmaker, "select end_reason from oauth_grants")} == {(reason,)}


async def test_the_three_changes_at_once_all_finish(owner_sessionmaker, api_sessionmaker, api_settings) -> None:
    """One person, with a grant in each of two tenants: neither the locks nor the audit chains form a cycle."""
    person = await new_person(owner_sessionmaker, api_settings)
    elsewhere = await joins(owner_sessionmaker, person)
    for where in (person, elsewhere):
        await consent(api_sessionmaker, where, api_settings)
    removes = await an_owner(owner_sessionmaker, api_settings, person.tenant)
    requires = await an_owner(owner_sessionmaker, api_settings, elsewhere.tenant)
    async with owner_sessionmaker() as s, s.begin():
        await oauth.person_lock(s, person.user.id)
        changes = [asyncio.create_task(_in_its_own(api_sessionmaker, *c)) for c in (
            (_removed, person, removes), (_passkey_required, elsewhere, requires), (_password_set, person, removes)
        )]  # fmt: skip
        await waiting(owner_sessionmaker, 3)
    await asyncio.gather(*changes)
    assert await rows(owner_sessionmaker, "select 1 from oauth_grants where ended_at is null") == []


async def test_a_password_set_ends_the_persons_grants_in_every_tenant_each_under_its_own_audit(
    owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    person = await new_person(owner_sessionmaker, api_settings)
    everywhere = [person, await joins(owner_sessionmaker, person), await joins(owner_sessionmaker, person)]
    colleague = await new_person(owner_sessionmaker, api_settings, tenant=person.tenant)
    for who in (*everywhere, colleague):
        await consent(api_sessionmaker, who, api_settings)
    admin = uuid.uuid4()
    async with api_sessionmaker() as s, s.begin():
        with pytest.raises(PasswordPolicyError):
            await set_password(s, person.user.id, "short", by=admin)
        assert await set_password(s, uuid.uuid4(), NEW, by=admin) is None
    assert await rows(owner_sessionmaker, "select 1 from oauth_grants where ended_at is not null") == []
    async with api_sessionmaker() as s, s.begin():
        await set_password(s, person.user.id, NEW, by=admin)
        await record(s, tenant_id=None, actor_id=admin, action="user.password_set")  # under no tenant again
        assert (await s.execute(text("select count(*) from oauth_grants"))).scalar_one() == 0
    ended = await rows(owner_sessionmaker, "select tenant_id, user_id, ended_by, end_reason from oauth_grants "
                       "where ended_at is not null")  # fmt: skip
    assert {tuple(g) for g in ended} == {(p.tenant, person.user.id, admin, "password_set") for p in everywhere}
    entries = await rows(owner_sessionmaker, "select scope, actor_id, details->>'reason' from audit_log "
                         "where action = 'oauth.grant.revoke' order by seq")  # fmt: skip
    assert [tuple(e) for e in entries] == [
        (str(t), admin, "password_set") for t in sorted(p.tenant for p in everywhere)
    ]
    async with owner_sessionmaker() as s:
        for where in everywhere:
            assert (await verify_chain(s, str(where.tenant))).ok


async def test_setting_the_passkey_rule_doesnt_hold_up_a_row_that_only_names_the_tenant(
    owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    person = await new_person(owner_sessionmaker, api_settings)
    newcomer = await new_person(owner_sessionmaker, api_settings)
    async with api_sessionmaker() as s, s.begin():
        await _passkey_required(s, person, person.user.id)
        async with owner_sessionmaker() as other, other.begin():
            await other.execute(text("set local lock_timeout = '1s'"))
            await other.execute(
                text("insert into memberships (tenant_id, user_id, role) values (:t, :u, 'viewer')"),
                {"t": person.tenant, "u": newcomer.user.id},
            )
