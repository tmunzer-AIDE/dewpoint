# SPDX-License-Identifier: Apache-2.0
"""OAuth grants (the MCP design §7.4, §7.5, §9): one consent, its single-use code, its hour-long access tokens and its
rotating refresh tokens, each stored as a digest; a value presented twice ends the grant for good, even though the
answer is an error; and every ending is audited once. As the API's role throughout."""

import asyncio
import base64
import dataclasses
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import text

from dewpoint.core.audit.service import verify_chain
from dewpoint.core.auth import oauth
from dewpoint.core.auth.sessions import create_session
from dewpoint.core.auth.users import create_user
from dewpoint.core.db import tenant_scope, user_scope
from dewpoint.core.models.identity import AuthSession, User

REDIRECT = "http://localhost:33418/callback"
CLIENT = oauth.Client(id="https://agent.example/client.json", name="Test agent", host="agent.example",
                      redirect_uris=("http://localhost/callback",))  # fmt: skip
RESOURCE = "https://testserver/mcp"


@dataclass(frozen=True)
class Person:
    tenant: uuid.UUID
    user: User
    session: AuthSession


@dataclass(frozen=True)
class Asked:
    code: str
    verifier: str


async def new_person(owner: Any, settings: Any, *, tenant: uuid.UUID | None = None, require_passkey: bool = False,
                     methods: tuple[str, ...] = ("password", "totp")) -> Person:  # fmt: skip
    async with owner() as s, s.begin():
        user = await create_user(s, email=f"{uuid.uuid4().hex[:10]}@corp.test", password="violet-otter-canyon-42")
        if tenant is None:
            tenant = uuid.uuid4()
            await s.execute(text("insert into tenants (id, name, slug, require_passkey) values (:t, 'T', :s, :p)"),
                            {"t": tenant, "s": tenant.hex[:12], "p": require_passkey})  # fmt: skip
        await s.execute(text("insert into memberships (tenant_id, user_id, role) values (:t, :u, 'editor')"),
                        {"t": tenant, "u": user.id})  # fmt: skip
        session, _ = await create_session(s, user_id=user.id, state="active", methods=list(methods), settings=settings,
                                          ip=None, user_agent=None)  # fmt: skip
    return Person(tenant, user, session)


@pytest.fixture
async def person(owner_sessionmaker, api_settings) -> Person:
    return await new_person(owner_sessionmaker, api_settings)


async def run(owner: Any, statement: str, **params: Any) -> None:
    async with owner() as s, s.begin():
        await s.execute(text(statement), params)


async def rows(owner: Any, statement: str, **params: Any) -> list[Any]:
    async with owner() as s:
        return list((await s.execute(text(statement), params)).all())


async def only_grant(owner: Any) -> Any:
    (grant,) = await rows(owner, "select * from oauth_grants")
    return grant


async def consent(api: Any, person: Person, settings: Any, *, scopes: tuple[str, ...] = ("read", "draft"),
                  client: oauth.Client = CLIENT, redirect_uri: str = REDIRECT) -> Asked:  # fmt: skip
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    async with api() as s, s.begin():
        code = await oauth.create_grant(s, tenant_id=person.tenant, user=person.user, session=person.session,
                                        client=client, redirect_uri=redirect_uri, scopes=scopes, challenge=challenge,
                                        settings=settings)  # fmt: skip
    return Asked(code, verifier)


async def redeem(api: Any, asked: Asked, settings: Any, **other: Any) -> oauth.Tokens:
    fields = {"code": asked.code, "verifier": asked.verifier, "client_id": CLIENT.id, "redirect_uri": REDIRECT,
              "resource": RESOURCE, **other}  # fmt: skip
    async with api() as s, s.begin():
        return await oauth.redeem_code(s, settings=settings, **fields)


async def refresh(api: Any, value: str, settings: Any, client_id: str = CLIENT.id) -> oauth.Tokens:
    async with api() as s, s.begin():
        return await oauth.refresh(s, refresh_token=value, client_id=client_id, settings=settings)


async def resolve(api: Any, value: str) -> Any:
    async with api() as s, s.begin():
        return await oauth.resolve(s, value)


async def connected(api: Any, person: Person, settings: Any, **asked: Any) -> oauth.Tokens:
    return await redeem(api, await consent(api, person, settings, **asked), settings)


async def test_a_consent_becomes_tokens_that_act_as_the_person_and_rotate(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    assert tokens.access.startswith("dwpoa_") and tokens.refresh.startswith("dwpor_")
    assert (tokens.expires_in, tokens.scopes) == (3600, ("read", "draft"))
    principal = await resolve(api_sessionmaker, tokens.access)
    grant = await only_grant(owner_sessionmaker)
    assert (principal.kind, principal.user.id, principal.session) == ("oauth", person.user.id, None)
    assert (principal.grant_id, principal.tenant_id) == (grant.id, person.tenant)
    assert (principal.scopes, principal.client) == (("read", "draft"), "Test agent")
    assert (grant.client_id, grant.client_host, grant.redirect_host) == (CLIENT.id, "agent.example", "localhost")
    assert (grant.expires_at - grant.created_at).days == 365

    renewed = await refresh(api_sessionmaker, tokens.refresh, api_settings)
    assert len({tokens.access, tokens.refresh, renewed.access, renewed.refresh}) == 4
    assert renewed.scopes == tokens.scopes
    assert (await resolve(api_sessionmaker, renewed.access)).grant_id == grant.id
    with pytest.raises(oauth.InvalidGrantError):
        await refresh(api_sessionmaker, tokens.refresh, api_settings)


@pytest.mark.parametrize(
    "other",
    [
        {"verifier": secrets.token_urlsafe(48)},
        {"client_id": "https://other.example/client.json"},
        {"redirect_uri": "http://localhost:1/callback"},
        {"resource": "https://testserver"},
        {"resource": ""},
    ],
    ids=["verifier", "client", "redirect", "resource", "no resource"],
)
async def test_a_code_is_refused_unless_everything_it_was_bound_to_matches(
    other: dict[str, str], person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    asked = await consent(api_sessionmaker, person, api_settings)
    with pytest.raises(oauth.InvalidGrantError):
        await redeem(api_sessionmaker, asked, api_settings, **other)
    assert await rows(owner_sessionmaker, "select 1 from oauth_tokens") == []
    assert (await only_grant(owner_sessionmaker)).ended_at is None
    await redeem(api_sessionmaker, asked, api_settings)  # a refusal didn't spend it


async def test_a_code_older_than_a_minute_and_an_unknown_one_are_refused(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    asked = await consent(api_sessionmaker, person, api_settings)
    (left,) = await rows(owner_sessionmaker, "select extract(epoch from expires_at - now()) as s from oauth_codes")
    assert 50 < left.s <= 60
    await run(owner_sessionmaker, "update oauth_codes set expires_at = expires_at - interval '61 seconds'")
    for tried in (asked, Asked(secrets.token_urlsafe(32), asked.verifier)):
        with pytest.raises(oauth.InvalidGrantError):
            await redeem(api_sessionmaker, tried, api_settings)


async def _refused_then_rolled_back(api: Any, call: Any) -> None:
    async with api() as s:
        with pytest.raises(oauth.InvalidGrantError):
            await call(s)
        await s.rollback()


async def test_a_code_redeemed_twice_ends_its_grant_though_the_caller_rolls_back(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    asked = await consent(api_sessionmaker, person, api_settings)
    tokens = await redeem(api_sessionmaker, asked, api_settings)
    await _refused_then_rolled_back(api_sessionmaker, lambda s: oauth.redeem_code(
        s, code=asked.code, verifier="another", client_id=CLIENT.id, redirect_uri=REDIRECT, resource=RESOURCE,
        settings=api_settings))  # fmt: skip
    grant = await only_grant(owner_sessionmaker)
    assert (grant.end_reason, grant.ended_at is not None, grant.ended_by) == ("code_reuse", True, None)
    assert await resolve(api_sessionmaker, tokens.access) is None
    with pytest.raises(oauth.InvalidGrantError):
        await refresh(api_sessionmaker, tokens.refresh, api_settings)


async def test_a_spent_refresh_token_presented_again_ends_its_grant_though_the_caller_rolls_back(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    first = await connected(api_sessionmaker, person, api_settings)
    second = await refresh(api_sessionmaker, first.refresh, api_settings)
    await _refused_then_rolled_back(api_sessionmaker, lambda s: oauth.refresh(
        s, refresh_token=first.refresh, client_id=CLIENT.id, settings=api_settings))  # fmt: skip
    assert (await only_grant(owner_sessionmaker)).end_reason == "refresh_reuse"
    assert await resolve(api_sessionmaker, second.access) is None
    with pytest.raises(oauth.InvalidGrantError):
        await refresh(api_sessionmaker, second.refresh, api_settings)
    assert await rows(owner_sessionmaker, "select 1 from oauth_tokens union all select 1 from oauth_codes") == []


async def waiting(owner: Any, count: int) -> None:
    """Until `count` connections wait for a lock: a row's, or an advisory one."""
    waits = "select 1 from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
    async with asyncio.timeout(10):
        while len(await rows(owner, waits)) < count:  # noqa: ASYNC110  # another connection's wait: no event
            await asyncio.sleep(0.01)


async def both_at_once(owner: Any, call: Any) -> list[str]:
    """Two of `call`, each held at the grant's row until both are there; what each came to."""
    async with owner() as s, s.begin():
        await s.execute(text("select 1 from oauth_grants where ended_at is null for update"))
        tasks = [asyncio.create_task(call()) for _ in range(2)]
        await waiting(owner, 2)
    return sorted(type(r).__name__ for r in await asyncio.gather(*tasks, return_exceptions=True))


async def test_a_code_or_a_refresh_token_used_twice_at_once_is_used_once(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    asked = await consent(api_sessionmaker, person, api_settings)
    results = await both_at_once(owner_sessionmaker, lambda: redeem(api_sessionmaker, asked, api_settings))
    assert results == ["InvalidGrantError", "Tokens"]
    assert (await only_grant(owner_sessionmaker)).end_reason == "code_reuse"
    await run(owner_sessionmaker, "delete from oauth_grants")
    tokens = await connected(api_sessionmaker, person, api_settings)
    results = await both_at_once(owner_sessionmaker, lambda: refresh(api_sessionmaker, tokens.refresh, api_settings))
    assert results == ["InvalidGrantError", "Tokens"]
    assert (await only_grant(owner_sessionmaker)).end_reason == "refresh_reuse"


async def test_a_spent_refresh_token_ends_its_grant_however_late_it_is_presented(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    first = await connected(api_sessionmaker, person, api_settings)
    second = await refresh(api_sessionmaker, first.refresh, api_settings)
    aged = "update oauth_tokens set expires_at = expires_at - interval '31 days' where digest = :d"
    await run(owner_sessionmaker, aged, d=hashlib.sha256(first.refresh.encode()).digest())
    third = await refresh(api_sessionmaker, second.refresh, api_settings)  # which clears its grant's expired values
    async with api_sessionmaker() as s, s.begin():
        await oauth.purge_expired(s)
    with pytest.raises(oauth.InvalidGrantError):
        await refresh(api_sessionmaker, first.refresh, api_settings)
    assert (await only_grant(owner_sessionmaker)).end_reason == "refresh_reuse"
    assert await resolve(api_sessionmaker, third.access) is None


async def test_a_code_just_spent_survives_the_purge_and_still_ends_its_grant(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    asked = await consent(api_sessionmaker, person, api_settings)
    await redeem(api_sessionmaker, asked, api_settings)
    async with api_sessionmaker() as s, s.begin():
        assert await oauth.purge_expired(s) == 0
    with pytest.raises(oauth.InvalidGrantError):
        await redeem(api_sessionmaker, asked, api_settings)
    assert (await only_grant(owner_sessionmaker)).end_reason == "code_reuse"


async def test_a_grant_ended_while_its_token_was_being_resolved_resolves_to_nobody(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    grant = await only_grant(owner_sessionmaker)
    async with api_sessionmaker() as s, s.begin():
        await tenant_scope(s, person.tenant)
        await oauth.end_grant(s, grant.id, by=None, reason="disconnected")
        resolving = asyncio.create_task(resolve(api_sessionmaker, tokens.access))
        await waiting(owner_sessionmaker, 1)  # it read the grant as live, and waits to touch it
    assert await resolving is None
    assert (await only_grant(owner_sessionmaker)).last_used_at is None


async def test_a_refresh_token_is_refused_to_another_client_and_an_access_token_never_refreshes(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    with pytest.raises(oauth.InvalidGrantError):
        await refresh(api_sessionmaker, tokens.refresh, api_settings, client_id="https://other.example/client.json")
    with pytest.raises(oauth.InvalidGrantError):
        await refresh(api_sessionmaker, tokens.access, api_settings)
    assert (await only_grant(owner_sessionmaker)).ended_at is None


@pytest.mark.parametrize(
    "aged",
    [
        "update oauth_tokens set expires_at = expires_at - interval '30 days 1 second' where kind = 'refresh'",
        "update oauth_grants set created_at = created_at - interval '365 days', "
        "expires_at = expires_at - interval '365 days'",
    ],
    ids=["unused for 30 days", "a year old"],
)
async def test_an_idle_refresh_token_and_a_year_old_grant_are_refused_and_the_grant_ends(
    aged: str, person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    await run(owner_sessionmaker, aged)
    async with api_sessionmaker() as s, s.begin():
        await oauth.purge_expired(s)  # another client's request purges first: the ending is still noticed
    await _refused_then_rolled_back(api_sessionmaker, lambda s: oauth.refresh(
        s, refresh_token=tokens.refresh, client_id=CLIENT.id, settings=api_settings))  # fmt: skip
    assert (await only_grant(owner_sessionmaker)).end_reason == "expired"


async def test_nothing_outlives_its_grants_year(person, owner_sessionmaker, api_sessionmaker, api_settings) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    await run(owner_sessionmaker, "update oauth_grants set expires_at = now() + interval '10 minutes'")
    renewed = await refresh(api_sessionmaker, tokens.refresh, api_settings)
    assert 0 < renewed.expires_in <= 600
    lasting = await rows(owner_sessionmaker, "select t.expires_at <= g.expires_at from oauth_tokens t join "
                         "oauth_grants g on g.id = t.grant_id where t.digest in (:a, :r)",
                         a=hashlib.sha256(renewed.access.encode()).digest(),
                         r=hashlib.sha256(renewed.refresh.encode()).digest())  # fmt: skip
    assert [tuple(r) for r in lasting] == [(True,), (True,)]
    await run(owner_sessionmaker, "update oauth_grants set expires_at = now()")
    assert await resolve(api_sessionmaker, tokens.access) is None


async def test_an_access_token_lasts_an_hour(person, owner_sessionmaker, api_sessionmaker, api_settings) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    aged = "update oauth_tokens set expires_at = expires_at - cast(:by as interval) where kind = 'access'"
    await run(owner_sessionmaker, aged.replace(":by", "'59 minutes'"))
    assert await resolve(api_sessionmaker, tokens.access) is not None
    await run(owner_sessionmaker, aged.replace(":by", "'1 minute'"))
    assert await resolve(api_sessionmaker, tokens.access) is None


async def test_no_other_value_resolves(person, owner_sessionmaker, api_sessionmaker, api_settings) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    for value in ("", "garbage", "dwpoa_", "dwpoa_garbage", tokens.refresh, tokens.access + "x"):
        assert await resolve(api_sessionmaker, value) is None


async def test_a_deactivated_persons_agent_stops_at_once(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    async with api_sessionmaker() as s:  # one session throughout: the person is read again on every call
        assert (await oauth.resolve(s, tokens.access)) is not None
        await s.commit()
        await run(owner_sessionmaker, "update users set is_active = false where id = :u", u=person.user.id)
        assert await oauth.resolve(s, tokens.access) is None
    with pytest.raises(oauth.InvalidGrantError):
        await refresh(api_sessionmaker, tokens.refresh, api_settings)


async def test_last_used_moves_at_most_once_a_minute(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    assert (await only_grant(owner_sessionmaker)).last_used_at is None
    await resolve(api_sessionmaker, tokens.access)
    first = (await only_grant(owner_sessionmaker)).last_used_at
    await resolve(api_sessionmaker, tokens.access)
    assert first is not None and (await only_grant(owner_sessionmaker)).last_used_at == first
    await run(owner_sessionmaker, "update oauth_grants set last_used_at = last_used_at - interval '61 seconds'")
    await resolve(api_sessionmaker, tokens.access)
    assert (await only_grant(owner_sessionmaker)).last_used_at > first


async def test_a_long_client_name_is_cut(person, owner_sessionmaker, api_sessionmaker, api_settings) -> None:
    long = dataclasses.replace(CLIENT, name="n" * 300)
    tokens = await connected(api_sessionmaker, person, api_settings, client=long)
    assert (await resolve(api_sessionmaker, tokens.access)).client == "n" * 100
    ((stored, audited),) = await rows(owner_sessionmaker, "select g.client_name, l.details->>'client' "
                                      "from oauth_grants g, audit_log l")  # fmt: skip
    assert stored == audited == "n" * 100


@pytest.mark.parametrize(
    "other",
    [{"name": "Test\x00"}, {"name": "Test\nagent"}, {"name": "Test\x7f"}, {"name": "Test\x85"}, {"host": "a\r.example"},
     {"host": "a" * 101}, {"id": "https://a.example/\x1b"}],
    ids=["NUL", "newline", "DEL", "C1", "host", "long host", "id"],
)  # fmt: skip
async def test_a_client_whose_facts_would_mislead_a_reader_is_refused(
    other: dict[str, str], person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    with pytest.raises(ValueError, match="client"):
        await consent(api_sessionmaker, person, api_settings, client=dataclasses.replace(CLIENT, **other))
    assert await rows(owner_sessionmaker, "select 1 from oauth_grants") == []


async def test_nothing_stored_holds_a_value_in_clear(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    asked = await consent(api_sessionmaker, person, api_settings)
    tokens = await redeem(api_sessionmaker, asked, api_settings)
    renewed = await refresh(api_sessionmaker, tokens.refresh, api_settings)
    values = (asked.code, asked.verifier, tokens.access, tokens.refresh, renewed.access, renewed.refresh)
    for table, expected in (("oauth_codes", 1), ("oauth_tokens", 4), ("oauth_grants", 1), ("audit_log", 1)):
        found = await rows(owner_sessionmaker, f"select * from {table}")
        assert len(found) == expected, table
        for row in found:
            for column in row:
                stored = bytes(column) if isinstance(column, (bytes, memoryview)) else str(column).encode()
                assert not any(v.encode() in stored or v[6:].encode() in stored for v in values), table
    digests = {bytes(d) for (d,) in await rows(owner_sessionmaker, "select digest from oauth_tokens")}
    assert digests == {hashlib.sha256(v.encode()).digest() for v in values[2:]}


@pytest.mark.parametrize(
    ("asked", "granted"),
    [((), ("read",)), (("run",), ("read", "run")), (("run", "draft", "admin", "run"), ("read", "draft", "run"))],
)
async def test_a_grant_always_reads_and_holds_known_scopes_only(
    asked: tuple[str, ...], granted: tuple[str, ...], person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    assert (await connected(api_sessionmaker, person, api_settings, scopes=asked)).scopes == granted
    assert tuple((await only_grant(owner_sessionmaker)).scopes) == granted


@pytest.mark.parametrize(
    ("redirect_uri", "host"),
    [
        ("https://agent.example/cb", "agent.example"),
        ("https://agent.example:443/cb", "agent.example"),
        ("https://agent.example:8443/cb", "agent.example:8443"),
        ("https://[2001:db8::1]/cb", "[2001:db8::1]"),
        ("https://[2001:db8::1]:8443/cb", "[2001:db8::1]:8443"),
        ("https://localhost:8443/cb", "localhost:8443"),
        ("http://localhost:33418/cb", "localhost"),
        ("http://127.0.0.1:33418/cb", "127.0.0.1"),
        ("http://[::1]:33418/cb", "[::1]"),
    ],
)
async def test_a_grant_keeps_the_host_it_answers_to_with_its_port_unless_that_varies(
    redirect_uri, host, person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    await consent(api_sessionmaker, person, api_settings, redirect_uri=redirect_uri)
    assert (await only_grant(owner_sessionmaker)).redirect_host == host


async def test_consent_reads_the_membership_the_session_and_the_passkey_rule_again(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    outsider = await new_person(owner_sessionmaker, api_settings)
    with pytest.raises(oauth.NotAMemberError):
        await consent(api_sessionmaker, Person(person.tenant, outsider.user, outsider.session), api_settings)
    with pytest.raises(oauth.SessionEndedError):  # another person's session
        await consent(api_sessionmaker, Person(person.tenant, person.user, outsider.session), api_settings)
    await run(owner_sessionmaker, "update tenants set require_passkey = true where id = :t", t=person.tenant)
    with pytest.raises(oauth.StepUpRequiredError):
        await consent(api_sessionmaker, person, api_settings)
    keyed = await new_person(owner_sessionmaker, api_settings, tenant=person.tenant, methods=("password", "passkey"))
    await consent(api_sessionmaker, keyed, api_settings)
    await run(owner_sessionmaker, "update sessions set revoked_at = now() where id = :i", i=keyed.session.id)
    with pytest.raises(oauth.SessionEndedError):  # its object still says it isn't revoked
        await consent(api_sessionmaker, keyed, api_settings)
    assert len(await rows(owner_sessionmaker, "select 1 from oauth_grants")) == 1


async def test_a_consent_waits_for_a_removal_then_sees_it(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    async with api_sessionmaker() as s, s.begin():
        await tenant_scope(s, person.tenant)
        await oauth.person_lock(s, person.user.id)
        consenting = asyncio.create_task(consent(api_sessionmaker, person, api_settings))
        await waiting(owner_sessionmaker, 1)
        await s.execute(text("delete from memberships where user_id = :u"), {"u": person.user.id})
    with pytest.raises(oauth.NotAMemberError):
        await consenting


async def test_a_grant_ends_once_with_its_codes_and_tokens(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    await connected(api_sessionmaker, person, api_settings)
    grant = await only_grant(owner_sessionmaker)
    ended = []
    for _ in range(2):
        async with api_sessionmaker() as s, s.begin():
            await tenant_scope(s, person.tenant)
            ended.append(await oauth.end_grant(s, grant.id, by=person.user.id, reason="disconnected"))
    assert ended == [True, False]
    grant = await only_grant(owner_sessionmaker)
    assert (grant.end_reason, grant.ended_by) == ("disconnected", person.user.id)
    assert await rows(owner_sessionmaker, "select 1 from oauth_tokens union all select 1 from oauth_codes") == []
    entries = await rows(owner_sessionmaker, "select action, actor_id, target_type, target_id, details from audit_log "
                         "where scope = :t order by seq", t=str(person.tenant))  # fmt: skip
    facts = {"client": "Test agent", "client_id": CLIENT.id, "scopes": ["read", "draft"]}
    target = ("oauth_grant", str(grant.id))
    assert [tuple(e) for e in entries] == [
        ("oauth.grant.create", person.user.id, *target, facts),
        ("oauth.grant.revoke", person.user.id, *target, facts | {"reason": "disconnected"}),
    ]
    async with owner_sessionmaker() as s:
        assert (await verify_chain(s, str(person.tenant))).ok


async def test_a_reason_nobody_knows_is_refused(person, owner_sessionmaker, api_sessionmaker, api_settings) -> None:
    await consent(api_sessionmaker, person, api_settings)
    grant = await only_grant(owner_sessionmaker)
    async with api_sessionmaker() as s, s.begin():
        await tenant_scope(s, person.tenant)
        with pytest.raises(ValueError, match="bored"):
            await oauth.end_grant(s, grant.id, by=None, reason="bored")


async def test_grants_are_listed_and_ended_by_person_or_by_tenant(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    colleague = await new_person(owner_sessionmaker, api_settings, tenant=person.tenant)
    stranger = await new_person(owner_sessionmaker, api_settings)
    for who in (person, person, colleague, stranger):
        await consent(api_sessionmaker, who, api_settings)

    async def listed(user_id: uuid.UUID | None) -> list[uuid.UUID]:
        async with api_sessionmaker() as s, s.begin():
            await tenant_scope(s, person.tenant)
            found = await oauth.grants(s, person.tenant, user_id=user_id)
        assert [g.created_at for g in found] == sorted((g.created_at for g in found), reverse=True)
        return [g.user_id for g in found]

    async def end(**whose: Any) -> int:
        async with api_sessionmaker() as s, s.begin():
            await tenant_scope(s, person.tenant)
            return await oauth.end_grants_of(s, tenant_id=person.tenant, by=None, **whose)

    assert await listed(None) == [colleague.user.id, person.user.id, person.user.id]
    assert await listed(person.user.id) == [person.user.id] * 2
    assert await end(user_id=person.user.id, reason="member_removed") == 2
    assert await listed(None) == [colleague.user.id]
    assert await end(reason="passkey_required") == 1
    assert (await listed(None), await end(reason="passkey_required")) == ([], 0)
    reasons = await rows(owner_sessionmaker, "select end_reason, count(*) from oauth_grants group by 1")
    assert {tuple(r) for r in reasons} == {("member_removed", 2), ("passkey_required", 1), (None, 1)}


async def test_a_grant_past_its_year_is_not_listed(person, owner_sessionmaker, api_sessionmaker, api_settings) -> None:
    await consent(api_sessionmaker, person, api_settings)
    await run(owner_sessionmaker, "update oauth_grants set expires_at = now()")
    async with api_sessionmaker() as s, s.begin():
        await tenant_scope(s, person.tenant)
        assert await oauth.grants(s, person.tenant, user_id=None) == []


async def test_a_grant_no_value_can_use_any_more_is_not_listed(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    async def listed() -> int:
        async with api_sessionmaker() as s, s.begin():
            await tenant_scope(s, person.tenant)
            return len(await oauth.grants(s, person.tenant, user_id=None))

    asked = await consent(api_sessionmaker, person, api_settings)
    await consent(api_sessionmaker, person, api_settings)  # never redeemed
    assert await listed() == 2
    tokens = await redeem(api_sessionmaker, asked, api_settings)
    await run(owner_sessionmaker, "update oauth_codes set expires_at = now()")
    assert await listed() == 1
    await run(owner_sessionmaker, "update oauth_tokens set expires_at = now() where kind = 'access'")
    assert await listed() == 1  # its agent refreshes when it comes back
    await refresh(api_sessionmaker, tokens.refresh, api_settings)
    await run(owner_sessionmaker, "update oauth_tokens set expires_at = now() where used_at is null")
    assert await listed() == 0  # the spent refresh token, unexpired, doesn't count


async def test_the_purge_ends_grants_whose_code_was_never_redeemed(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    other = await new_person(owner_sessionmaker, api_settings)
    for who in (person, other):
        await consent(api_sessionmaker, who, api_settings)
    await connected(api_sessionmaker, person, api_settings)
    await run(owner_sessionmaker, "update oauth_codes set expires_at = now()")
    await consent(api_sessionmaker, person, api_settings)  # still redeemable
    held = "select 1 from oauth_grants where user_id = :u for update"
    async with owner_sessionmaker() as s, s.begin():
        await s.execute(text(held), {"u": other.user.id})
        async with api_sessionmaker() as purging, purging.begin():
            await oauth.purge_expired(purging)  # waits for nobody: the other's stays for the next purge
            assert (await purging.execute(text("select app_tenant_id()"))).scalar_one() is None
    ended = "select user_id, end_reason from oauth_grants where ended_at is not null"
    assert [tuple(r) for r in await rows(owner_sessionmaker, ended)] == [(person.user.id, "expired")]
    async with api_sessionmaker() as s, s.begin():
        assert await oauth.purge_expired(s) == 1
    assert {tuple(r) for r in await rows(owner_sessionmaker, ended)} == {
        (person.user.id, "expired"), (other.user.id, "expired")}  # fmt: skip
    entries = await rows(owner_sessionmaker, "select tenant_id, actor_id, details->>'reason' from audit_log "
                         "where action = 'oauth.grant.revoke'")  # fmt: skip
    assert {tuple(e) for e in entries} == {(person.tenant, None, "expired"), (other.tenant, None, "expired")}
    assert len(await rows(owner_sessionmaker, "select 1 from oauth_grants where ended_at is null")) == 2


async def test_grants_are_their_tenants_rows(person, owner_sessionmaker, api_sessionmaker, engine_sessionmaker,
                                             api_settings) -> None:  # fmt: skip
    await consent(api_sessionmaker, person, api_settings)
    other = await new_person(owner_sessionmaker, api_settings)
    for maker in (api_sessionmaker, engine_sessionmaker):
        async with maker() as s, s.begin():
            count = text("select count(*) from oauth_grants")
            seen = [(await s.execute(count)).scalar_one()]
            for tenant in (other.tenant, person.tenant):
                await tenant_scope(s, tenant)
                seen.append((await s.execute(count)).scalar_one())
            await user_scope(s, person.user.id)
            seen.append((await s.execute(count)).scalar_one())
        assert seen == [0, 0, 1, 0]


async def test_a_refresh_deletes_its_grants_expired_values_and_the_purge_any_grants(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    mine = await connected(api_sessionmaker, person, api_settings)
    other = await new_person(owner_sessionmaker, api_settings)
    await connected(api_sessionmaker, other, api_settings)
    past = "expires_at = now() - interval '1 second'"
    await run(owner_sessionmaker, f"update oauth_codes set {past}")
    await run(owner_sessionmaker, f"update oauth_tokens set {past} where kind = 'access'")
    left = "select user_id, 'code' as kind from oauth_codes union all select user_id, kind from oauth_tokens"
    await refresh(api_sessionmaker, mine.refresh, api_settings)
    me, them = person.user.id, other.user.id
    theirs = [(them, "access"), (them, "code"), (them, "refresh")]

    async def remaining() -> list[tuple[uuid.UUID, str]]:
        return sorted((tuple(r) for r in await rows(owner_sessionmaker, left)), key=str)

    assert await remaining() == sorted([(me, "access"), (me, "refresh"), (me, "refresh"), *theirs], key=str)
    async with api_sessionmaker() as s, s.begin():
        assert await oauth.purge_expired(s, limit=1) == 2  # at most `limit` of each table
        assert await oauth.purge_expired(s) == 0
    assert await remaining() == sorted([(me, "access"), (me, "refresh"), (me, "refresh"), theirs[2]], key=str)


async def test_redeeming_deletes_the_grants_expired_values(
    person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    asked = await consent(api_sessionmaker, person, api_settings)
    stale = (
        "insert into oauth_tokens (kind, digest, grant_id, tenant_id, user_id, expires_at) "
        "select 'access', :d, id, tenant_id, user_id, now() from oauth_grants"
    )
    await run(owner_sessionmaker, stale, d=secrets.token_bytes(32))
    await redeem(api_sessionmaker, asked, api_settings)
    assert len(await rows(owner_sessionmaker, "select 1 from oauth_tokens")) == 2
