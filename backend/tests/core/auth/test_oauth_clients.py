# SPDX-License-Identifier: Apache-2.0
"""An OAuth client's metadata document (the MCP design §7.2), read from a local HTTPS server through the egress guard:
what a valid one gives, why each other one is refused, which redirect URIs match, and how long an answer is kept."""

import ipaddress
import json
import uuid
from collections.abc import Iterator
from functools import partial
from typing import Any

import pytest

from dewpoint.core.auth import oauth_clients
from dewpoint.core.auth.oauth import Client
from dewpoint.core.auth.oauth_clients import InvalidClientError, api_guard, load_client, redirect_allowed
from dewpoint.core.egress.addresses import AllowEntry
from dewpoint.core.egress.guard import Guard, SystemResolver
from dewpoint.core.egress.http import GuardedHttp, HttpLimits
from tests.support.netfakes import Handler, Request, Resolver, Server, guard, respond, serve, tls

HOST = "agent.test"
NAMES = (HOST,)
LOOPBACK = AllowEntry(ipaddress.ip_network("127.0.0.1/32"), None, None)
REDIRECTS = ["http://localhost/callback", "http://127.0.0.1/callback"]


@pytest.fixture(autouse=True)
def _local(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The real client, trusting the test CA; an empty cache."""
    trusting = partial(GuardedHttp, ssl_context=tls(NAMES).client_context())
    monkeypatch.setattr(oauth_clients, "GuardedHttp", trusting)
    oauth_clients._cache.clear()
    yield
    oauth_clients._cache.clear()


def local() -> Guard:
    return guard({HOST: ["127.0.0.1"]}, [LOOPBACK])


def url(server: Server, path: str = "/client.json") -> str:
    return f"https://{HOST}:{server.port}{path}"


def published(changes: dict[str, Any] | None = None, *, cache: str | None = None) -> Handler:
    """Answers with a valid document for the URL asked, changed as told; a change to None leaves the field out."""

    async def handler(request: Request, writer: Any) -> None:
        document = {
            "client_id": f"https://{request.headers['host']}{request.target}",
            "client_name": "Claude Code",
            "redirect_uris": REDIRECTS,
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "none",
        } | (changes or {})
        body = json.dumps({k: v for k, v in document.items() if v is not None}).encode()
        await respond(200, body, [("cache-control", cache)] if cache is not None else [])(request, writer)

    return handler


async def refusal(handler: Handler, path: str = "/client.json") -> str:
    """The reason `load_client` refuses the answer for, having kept nothing of it."""
    async with serve(handler, tls_names=NAMES) as server:
        with pytest.raises(InvalidClientError) as refused:
            await load_client(local(), url(server, path))
        assert len(server.requests) == 1  # and no redirect followed
    assert oauth_clients._cache == {}
    assert str(refused.value) == "The client's metadata document was refused."
    return refused.value.reason


async def test_a_valid_document_loads() -> None:
    async with serve(published(), tls_names=NAMES) as server:
        client = await load_client(local(), url(server))
        assert client == Client(
            id=url(server), name="Claude Code", host=f"{HOST}:{server.port}", redirect_uris=tuple(REDIRECTS)
        )
    assert [(r.method, r.target) for r in server.requests] == [("GET", "/client.json")]


async def test_a_long_name_is_cut() -> None:
    async with serve(published({"client_name": " " + "n" * 150}), tls_names=NAMES) as server:
        assert (await load_client(local(), url(server))).name == "n" * 100


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"client_id": "https://agent.test/other.json"}, "id_mismatch"),
        ({"client_id": None}, "id_mismatch"),
        ({"client_id": 7}, "id_mismatch"),
        ({"client_name": None}, "no_name"),
        ({"client_name": ""}, "no_name"),
        ({"client_name": "  "}, "no_name"),
        ({"client_name": ["Claude"]}, "no_name"),
        ({"client_name": "Claude\nCode"}, "no_name"),
        ({"client_name": "Claude\x85Code"}, "no_name"),
        ({"client_name": "Claude\x00"}, "no_name"),
        ({"client_name": "n" * 150 + "\x07"}, "no_name"),
        ({"client_name": "\u202eedoC edualC"}, "no_name"),  # reads right to left
        ({"client_name": "Claude\ud800"}, "no_name"),  # half a character: no database takes it
        ({"redirect_uris": None}, "no_redirect_uris"),
        ({"redirect_uris": []}, "no_redirect_uris"),
        ({"redirect_uris": "http://localhost/callback"}, "no_redirect_uris"),
    ],
)
async def test_a_document_that_doesnt_validate_is_refused(changes: dict[str, Any], reason: str) -> None:
    assert await refusal(published(changes)) == reason


@pytest.mark.parametrize(
    "bad",
    [
        "someapp://cb",
        "http://example.com/cb",
        "http://localhost.example.com/cb",
        "http://127.0.0.2/cb",
        "http://[::2]/cb",
        "http://localhost@evil.example/cb",
        "http://localhost:80@evil.example/cb",
        "https://user@app.example/cb",
        "https://app.example/cb#part",
        "https://app.example/cb#",
        "https://app.example\\@evil.example/cb",
        "https://app.example:port/cb",
        "http://localhost:99999/cb",
        "https://app.example/c b",
        "https://app.example/cb\r\nx: y",
        "https:///cb",
        "https://[::1]evil.test/cb",
        "https://[v1.a]/cb",
        "https://[1:2]/cb",
        "https://a.test[::1]/cb",
        "https:app.example/cb",
        "//app.example/cb",
        "javascript:alert(1)",
        "",
        7,
        None,
    ],
)
async def test_one_bad_redirect_uri_refuses_the_document(bad: object) -> None:
    assert await refusal(published({"redirect_uris": [*REDIRECTS, bad]})) == "bad_redirect_uri"


@pytest.mark.parametrize("body", [b"<html>", b"\xff\xfe", b"[" * 20_000, b"[]", b'"text"', b"null"])
async def test_an_answer_that_isnt_a_json_object_is_refused(body: bytes) -> None:
    assert await refusal(respond(200, body)) == "not_json"


async def test_an_answer_past_the_cap_is_refused() -> None:
    assert await refusal(published({"padding": "x" * 65536})) == "too_large"


async def test_an_answer_of_no_declared_size_is_refused_once_past_the_cap() -> None:
    async def endless(_: Request, writer: Any) -> None:
        writer.write(b"HTTP/1.1 200 X\r\ntransfer-encoding: chunked\r\n\r\n")
        for _i in range(17):  # 68 KiB, and never the last chunk: waiting for the end would time out
            writer.write(b"1000\r\n" + b"x" * 4096 + b"\r\n")
        await writer.drain()

    assert await refusal(endless) == "too_large"


async def test_the_fetch_is_bounded_and_for_no_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[tuple[uuid.UUID, HttpLimits]] = []
    trusting = oauth_clients.GuardedHttp

    def recorded(guard: Guard, tenant_id: uuid.UUID, *, limits: HttpLimits) -> GuardedHttp:
        made.append((tenant_id, limits))
        return trusting(guard, tenant_id, limits=limits)

    monkeypatch.setattr(oauth_clients, "GuardedHttp", recorded)
    async with serve(published(), tls_names=NAMES) as server:
        await load_client(local(), url(server))
    assert made == [(uuid.UUID(int=0), HttpLimits(connect_s=5, read_s=5, total_s=5, max_response_bytes=65536))]


@pytest.mark.parametrize(
    ("client_id", "host"),
    [
        ("https://agent.test/client.json", "agent.test"),
        ("https://agent.test:443/client.json", "agent.test"),
        ("https://agent.test:8443/client.json", "agent.test:8443"),
        ("https://Agent.test/v1..2/.well-known/client.json", "agent.test"),  # dots, but no dot segment
        ("https://[2606:4700::1]/client.json", "[2606:4700::1]"),
        ("https://[2606:4700::1]:8443/client.json", "[2606:4700::1]:8443"),
    ],
)
def test_the_publisher_is_shown_with_a_port_that_isnt_the_usual_one(client_id: str, host: str) -> None:
    assert oauth_clients._publisher(client_id) == host


async def test_a_redirect_is_not_followed() -> None:
    assert await refusal(respond(302, b"", [("location", "/moved.json")])) == "unreachable"


@pytest.mark.parametrize(
    "handler", [respond(404, b"{}"), respond(500, b"{}"), respond(200, b""), respond(204, b""),
                respond(200, b"{}", [("content-encoding", "br")])],
)  # fmt: skip
async def test_anything_but_a_200_with_a_body_is_unreachable(handler: Handler) -> None:
    assert await refusal(handler) == "unreachable"


async def test_a_server_that_hangs_up_is_unreachable() -> None:
    async def hang_up(_: Request, writer: Any) -> None:
        writer.close()

    assert await refusal(hang_up) == "unreachable"


@pytest.mark.parametrize(
    ("client_id", "reason"),
    [
        ("http://agent.test/client.json", "not_https"),
        ("claude-code", "not_https"),
        ("", "not_https"),
        ("https://agent.test", "no_path"),
        ("https://agent.test/", "no_path"),
        ("https://agent.test?x=/client.json", "no_path"),
        ("https://user@agent.test/client.json", "id_mismatch"),
        ("https://agent.test/client.json#part", "id_mismatch"),
        ("https://agent.test/client.json#", "id_mismatch"),
        ("https://agent.test/client\n.json", "id_mismatch"),
        ("https://agent.test/client\x85.json", "id_mismatch"),
        ("https://agent.test\\@other.test/client.json", "id_mismatch"),
        ("https://ag\u0435nt.test/client.json", "id_mismatch"),  # a Cyrillic letter
        ("https://agent.test:port/client.json", "id_mismatch"),
        ("https://[agent/client.json", "id_mismatch"),
        ("https:///client.json", "id_mismatch"),
        ("https://[::1]evil.test/client.json", "id_mismatch"),
        ("https://[v1.a]/client.json", "id_mismatch"),
        ("https://[1:2]/client.json", "id_mismatch"),
        ("https://agent.test/a/../client.json", "id_mismatch"),
        ("https://agent.test/./client.json", "id_mismatch"),
        ("https://agent.test/x/..", "id_mismatch"),
        ("https://agent.test/.", "id_mismatch"),
        ("https://agent.test/a/%2e%2E/client.json", "id_mismatch"),
        ("https://agent.test/a/.%2e/client.json", "id_mismatch"),
        ("https://agent.test/%2E/client.json", "id_mismatch"),
        (f"https://{'a.' * 46}test:8443/client.json", "id_mismatch"),  # 101 characters with its port
        (f"https://{'a.' * 48}test1/client.json", "id_mismatch"),  # 101 characters
        ("https://xn--a/client.json", "unreachable"),  # no such encoded name
        ("https://unknown.test/client.json", "unreachable"),
    ],
)
async def test_a_client_id_that_cant_be_used_is_refused(client_id: str, reason: str) -> None:
    with pytest.raises(InvalidClientError) as refused:
        await load_client(local(), client_id)
    assert refused.value.reason == reason


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.9", "169.254.169.254", "::1", "fd00::1"])
async def test_a_name_with_an_address_that_isnt_public_is_refused(address: str) -> None:
    resolver = Resolver({HOST: [address]})
    async with serve(published(), tls_names=NAMES) as server:
        with pytest.raises(InvalidClientError) as refused:
            await load_client(Guard(resolver=resolver, allowlist=api_guard().allowlist), url(server))
    assert (refused.value.reason, server.requests, resolver.asked) == ("unreachable", [], [HOST])


async def test_the_apis_guard_allows_no_exception_to_any_tenant() -> None:
    built = api_guard()
    assert isinstance(built.resolver, SystemResolver)
    assert list(await built.allowlist(uuid.uuid4())) == []
    async with serve(published(), tls_names=NAMES) as server:
        with pytest.raises(InvalidClientError) as refused:
            await load_client(built, f"https://127.0.0.1:{server.port}/client.json")
    assert (refused.value.reason, server.requests) == ("unreachable", [])


@pytest.mark.parametrize(
    ("uri", "allowed"),
    [
        ("http://localhost/callback", True),
        ("http://localhost:53124/callback", True),
        ("http://127.0.0.1:9/callback", True),
        ("http://[::1]:9/v6?a=1", True),
        ("http://localhost:4000/fixed", True),  # listed with a port of its own
        ("https://app.example/cb?a=1", True),
        ("http://localhost:53124/other", False),
        ("http://localhost:53124/callback/", False),
        ("http://localhost:53124/callback?a=1", False),
        ("http://localhost:53124/callback#a", False),
        ("http://localhost:53124/Callback", False),
        ("http://[::1]:9/v6", False),
        ("http://[::1]:9/callback", False),
        ("https://localhost/callback", False),
        ("https://localhost:53124/callback", False),
        ("http://evil.example/callback", False),
        ("http://localhost:1@evil.example/callback", False),
        ("http://localhost:99999/callback", False),
        ("http://localhost:/callback", False),
        ("http://localhost:53124/callback\n", False),
        ("https://app.example:8443/cb?a=1", False),
        ("https://app.example/cb", False),
        ("http://app.example/cb?a=1", False),
        ("", False),
    ],
)
def test_a_redirect_uri_matches_exactly_but_for_a_loopback_port(uri: str, allowed: bool) -> None:
    listed = (*REDIRECTS, "http://[::1]/v6?a=1", "http://localhost:3000/fixed", "https://app.example/cb?a=1")
    assert redirect_allowed(Client("https://agent.test/c", "Agent", HOST, listed), uri) is allowed


@pytest.mark.parametrize(
    ("cache", "kept_s"),
    [
        ("max-age=60", 60),
        ("public, Max-Age=60", 60),
        ('max-age="60"', 60),
        (None, 300),
        ("public", 300),
        ("max-age=999999", 86400),
        ("max-age=" + "9" * 5000, 86400),
        ("max-age=0", 0),
        ("max-age=-1", 0),
        ("max-age=soon", 0),
        ("max-age=60, no-store", 0),
        ("max-age=60, no-cache", 0),
        ("max-age=60, max-age=0", 0),
    ],
)
async def test_a_document_is_kept_as_long_as_its_headers_say(cache: str | None, kept_s: int) -> None:
    async with serve(published(cache=cache), tls_names=NAMES) as server:
        first = await load_client(local(), url(server), now=1000.0)
        assert (url(server) in oauth_clients._cache) is (kept_s > 0)
        if kept_s:
            assert await load_client(local(), url(server), now=1000.0 + kept_s - 1) == first
            assert len(server.requests) == 1
        await load_client(local(), url(server), now=1000.0 + kept_s)
        assert len(server.requests) == 2


async def test_a_document_refused_after_a_valid_one_expired_leaves_nothing() -> None:
    answers = [published(cache="max-age=60"), respond(404, b"gone")]

    async def handler(request: Request, writer: Any) -> None:
        await answers.pop(0)(request, writer)

    async with serve(handler, tls_names=NAMES) as server:
        await load_client(local(), url(server), now=0.0)
        with pytest.raises(InvalidClientError):
            await load_client(local(), url(server), now=60.0)
    assert oauth_clients._cache == {}


async def test_the_oldest_document_goes_when_the_cache_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    assert oauth_clients.CACHE_ENTRIES == 256
    monkeypatch.setattr(oauth_clients, "CACHE_ENTRIES", 2)
    async with serve(published(), tls_names=NAMES) as server:
        for path in ("/a", "/b", "/c"):
            await load_client(local(), url(server, path), now=0.0)
        assert list(oauth_clients._cache) == [url(server, "/b"), url(server, "/c")]
