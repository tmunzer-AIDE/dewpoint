# SPDX-License-Identifier: Apache-2.0
"""The authorization server over HTTP (the MCP design §7.1, §7.3 to §7.5): its public documents, the two consent routes
the web app calls, the token endpoint, and a tenant's connected apps. The client's document is served by a fake loader;
codes, verifiers and tokens are made as the tests run."""

import base64
import hashlib
import json
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest

from dewpoint.apps.api.routes import oauth as routes
from dewpoint.core.auth import oauth
from dewpoint.core.auth.oauth_clients import InvalidClientError
from tests.apps.api.helpers import member_client, session_client
from tests.apps.api.test_agent_principal import bare
from tests.core.auth.test_oauth import resolve, rows, run

ORIGIN = "https://testserver"
CLIENT = oauth.Client(id="https://agent.example/client.json", name="Test agent", host="agent.example",
                      redirect_uris=("http://localhost/callback", "https://agent.example/cb?kept=a%20b"))  # fmt: skip
REDIRECT = "http://localhost:33418/callback"
ALL = ["read", "draft", "run"]
CHECK, AUTHORIZE = "/api/v1/oauth/authorize/check", "/api/v1/oauth/authorize"
FORM = "application/x-www-form-urlencoded"


@pytest.fixture
async def app(app: Any) -> AsyncIterator[Any]:
    async def loader(client_id: str) -> oauth.Client:
        if client_id != CLIENT.id:
            raise InvalidClientError("unreachable")
        return CLIENT

    app.state.oauth_clients = loader
    yield app


@dataclass(frozen=True)
class Asked:
    """What an agent sends a browser with, and the verifier it keeps."""

    verifier: str
    body: dict[str, Any]


def asked(**other: Any) -> Asked:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    body = {"client_id": CLIENT.id, "redirect_uri": REDIRECT, "response_type": "code", "code_challenge": challenge,
            "code_challenge_method": "S256", "resource": f"{ORIGIN}/mcp", "state": "s t&te"}  # fmt: skip
    return Asked(verifier, {k: v for k, v in (body | other).items() if v is not None})


async def person_id(c: httpx.AsyncClient) -> uuid.UUID:
    return uuid.UUID((await c.get("/api/v1/auth/session")).json()["user"]["id"])


async def proven(owner: Any, c: httpx.AsyncClient, *, fresh: bool = True) -> httpx.AsyncClient:
    """The client's person with a confirmed TOTP, proven just now unless not `fresh`."""
    user = await person_id(c)
    await run(owner, "insert into user_mfa (user_id, totp_confirmed_at) values (:u, now())", u=user)
    if fresh:
        await run(owner, "update sessions set reauth_at = now() where user_id = :u", u=user)
    return c


@pytest.fixture
async def editor(app, owner_sessionmaker, api_settings) -> AsyncIterator[tuple[httpx.AsyncClient, uuid.UUID]]:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    async with c:
        yield await proven(owner_sessionmaker, c), tid


def allow(ask: Asked, tid: uuid.UUID, scopes: list[str] | None = None) -> dict[str, Any]:
    chosen = ALL if scopes is None else scopes
    return {**ask.body, "tenant_id": str(tid), "scopes": chosen, "decision": "allow"}


def answered(answer: httpx.Response) -> dict[str, str]:
    assert (answer.status_code, list(answer.json())) == (200, ["redirect"]), answer.text
    return dict(parse_qsl(urlsplit(answer.json()["redirect"]).query, strict_parsing=True))


async def token(app: Any, form: Any, **kwargs: Any) -> httpx.Response:
    async with bare(app) as c:
        answer = await c.post("/oauth/token", data=form, **kwargs)
    assert answer.headers["cache-control"] == "no-store"
    return answer


def redemption(ask: Asked, code: str) -> dict[str, str]:
    return {"grant_type": "authorization_code", "code": code, "code_verifier": ask.verifier, "client_id": CLIENT.id,
            "redirect_uri": REDIRECT, "resource": f"{ORIGIN}/mcp"}  # fmt: skip


def refreshing(value: str, **other: str) -> dict[str, str]:
    return {"grant_type": "refresh_token", "refresh_token": value, "client_id": CLIENT.id} | other


async def connected(app: Any, c: httpx.AsyncClient, tid: uuid.UUID, scopes: list[str] | None = None) -> dict[str, Any]:
    """The whole flow, to its tokens."""
    ask = asked()
    code = answered(await c.post(AUTHORIZE, json=allow(ask, tid, scopes)))["code"]
    answer = await token(app, redemption(ask, code))
    assert answer.status_code == 200, answer.text
    return dict(answer.json())


async def test_the_public_documents(app) -> None:
    resource = {"resource": f"{ORIGIN}/mcp", "authorization_servers": [ORIGIN], "scopes_supported": ALL,
                "bearer_methods_supported": ["header"]}  # fmt: skip
    async with bare(app) as c:
        for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
            answer = await c.get(path)
            assert (answer.status_code, answer.json()) == (200, resource)
        assert (await c.get("/.well-known/oauth-authorization-server")).json() == {
            "issuer": ORIGIN,
            "authorization_endpoint": f"{ORIGIN}/oauth/authorize",
            "token_endpoint": f"{ORIGIN}/oauth/token",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "client_id_metadata_document_supported": True,
            "scopes_supported": ALL,
            "authorization_response_iss_parameter_supported": True,
        }


async def test_the_whole_flow(app, editor, api_sessionmaker) -> None:
    c, tid = editor
    ask = asked()
    shown = await c.post(CHECK, json=ask.body)
    assert (shown.status_code, shown.json()) == (200, {
        "client": {"name": "Test agent", "host": "agent.example"}, "redirect_host": "localhost", "loopback": True,
        "scopes": ALL, "tenants": [{"id": str(tid), "name": "T", "role": "editor", "scopes": ALL}],
        "second_factor": True,
    })  # fmt: skip
    allowed = await c.post(AUTHORIZE, json=allow(ask, tid, ["run", "draft"]))
    assert allowed.json()["redirect"].startswith(f"{REDIRECT}?code=")
    assert "&state=s%20t%26te&iss=https%3A%2F%2Ftestserver" in allowed.json()["redirect"]
    params = answered(allowed)
    assert (params["state"], params["iss"], set(params)) == ("s t&te", ORIGIN, {"code", "state", "iss"})
    first = await token(app, redemption(ask, params["code"]))
    assert first.status_code == 200
    tokens = first.json()
    assert set(tokens) == {"access_token", "token_type", "expires_in", "refresh_token", "scope"}
    assert (tokens["token_type"], tokens["expires_in"], tokens["scope"]) == ("Bearer", 3600, "read draft run")
    again = await token(app, refreshing(tokens["refresh_token"], resource=f"{ORIGIN}/mcp"))
    assert (again.status_code, again.json()["scope"]) == (200, "read draft run")
    principal = await resolve(api_sessionmaker, again.json()["access_token"])
    assert (principal.tenant_id, principal.scopes) == (tid, ("read", "draft", "run"))


async def test_the_answer_keeps_the_redirect_uris_own_query_and_no_state_it_wasnt_given(app, editor) -> None:
    c, tid = editor
    ask = asked(redirect_uri=CLIENT.redirect_uris[1], state=None)
    shown = (await c.post(CHECK, json=ask.body)).json()
    assert (shown["redirect_host"], shown["loopback"]) == ("agent.example", False)
    answer = await c.post(AUTHORIZE, json=allow(ask, tid))
    assert answer.json()["redirect"].startswith("https://agent.example/cb?kept=a%20b&code=")
    assert set(answered(answer)) == {"kept", "code", "iss"}


@pytest.mark.parametrize(
    ("redirect_uri", "host", "loopback"),
    [
        ("https://agent.example:8443/cb", "agent.example:8443", False),
        ("https://[2001:db8::1]:8443/cb", "[2001:db8::1]:8443", False),
        ("http://[::1]:33418/cb", "[::1]", True),
    ],
)
async def test_the_host_answered_to_is_shown_with_its_port_unless_that_varies(
    app, editor, redirect_uri, host, loopback
) -> None:
    c, _ = editor

    async def loader(_: str) -> oauth.Client:
        return oauth.Client(CLIENT.id, CLIENT.name, CLIENT.host, (redirect_uri,))

    app.state.oauth_clients = loader
    shown = (await c.post(CHECK, json=asked(redirect_uri=redirect_uri).body)).json()
    assert (shown["redirect_host"], shown["loopback"]) == (host, loopback)


@pytest.mark.parametrize(
    ("wrong", "error"),
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"response_type": None}, "invalid_request"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"resource": None}, "invalid_target"),
        ({"resource": "https://elsewhere.example/mcp"}, "invalid_target"),
        ({"scope": "read publish"}, "invalid_scope"),
    ],
)
async def test_a_wrong_request_goes_back_to_the_client(app, editor, owner_sessionmaker, wrong, error) -> None:
    c, tid = editor
    ask = asked(**wrong)
    for answer in (await c.post(CHECK, json=ask.body), await c.post(AUTHORIZE, json=allow(ask, tid))):
        assert answer.json()["redirect"].startswith(f"{REDIRECT}?error=")
        assert answered(answer) == {"error": error, "state": "s t&te", "iss": ORIGIN}
    assert await rows(owner_sessionmaker, "select 1 from oauth_grants") == []


@pytest.mark.parametrize(
    ("wrong", "body"),
    [
        ({"client_id": "https://other.example/c.json"}, {"error": "invalid_client", "reason": "unreachable"}),
        ({"redirect_uri": "https://evil.example/cb"}, {"error": "invalid_redirect_uri"}),
        ({"redirect_uri": "someapp://cb", "response_type": "token"}, {"error": "invalid_redirect_uri"}),
    ],
)
async def test_a_wrong_client_or_redirect_uri_is_never_answered_with_a_redirect(app, editor, wrong, body) -> None:
    c, tid = editor
    ask = asked(**wrong)
    deny = {**allow(ask, tid), "decision": "deny"}
    for path, sent in ((CHECK, ask.body), (AUTHORIZE, allow(ask, tid)), (AUTHORIZE, deny)):
        answer = await c.post(path, json=sent)
        assert (answer.status_code, answer.json()) == (400, body), path


@pytest.mark.parametrize("missing", ["client_id", "redirect_uri"])
async def test_a_request_without_a_client_or_a_redirect_uri_is_refused(app, editor, missing) -> None:
    c, _ = editor
    assert (await c.post(CHECK, json=asked(**{missing: None}).body)).status_code == 422


async def test_a_client_the_grant_refuses_is_an_invalid_client(app, editor) -> None:
    c, tid = editor

    async def loader(_: str) -> oauth.Client:
        return oauth.Client(CLIENT.id, "Test\x07agent", CLIENT.host, CLIENT.redirect_uris)

    app.state.oauth_clients = loader
    answer = await c.post(AUTHORIZE, json=allow(asked(), tid))
    assert (answer.status_code, answer.json()["error"]) == (400, "invalid_client")


@pytest.mark.parametrize(
    ("scope", "shown"), [("read", ["read"]), ("run draft", ALL), ("draft", ["read", "draft"]), ("", ALL)]
)
async def test_the_scopes_shown_are_the_ones_asked_for(app, editor, scope, shown) -> None:
    c, _ = editor
    assert (await c.post(CHECK, json=asked(scope=scope).body)).json()["scopes"] == shown


async def test_each_tenant_is_shown_with_what_the_persons_role_can_use(app, editor, owner_sessionmaker) -> None:
    c, tid = editor
    user = await person_id(c)
    usable = {tid: ALL}
    for role, scopes in (("viewer", ["read"]), ("operator", ["read", "run"]), ("owner", ALL)):
        other = uuid.uuid4()
        usable[other] = scopes
        await run(owner_sessionmaker, "insert into tenants (id, name, slug) values (:t, :r, :s)",
                  t=other, r=role, s=other.hex[:12])  # fmt: skip
        await run(owner_sessionmaker, "insert into memberships (tenant_id, user_id, role) values (:t, :u, :r)",
                  t=other, u=user, r=role)  # fmt: skip
    tenants = (await c.post(CHECK, json=asked(scope="read").body)).json()["tenants"]
    assert {uuid.UUID(t["id"]): t["scopes"] for t in tenants} == usable


async def test_the_checks_a_person_can_ask_for_are_limited_whatever_their_answer(
    app, editor, owner_sessionmaker, api_settings
) -> None:
    c, tid = editor
    wrong = asked(client_id="https://other.example/c.json").body
    for _ in range(routes.CHECKS_PER_WINDOW):
        assert (await c.post(CHECK, json=wrong)).status_code == 400
    refused = await c.post(CHECK, json=asked().body)
    assert (refused.status_code, refused.json()) == (429, {"error": "rate_limited"})
    other, _ = await member_client(app, owner_sessionmaker, api_settings, tid, "viewer")
    async with other:
        assert (await other.post(CHECK, json=asked().body)).status_code == 200


async def test_check_and_authorize_share_one_budget(app, editor, owner_sessionmaker, monkeypatch) -> None:
    c, tid = editor
    monkeypatch.setattr(routes, "CHECKS_PER_WINDOW", 2)
    fetched: list[str] = []

    async def loader(client_id: str) -> oauth.Client:
        fetched.append(client_id)
        raise InvalidClientError("unreachable")

    app.state.oauth_clients = loader
    assert (await c.post(CHECK, json=asked().body)).status_code == 400
    assert (await c.post(AUTHORIZE, json=allow(asked(), tid))).status_code == 400
    for path, body in ((CHECK, asked().body), (AUTHORIZE, allow(asked(), tid))):
        refused = await c.post(path, json=body)
        assert (refused.status_code, refused.json()) == (429, {"error": "rate_limited"}), path
    assert len(fetched) == 2


async def test_a_decision_needs_the_sessions_csrf_token_and_the_web_apps_header(
    app, editor, owner_sessionmaker
) -> None:
    c, tid = editor
    for header, error in (("X-CSRF-Token", "csrf"), ("X-Dewpoint-Client", "forbidden")):
        kept = c.headers.pop(header)
        refused = await c.post(AUTHORIZE, json=allow(asked(), tid))
        c.headers[header] = kept
        assert (refused.status_code, refused.json()) == (403, {"error": error})
    assert await rows(owner_sessionmaker, "select 1 from oauth_grants") == []


async def test_no_connection_is_held_while_a_clients_document_is_fetched(app, editor) -> None:
    c, tid = editor
    held: list[int] = []

    async def loader(_: str) -> oauth.Client:
        held.append(app.state.engine.pool.checkedout())
        return CLIENT

    app.state.oauth_clients = loader
    await c.post(CHECK, json=asked().body)
    await c.post(AUTHORIZE, json=allow(asked(), tid))
    assert held == [0, 0]


async def test_consent_needs_a_signed_in_person(app, editor) -> None:
    _, tid = editor
    async with bare(app) as c:
        c.headers["X-Dewpoint-Client"] = "web"
        for path, body in ((CHECK, asked().body), (AUTHORIZE, allow(asked(), tid))):
            assert (await c.post(path, json=body)).status_code == 401


async def test_allow_needs_a_second_factor_proven_recently(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor", methods=("password",))
    async with c:
        assert (await c.post(CHECK, json=asked().body)).json()["second_factor"] is False
        none = await c.post(AUTHORIZE, json=allow(asked(), tid))
        assert (none.status_code, none.json()) == (403, {"error": "second_factor_required"})
        await proven(owner_sessionmaker, c, fresh=False)
        stale = await c.post(AUTHORIZE, json=allow(asked(), tid))
        assert (stale.status_code, stale.json()) == (403, {"error": "reauth_required"})
    assert await rows(owner_sessionmaker, "select 1 from oauth_grants") == []


async def test_a_passkey_is_a_second_factor(app, owner_sessionmaker, api_settings) -> None:
    c, _ = await session_client(app, owner_sessionmaker, api_settings, "editor")
    async with c:
        await run(owner_sessionmaker, "insert into webauthn_credentials (id, user_id, credential_id, public_key, "
                  "sign_count, transports, name) values (gen_random_uuid(), :u, 'c', 'k', 0, '{}', 'P')",
                  u=await person_id(c))  # fmt: skip
        assert (await c.post(CHECK, json=asked().body)).json()["second_factor"] is True


async def test_a_tenant_that_requires_a_passkey_refuses_a_session_without_one(
    app, owner_sessionmaker, api_settings
) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor", require_passkey=True)
    async with c:
        await proven(owner_sessionmaker, c)
        answer = await c.post(AUTHORIZE, json=allow(asked(), tid))
        assert (answer.status_code, answer.json()) == (403, {"error": "step_up_required"})


async def test_a_session_revoked_while_the_consent_is_decided_is_answered_as_signed_out(
    app, editor, owner_sessionmaker
) -> None:
    c, tid = editor

    async def loader(_: str) -> oauth.Client:  # after the request's session was read, before the consent's locks
        await run(owner_sessionmaker, "update sessions set revoked_at = now()")
        return CLIENT

    app.state.oauth_clients = loader
    answer = await c.post(AUTHORIZE, json=allow(asked(), tid))
    assert (answer.status_code, answer.json()) == (401, {"error": "unauthenticated"})
    assert await rows(owner_sessionmaker, "select 1 from oauth_grants") == []


async def test_allow_is_for_a_tenant_the_person_is_in(app, editor) -> None:
    c, _ = editor
    for tenant in (str(uuid.uuid4()), None):
        answer = await c.post(AUTHORIZE, json={**allow(asked(), uuid.uuid4()), "tenant_id": tenant})
        assert (answer.status_code, answer.json()) == (404, {"error": "not_found"})


async def test_deny_answers_the_client_and_creates_nothing(app, owner_sessionmaker, api_settings) -> None:
    c, _ = await session_client(app, owner_sessionmaker, api_settings, None)  # neither a tenant nor a second factor
    async with c:
        answer = await c.post(AUTHORIZE, json={**asked().body, "decision": "deny"})
    assert answered(answer) == {"error": "access_denied", "state": "s t&te", "iss": ORIGIN}
    for table in ("oauth_grants", "oauth_codes"):
        assert await rows(owner_sessionmaker, f"select 1 from {table}") == []


@pytest.mark.parametrize(
    ("role", "scope", "chosen", "granted"),
    [
        ("operator", None, ALL, "read run"),
        ("editor", None, [], "read"),
        ("editor", "read draft", ALL, "read draft"),
        ("editor", None, ["draft", "publish"], "read draft"),
    ],
)
async def test_the_scopes_granted_are_asked_chosen_and_usable(
    app, owner_sessionmaker, api_settings, role, scope, chosen, granted
) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, role)
    ask = asked(scope=scope)
    async with c:
        await proven(owner_sessionmaker, c)
        code = answered(await c.post(AUTHORIZE, json=allow(ask, tid, chosen)))["code"]
    assert (await token(app, redemption(ask, code))).json()["scope"] == granted


@pytest.mark.parametrize(
    ("form", "error"),
    [
        ({"grant_type": "password"}, "unsupported_grant_type"),
        ({}, "invalid_request"),
        ({"grant_type": "authorization_code"}, "invalid_request"),
        ({"grant_type": "refresh_token", "client_id": CLIENT.id}, "invalid_request"),
        ({"grant_type": "refresh_token", "client_id": CLIENT.id, "refresh_token": ""}, "invalid_request"),
        ({"grant_type": ["refresh_token", "refresh_token"], "client_id": CLIENT.id, "refresh_token": "x"},
         "invalid_request"),
        ({"grant_type": "refresh_token", "client_id": CLIENT.id, "refresh_token": "x"}, "invalid_grant"),
    ],
)  # fmt: skip
async def test_a_token_request_refused(app, form, error) -> None:
    answer = await token(app, form)
    assert (answer.status_code, answer.json()) == (400, {"error": error})


@pytest.mark.parametrize("missing", ["code", "code_verifier", "client_id", "redirect_uri", "resource"])
async def test_a_redemption_without_one_of_its_fields_is_refused(app, missing) -> None:
    form = redemption(asked(), "x")
    del form[missing]
    assert (await token(app, form)).json() == {"error": "invalid_request"}


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        (json.dumps({"grant_type": "password"}).encode(), "application/json"),
        (b"grant_type=password", "text/plain"),
        (b"grant_type=password", None),
        (b"grant_type=\xff", FORM),
        (b"grant_type=%ff", FORM),
        (b"&".join([b"a=1"] * 1000), FORM),
    ],
)
async def test_a_token_request_that_isnt_a_readable_form_is_refused(app, content, kind) -> None:
    async with bare(app) as c:
        answer = await c.post("/oauth/token", content=content, headers={"Content-Type": kind} if kind else {})
    assert (answer.status_code, answer.json()) == (400, {"error": "invalid_request"})
    assert answer.headers["cache-control"] == "no-store"


async def test_a_token_request_reads_no_cookie(app, editor) -> None:
    """The person's session with it, valid or not, changes nothing; nor is one set."""
    c, tid = editor
    ask = asked()
    code = answered(await c.post(AUTHORIZE, json=allow(ask, tid)))["code"]
    refused = await c.post("/oauth/token", data=refreshing("x"))
    assert (refused.status_code, refused.json()) == (400, {"error": "invalid_grant"})
    answer = await c.post("/oauth/token", data=redemption(ask, code), headers={"X-CSRF-Token": "wrong"})
    assert answer.status_code == 200 and "set-cookie" not in answer.headers


async def test_a_refresh_for_another_resource_is_refused_and_spends_nothing(app, editor) -> None:
    c, tid = editor
    value = (await connected(app, c, tid))["refresh_token"]
    wrong = await token(app, refreshing(value, resource="https://elsewhere.example/mcp"))
    assert (wrong.status_code, wrong.json()) == (400, {"error": "invalid_grant"})
    assert (await token(app, refreshing(value))).status_code == 200


async def test_a_code_presented_twice_ends_the_grant(app, editor, api_sessionmaker, owner_sessionmaker) -> None:
    c, tid = editor
    ask = asked()
    code = answered(await c.post(AUTHORIZE, json=allow(ask, tid)))["code"]
    tokens = (await token(app, redemption(ask, code))).json()
    again = await token(app, redemption(ask, code))
    assert (again.status_code, again.json()) == (400, {"error": "invalid_grant"})
    assert await resolve(api_sessionmaker, tokens["access_token"]) is None
    assert [tuple(r) for r in await rows(owner_sessionmaker, "select end_reason from oauth_grants")] == [
        ("code_reuse",)
    ]


async def test_an_exchange_purges_what_expired_and_answers_even_if_that_fails(
    app, editor, owner_sessionmaker, monkeypatch
) -> None:
    c, tid = editor
    await c.post(AUTHORIZE, json=allow(asked(), tid))  # never redeemed
    await run(owner_sessionmaker, "update oauth_codes set expires_at = now() - interval '1 minute'")
    value = (await connected(app, c, tid))["refresh_token"]
    ended = await rows(owner_sessionmaker, "select end_reason from oauth_grants where ended_at is not null")
    assert [tuple(r) for r in ended] == [("expired",)]

    async def fails(_: Any) -> int:
        raise RuntimeError

    monkeypatch.setattr(oauth, "purge_expired", fails)
    answer = await token(app, refreshing(value))
    assert answer.status_code == 200
    assert (await token(app, refreshing(answer.json()["refresh_token"]))).status_code == 200  # and it was committed


def grants_url(tid: uuid.UUID, grant: str = "") -> str:
    return f"/api/v1/t/{tid}/oauth-grants" + (f"/{grant}" if grant else "")


async def test_the_connected_apps(app, editor, owner_sessionmaker, api_settings, api_sessionmaker) -> None:
    c, tid = editor
    admin, _ = await member_client(app, owner_sessionmaker, api_settings, tid, "admin")
    async with admin:
        await proven(owner_sessionmaker, admin)
        mine, theirs = await connected(app, c, tid, ["draft"]), await connected(app, admin, tid)
        (own,) = (await c.get(grants_url(tid))).json()
        assert set(own) == {"id", "client", "client_host", "scopes", "created_at", "last_used_at", "expires_at",
                            "mine"}  # fmt: skip
        assert (own["client"], own["client_host"], own["scopes"], own["last_used_at"], own["mine"]) == (
            "Test agent", "agent.example", ["read", "draft"], None, True)  # fmt: skip
        assert (await c.get(grants_url(tid) + "?all=true")).status_code == 403
        listed = (await admin.get(grants_url(tid) + "?all=true")).json()
        assert [g["mine"] for g in listed] == [True, False]
        assert len({g["user_email"] for g in listed}) == 2
        (admins,) = (await admin.get(grants_url(tid))).json()
        assert "user_email" not in admins

        for grant in (admins["id"], str(uuid.uuid4())):
            refused = await c.delete(grants_url(tid, grant))
            assert (refused.status_code, refused.json()) == (404, {"error": "not_found"})
        assert await resolve(api_sessionmaker, theirs["access_token"]) is not None
        assert await resolve(api_sessionmaker, mine["access_token"]) is not None
        assert (await c.get(grants_url(tid))).json()[0]["last_used_at"] is not None
        assert (await admin.delete(grants_url(tid, own["id"]))).status_code == 204
        assert (await admin.delete(grants_url(tid, own["id"]))).status_code == 404
        assert await resolve(api_sessionmaker, mine["access_token"]) is None
        assert (await c.get(grants_url(tid))).json() == []
        assert (await admin.delete(grants_url(tid, admins["id"]))).status_code == 204
    ended = await rows(owner_sessionmaker, "select distinct end_reason, ended_by from oauth_grants")
    assert [r.end_reason for r in ended] == ["disconnected"]


async def test_a_grant_of_another_tenant_isnt_there(app, editor, owner_sessionmaker, api_settings) -> None:
    c, tid = editor
    await connected(app, c, tid)
    ((grant,),) = await rows(owner_sessionmaker, "select id from oauth_grants")
    other, elsewhere = await session_client(app, owner_sessionmaker, api_settings, "owner")
    async with other:
        assert (await other.get(grants_url(elsewhere) + "?all=true")).json() == []
        assert (await other.delete(grants_url(elsewhere, str(grant)))).status_code == 404
        assert (await other.delete(grants_url(tid, str(grant)))).status_code == 404
    assert len((await c.get(grants_url(tid))).json()) == 1


async def test_no_code_verifier_or_token_is_logged_audited_or_put_in_an_error(
    app, editor, owner_sessionmaker, monkeypatch, capsys
) -> None:
    c, tid = editor
    ask = asked()
    code = answered(await c.post(AUTHORIZE, json=allow(ask, tid)))["code"]
    tokens = (await token(app, redemption(ask, code))).json()
    values = [code, ask.verifier, tokens["access_token"], tokens["refresh_token"]]
    errors = [(await token(app, redemption(ask, code))).text]

    async def raises(*_: Any, **fields: Any) -> None:
        raise RuntimeError(f"it broke: {fields}")

    unraised = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=unraised, base_url=ORIGIN) as agent:
        for name, form in (("redeem_code", redemption(ask, code)), ("refresh", refreshing(tokens["refresh_token"]))):
            monkeypatch.setattr(oauth, name, raises)
            broken = await agent.post("/oauth/token", data=form)
            assert (broken.status_code, broken.json()) == (500, {"error": "internal_error"})
            assert broken.headers["cache-control"] == "no-store"
            errors.append(broken.text)
    captured = capsys.readouterr()
    logged = captured.out + captured.err
    assert "unhandled_error" in logged and "RuntimeError" in logged
    audited = str(await rows(owner_sessionmaker, "select * from audit_log"))
    assert "oauth.grant.revoke" in audited
    for value in values:
        assert value not in logged and value not in audited and value not in "".join(errors)


async def test_a_refused_body_names_its_fields_only(app, editor) -> None:
    c, tid = editor
    body = json.dumps({**allow(asked(), tid), "decision": "maybe", "state": "\ud800"})
    refused = await c.post(AUTHORIZE, content=body, headers={"Content-Type": "application/json"})
    assert refused.status_code == 422
    assert set(refused.json()["fields"]) == {"decision", "state"}


def test_the_redirect_is_built_onto_any_query() -> None:
    for uri, start in (
        ("https://a.test/cb", "https://a.test/cb?error=e"),
        ("https://a.test/cb?", "https://a.test/cb?error=e"),
        ("https://a.test/cb?x=1", "https://a.test/cb?x=1&error=e"),
    ):
        built = routes.answer_to(uri, None, ORIGIN, error="e")
        assert built.startswith(start) and parse_qs(urlsplit(built).query)["iss"] == [ORIGIN]


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("http://localhost:1/cb", True),
        ("http://127.0.0.1/cb", True),
        ("http://[::1]:1/cb", True),
        ("https://127.0.0.2/cb", True),
        ("https://localhost.example/cb", False),
        ("https://10.0.0.1/cb", False),
    ],
)
def test_a_loopback_redirect(uri, expected) -> None:
    assert routes.is_loopback(uri) is expected
