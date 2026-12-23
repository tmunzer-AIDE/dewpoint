# SPDX-License-Identifier: Apache-2.0
"""The MCP endpoint (the MCP design §8): POST only, an agent's token on every request, the scope a tool needs answered
as an HTTP challenge, and each tool run as the grant's principal, which nothing outlives. Both the current protocol
revision and the earlier ones are served without a session. Tokens are made as the tests run."""

import asyncio
import json
import logging
import secrets
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.api.mcp.tools import TOOLS, Tool, ToolError
from dewpoint.core import logs
from dewpoint.core.auth import oauth
from dewpoint.core.http import agent_principal
from tests.apps.api.helpers import session_client
from tests.apps.api.test_agent_principal import bare
from tests.core.auth.test_oauth import connected, new_person, person, run
from tests.support.logs import rendered, stdlib_restored

__all__ = ["person"]  # another test's fixture

ORIGIN = "https://testserver"
MODERN, LEGACY = "2026-07-28", "2025-06-18"
METADATA = f'resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource/mcp"'
UNAUTHENTICATED = f'Bearer {METADATA}, scope="read draft run"'
ALL = ("read", "draft", "run")
ENVELOPE = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
}


@pytest.fixture
async def served(app: Any) -> AsyncIterator[Any]:
    """The app with its lifespan entered, which the ASGI test transport skips. In one task of its own: what the
    lifespan holds must be left by the task that entered it, and a fixture's setup and teardown are two."""
    ready, done = asyncio.Event(), asyncio.Event()

    async def live() -> None:
        async with app.router.lifespan_context(app):
            ready.set()
            await done.wait()

    task = asyncio.create_task(live())
    waiting = asyncio.create_task(ready.wait())
    await asyncio.wait({task, waiting}, return_when=asyncio.FIRST_COMPLETED)
    if not ready.is_set():
        waiting.cancel()
        await task  # raises what kept it from starting
    yield app
    done.set()
    await task


@pytest.fixture
def signed_in(person, api_sessionmaker, api_settings) -> Callable[..., Any]:
    async def access(*scopes: str) -> str:
        return (await connected(api_sessionmaker, person, api_settings, scopes=scopes or ALL)).access

    return access


def modern(method: str, **params: Any) -> tuple[dict[str, str], dict[str, Any]]:
    headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    if "name" in params:
        headers["Mcp-Name"] = params["name"]
    return headers, {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": ENVELOPE}}


def legacy(method: str, **params: Any) -> tuple[dict[str, str], dict[str, Any]]:
    headers = {} if method == "initialize" else {"MCP-Protocol-Version": LEGACY}
    return headers, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


async def post(app: Any, token: str | None, call: tuple[dict[str, str], Any], path: str = "/mcp",
               **other: str) -> httpx.Response:  # fmt: skip
    headers = {"Accept": "application/json, text/event-stream", **call[0], **other}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with bare(app) as c:
        return await c.post(path, json=call[1], headers=headers)


def told(answer: httpx.Response) -> tuple[bool, Any]:
    """Whether a tool answered an error, and its JSON."""
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"].startswith("application/json")
    result = answer.json()["result"]
    [content] = result["content"]
    assert content["type"] == "text"
    return bool(result.get("isError")), json.loads(content["text"])


def endpoint_of(app: Any) -> Any:
    """The endpoint itself, called in the test's own context: the app's middleware would hide a leak in a task's."""
    return next(route.app for route in app.routes if getattr(route, "path", None) == "/mcp")


def a_tool(monkeypatch: pytest.MonkeyPatch, run_: Any, *scopes: str) -> None:
    monkeypatch.setitem(
        TOOLS, "probe", Tool("probe", "A test's.", scopes, read_only=False, schema={"type": "object"}, run=run_)
    )


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT", "OPTIONS", "HEAD"])
async def test_only_post_is_served(app, method, path) -> None:
    async with bare(app) as c:
        answer = await c.request(method, path)
    assert (answer.status_code, answer.headers["allow"]) == (405, "POST")


async def test_nothing_is_served_below_it(served, signed_in) -> None:
    token = await signed_in()
    assert (await post(served, token, modern("tools/list"), "/mcp/")).status_code == 200
    for path in ("/mcp/x", "/mcp//", "/mcp/api/v1/tenants"):
        answer = await post(served, token, modern("tools/list"), path)
        assert (answer.status_code, answer.json()) == (404, {"error": "not_found"}), path


async def test_a_request_without_a_usable_token_is_challenged(
    app, person, api_sessionmaker, owner_sessionmaker, api_settings
) -> None:
    tokens = await connected(api_sessionmaker, person, api_settings)
    call = modern("tools/list")
    refused = [
        await post(app, None, call),
        await post(app, "garbage", call),
        await post(app, oauth.ACCESS_PREFIX + secrets.token_urlsafe(32), call),
        await post(app, tokens.refresh, call),
        await post(app, None, call, Authorization=f"Basic {tokens.access}"),
        await post(app, None, call, Authorization=tokens.access),
        await post(app, None, call, Authorization="Bearer"),
    ]
    async with bare(app) as c:  # two identities
        twice = [("Authorization", f"Bearer {tokens.access}"), ("Authorization", "Bearer other")]
        refused.append(await c.post("/mcp", json=call[1], headers=[*call[0].items(), *twice]))
    await run(owner_sessionmaker, "update oauth_tokens set expires_at = now() where kind = 'access'")
    refused.append(await post(app, tokens.access, call))
    for answer in refused:
        assert (answer.status_code, answer.json()) == (401, {"error": "unauthenticated"})
        assert answer.headers["www-authenticate"] == UNAUTHENTICATED


async def test_the_scheme_is_read_in_any_case(served, signed_in) -> None:
    answer = await post(served, None, modern("tools/list"), Authorization=f"bEARER {await signed_in()}")
    assert answer.status_code == 200


async def test_a_page_of_another_origin_is_refused_before_its_token_is_read(served, signed_in) -> None:
    token = await signed_in()
    for origin in ("https://evil.example", "null", "https://testserver.evil.example", ""):
        for value in (token, None):
            answer = await post(served, value, modern("tools/list"), Origin=origin)
            assert (answer.status_code, answer.json()) == (403, {"error": "forbidden"}), origin
            assert "www-authenticate" not in answer.headers
    assert (await post(served, token, modern("tools/list"), Origin=ORIGIN)).status_code == 200


async def test_the_apps_middleware_covers_it(app) -> None:
    answer = await post(app, None, modern("tools/list"))
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert answer.headers["cache-control"] == "no-store"
    big = await post(app, None, ({}, {"padding": "x" * (1024 * 1024)}))
    assert (big.status_code, big.json()) == (413, {"error": "too_large"})
    assert big.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_whoami_is_listed_and_answers_from_the_grant(served, signed_in, person, revision) -> None:
    token = await signed_in("read", "draft")
    if revision is legacy:
        start = await post(served, token, legacy("initialize", protocolVersion=LEGACY, capabilities={},
                                                 clientInfo={"name": "test", "version": "1"}))  # fmt: skip
        assert start.status_code == 200, start.text
        assert start.json()["result"]["protocolVersion"] == LEGACY
        assert "Dewpoint" in start.json()["result"]["instructions"]
        assert "mcp-session-id" not in start.headers
    listed = await post(served, token, revision("tools/list"))
    assert listed.status_code == 200, listed.text
    [tool] = listed.json()["result"]["tools"]
    assert (tool["name"], tool["annotations"]["readOnlyHint"]) == ("whoami", True)
    assert tool["inputSchema"]["type"] == "object"
    assert told(await post(served, token, revision("tools/call", name="whoami", arguments={}))) == (
        False,
        {
            "email": person.user.email,
            "tenant_id": str(person.tenant),
            "role": "editor",
            "scopes": ["read", "draft"],
            "client": "Test agent",
        },
    )
    assert agent_principal.get() is None


async def test_whoami_for_a_person_no_longer_in_the_tenant_is_a_tool_error(
    served, signed_in, person, owner_sessionmaker
) -> None:
    token = await signed_in()
    await run(owner_sessionmaker, "delete from memberships where user_id = :u", u=person.user.id)
    failed, body = told(await post(served, token, modern("tools/call", name="whoami", arguments={})))
    assert (failed, body["error"]) == (True, "not_a_member")


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_a_tool_the_grants_scopes_dont_cover_is_challenged_unrun(
    served, signed_in, monkeypatch, revision
) -> None:
    ran = []

    async def probe(api: Api, arguments: dict[str, Any]) -> object:
        ran.append(arguments)
        return {}

    a_tool(monkeypatch, probe, "draft", "run")
    call = revision("tools/call", name="probe", arguments={"a": 1})
    for granted in (("read",), ("read", "draft")):
        answer = await post(served, await signed_in(*granted), call)
        assert (answer.status_code, answer.json()) == (403, {"error": "insufficient_scope"})
        assert answer.headers["www-authenticate"] == (
            f'Bearer error="insufficient_scope", scope="draft run", {METADATA}'
        )
    assert ran == []
    assert told(await post(served, await signed_in(), call)) == (False, {})
    assert ran == [{"a": 1}]


async def test_the_body_and_not_a_header_names_the_tool(served, signed_in, monkeypatch) -> None:
    async def probe(api: Api, arguments: dict[str, Any]) -> object:
        raise AssertionError("ran")

    a_tool(monkeypatch, probe, "run")
    token = await signed_in("read")
    headers, body = modern("tools/call", name="probe", arguments={})
    assert (await post(served, token, ({**headers, "Mcp-Name": "whoami"}, body))).status_code == 403
    assert (await post(served, token, ({**headers, "Mcp-Method": "tools/list"}, body))).status_code == 403
    _, harmless = modern("tools/call", name="whoami", arguments={})
    assert (await post(served, token, (headers, harmless))).status_code == 400  # they disagree


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_a_batch_and_an_unknown_tool_are_refused(served, signed_in, revision) -> None:
    token = await signed_in()
    headers, body = revision("tools/call", name="whoami", arguments={})
    assert (await post(served, token, (headers, [body]))).status_code == 400
    unknown = await post(served, token, revision("tools/call", name="nothing", arguments={}))
    assert "result" not in unknown.json()
    assert unknown.json()["error"]["message"] == "Unknown tool"


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_a_tool_calls_the_api_as_the_agent_from_inside_it(
    served, signed_in, person, monkeypatch, revision, api_settings, owner_sessionmaker
) -> None:
    async def probe(api: Api, arguments: dict[str, Any]) -> object:
        workflows = ("api", "v1", "t", person.tenant, "workflows")
        answers = [
            await api.get(*workflows),
            await api.post(*workflows, json={"name": "Made by an agent"}),
            await api.put("api", "v1", "tenants"),
            await api.get("api", "v1", "tenants"),
            await api.delete("mcp"),
        ]
        return [answer.status_code for answer in answers]

    a_tool(monkeypatch, probe)
    call = revision("tools/call", name="probe", arguments={})
    async with asyncio.timeout(20):
        assert told(await post(served, await signed_in(), call)) == (False, [200, 201, 401, 401, 401])
    assert agent_principal.get() is None


async def test_the_principal_is_set_for_the_call_only_and_no_connection_is_held(served, signed_in, monkeypatch) -> None:
    endpoint = endpoint_of(served)
    seen: list[Any] = []

    async def probe(api: Api, arguments: dict[str, Any]) -> object:
        principal = agent_principal.get()
        seen.append((principal is not None and principal.client, served.state.engine.pool.checkedout()))
        return {}

    a_tool(monkeypatch, probe)
    token = await signed_in()
    call = modern("tools/call", name="probe", arguments={})
    assert told(await post(endpoint, token, call)) == (False, {})
    assert seen == [("Test agent", 0)]
    assert agent_principal.get() is None

    class Broken:
        async def handle_request(self, *_: object) -> None:
            seen.append(agent_principal.get() is not None)
            raise RuntimeError("broken")

    monkeypatch.setattr(endpoint, "manager", Broken())
    with pytest.raises(RuntimeError, match="broken"):
        await post(endpoint, token, call)
    assert seen[-1] is True
    assert agent_principal.get() is None


async def test_no_stream_is_ever_opened(served, signed_in) -> None:
    answer = await post(served, await signed_in(), modern("subscriptions/listen", notifications={}))
    assert answer.headers["content-type"].startswith("application/json")
    assert "error" in answer.json()


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_concurrent_calls_each_act_as_their_own_person(
    served, signed_in, person, api_sessionmaker, owner_sessionmaker, api_settings, monkeypatch, revision
) -> None:
    other = await new_person(owner_sessionmaker, api_settings)
    met = asyncio.Barrier(2)

    async def probe(api: Api, arguments: dict[str, Any]) -> object:
        await met.wait()  # both are inside their tool at once
        principal = agent_principal.get()
        assert principal is not None
        return principal.user.email

    a_tool(monkeypatch, probe)
    call = revision("tools/call", name="probe", arguments={})
    mine, theirs = await signed_in(), (await connected(api_sessionmaker, other, api_settings)).access
    async with asyncio.timeout(20):
        answers = await asyncio.gather(post(served, mine, call), post(served, theirs, call))
    assert [told(answer) for answer in answers] == [(False, person.user.email), (False, other.user.email)]


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_a_cancelled_call_leaves_no_principal(served, signed_in, monkeypatch, revision) -> None:
    started, after = asyncio.Event(), []

    async def probe(api: Api, arguments: dict[str, Any]) -> object:
        started.set()
        await asyncio.Event().wait()
        return {}

    a_tool(monkeypatch, probe)
    token = await signed_in()

    async def caller() -> None:
        try:
            await post(endpoint_of(served), token, revision("tools/call", name="probe", arguments={}))
        finally:
            after.append(agent_principal.get())  # in the cancelled task's own context

    task = asyncio.create_task(caller())
    async with asyncio.timeout(20):
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert after == [None]


@pytest.mark.parametrize("sent", [True, False], ids=["after its body", "before its body"])
@pytest.mark.parametrize("revision", [modern, legacy])
async def test_a_client_that_goes_away_leaves_no_principal(served, signed_in, monkeypatch, revision, sent) -> None:
    ran, status = [], []

    async def probe(api: Api, arguments: dict[str, Any]) -> object:
        ran.append(agent_principal.get() is not None)
        return {}

    a_tool(monkeypatch, probe)
    call, body = revision("tools/call", name="probe", arguments={})
    headers = {"accept": "application/json", "content-type": "application/json", **call}
    headers["authorization"] = f"Bearer {await signed_in()}"
    messages = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}] if sent else []

    async def receive() -> Any:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        if message["type"] == "http.response.start":
            status.append(message["status"])

    scope = {"type": "http", "method": "POST", "path": "/mcp", "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}  # fmt: skip
    async with asyncio.timeout(20):
        await endpoint_of(served)(scope, receive, send)
    assert (ran, status) == (([True], [200]) if sent else ([], [400]))
    assert agent_principal.get() is None


@pytest.fixture
async def received() -> tuple[Api, list[tuple[str, bytes]]]:
    """An `Api` over an app that only notes each request's path, as routes match it, and its query."""
    seen: list[tuple[str, bytes]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append((scope["path"], scope["query_string"]))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app.state = SimpleNamespace(settings=SimpleNamespace(public_origin=ORIGIN))  # type: ignore[attr-defined]
    return Api(app), seen  # type: ignore[arg-type]


@pytest.mark.parametrize("segment", ["", ".", "..", "a/b", "../../../../auth/login", "/"])
async def test_a_segment_that_could_reach_another_route_is_refused(received, segment) -> None:
    api, seen = received
    for method in (api.get, api.post, api.put, api.delete):
        with pytest.raises(ValueError, match="path segment"):
            await method("api", "v1", segment, "workflows")
    assert seen == []


@pytest.mark.parametrize("segment", ["a?b=c", "a#b", "%2e%2e", "%2F", "a%b", "..;", "a\\b", "é b"])
async def test_any_other_segment_reaches_the_app_as_it_is(received, segment) -> None:
    api, seen = received
    await api.get("api", segment, "runs", params={"q": "x&y=/../"})
    assert seen == [(f"/api/{segment}/runs", b"q=x%26y%3D%2F..%2F")]


async def test_a_sessions_cookie_is_ignored(served, signed_in, owner_sessionmaker, api_settings, person) -> None:
    browser, _ = await session_client(served, owner_sessionmaker, api_settings, "owner")
    headers, body = modern("tools/call", name="whoami", arguments={})
    async with browser:
        alone = await browser.post("/mcp", json=body, headers=headers)
        assert (alone.status_code, alone.headers["www-authenticate"]) == (401, UNAUTHENTICATED)
        both = await browser.post("/mcp", json=body, headers=headers | {"Authorization": f"Bearer {await signed_in()}"})
    assert told(both)[1]["email"] == person.user.email


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_a_failing_tool_says_no_more_than_that_and_the_token_is_never_logged(
    served, signed_in, monkeypatch, caplog, revision
) -> None:
    async def refuses(api: Api, arguments: dict[str, Any]) -> object:
        raise ToolError("stale", "The draft changed since you read it.")

    async def breaks(api: Api, arguments: dict[str, Any]) -> object:
        raise RuntimeError("a detail of ours")

    token = await signed_in("read")
    probe = revision("tools/call", name="probe", arguments={})
    with stdlib_restored(), rendered() as lines:
        logs.configure()  # as the API's process is
        caplog.set_level(logging.DEBUG)
        assert not told(await post(served, token, revision("tools/call", name="whoami", arguments={})))[0]
        a_tool(monkeypatch, refuses)
        assert told(await post(served, token, probe)) == (
            True,
            {"error": "stale", "message": "The draft changed since you read it."},
        )
        a_tool(monkeypatch, breaks)
        failed, body = told(await post(served, token, probe))
        a_tool(monkeypatch, breaks, "run")
        assert (await post(served, token, probe)).status_code == 403
        assert (await post(served, token, probe, Origin="https://evil.example")).status_code == 403
        assert (await post(served, token + "x", probe)).status_code == 401
        written = "\n".join([*lines(), caplog.text, *(repr(vars(record)) for record in caplog.records)])
    assert (failed, body["error"]) == (True, "internal_error")
    assert "a detail of ours" not in json.dumps(body)
    assert "mcp_tool_failed" in written and "RuntimeError" in written
    assert token not in written
    assert agent_principal.get() is None
