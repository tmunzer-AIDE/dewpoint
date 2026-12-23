# SPDX-License-Identifier: Apache-2.0
"""`http.get` and `http.request` on the wire, through the runtime's guarded transport to a local server: the request
line, query and headers as a server reads them, the connection's authentication header attached by the runtime and
never in the plugin's hands, and each kind of answer."""

import asyncio
import ipaddress
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from dewpoint.apps.worker.network import DbConnections, Network, worker_types
from dewpoint.apps.worker.store import DbRunStore
from dewpoint.core.egress.addresses import AllowEntry
from dewpoint.plugins.http import ANSWER_MAX, PLUGIN, Get, Request
from dewpoint.sdk import ConnectionUnavailable, EgressRefused, FatalError, OutcomeUnknownError, RetryableError
from tests.support.connections import add_connection, seed_step
from tests.support.keys import FixtureKeys
from tests.support.netfakes import Request as Received
from tests.support.netfakes import guard, respond, serve, tls

NAMES = ("api.test",)
TOKEN = "tok-" + "s3cr3t" * 5
JSON = (("content-type", "application/json"),)


class Step:
    """A step's context over a real attempt, recording what the node was handed."""

    def __init__(self, attempt: Any) -> None:
        self._attempt = attempt
        self.connections: list[Any] = []

    async def connection(self, connection_id: uuid.UUID) -> Any:
        found = await self._attempt.connection(connection_id)
        self.connections.append(found)
        return found


async def call(
    owner: Any, worker: Any, node: Any, config: dict[str, Any], *, base_url: str,
    auth: tuple[str, str] | None = ("Authorization", f"Bearer {TOKEN}"), allowed: bool = True,
    connection: dict[str, Any] | None = None, secret: dict[str, Any] | None = None,
) -> tuple[Any, Step, Any]:  # fmt: skip
    """Runs `node` once over a seeded step and connection; returns its output, the step and what was seeded."""
    tenant = uuid.uuid4()
    await seed_step(owner, named=[None], tenant=tenant)
    stored = (
        connection if connection is not None else {"base_url": base_url, **({"auth_header": auth[0]} if auth else {})}
    )
    sealed = secret if secret is not None else ({"auth_value": auth[1]} if auth else {})
    cid = await add_connection(owner, tenant, type_key="http", config=stored, secret=sealed)
    seeded = await seed_step(owner, named=[cid], tenant=tenant, node_type=f"{node.type}@{node.version}")
    entries = [AllowEntry(ipaddress.ip_network("127.0.0.1/32"), None, tenant)] if allowed else []
    network = Network(
        guard=guard({"api.test": ["127.0.0.1"]}, entries), connections=DbConnections(worker), sessionmaker=worker,
        keys=FixtureKeys(), ssl_context=tls(NAMES).client_context(), types=worker_types([PLUGIN]),
    )  # fmt: skip
    attempt = network.attempt(
        tenant_id=tenant, run_id=seeded.run, step_id=seeded.step, root_run_id=seeded.run, node=node,
        simulated=False, remember=DbRunStore(worker, FixtureKeys()).remember, beat=lambda: None,
    )  # fmt: skip
    step = Step(attempt)
    try:
        value = node.Config.model_validate({"connection": str(cid), **config})
        out = await node().run(step, value)  # type: ignore[arg-type]
    finally:
        await attempt.aclose()
    return out.model_dump(mode="json"), step, SimpleNamespace(seeded=seeded, attempt=attempt)


async def test_a_get_arrives_with_its_query_arrays_headers_and_the_runtimes_auth_header(
    owner_sessionmaker, worker_sessionmaker
) -> None:
    async with serve(respond(200, b'{"users": [{"id": 1}]}', JSON), tls_names=NAMES) as server:
        config = {
            "path": "/users/a%20b",
            "query": {"site": ["hq", "lab"], "limit": 10, "up": True, "q": "a b&c=d", "ratio": 0.5},
            "headers": {"Accept": "application/json", "X-Trace": "t1"},
        }
        out, step, seeded = await call(owner_sessionmaker, worker_sessionmaker, Get, config,
                                       base_url=f"https://api.test:{server.port}/v1")  # fmt: skip
    assert out == {"status": 200, "content_type": "application/json", "body": {"users": [{"id": 1}]}}
    [got] = server.requests
    assert (got.method, got.body) == ("GET", b"")
    assert got.target == "/v1/users/a%20b?site=hq&site=lab&limit=10&up=true&q=a+b%26c%3Dd&ratio=0.5"
    assert (got.headers["accept"], got.headers["x-trace"]) == ("application/json", "t1")
    assert got.headers["authorization"] == f"Bearer {TOKEN}"  # the runtime's, from the connection
    [opened] = step.connections  # what the plugin held: the header's name, never its value
    assert dict(opened.config) == {"base_url": f"https://api.test:{server.port}/v1", "auth_header": "Authorization"}
    assert TOKEN not in repr(vars(opened)) + repr(opened.config)
    index = await DbRunStore(worker_sessionmaker, FixtureKeys()).index(
        str(seeded.seeded.tenant), str(seeded.seeded.run)
    )
    assert {f"Bearer {TOKEN}", TOKEN} <= set(index.strings)  # an answer repeating either is masked where it's shown


async def test_a_connection_without_authentication_sends_no_credentials(
    owner_sessionmaker, worker_sessionmaker
) -> None:
    async with serve(
        respond(200, b"pong", (("content-type", "text/plain; charset=utf-8"),)), tls_names=NAMES
    ) as server:
        out, _, _ = await call(owner_sessionmaker, worker_sessionmaker, Get, {"path": "/ping"}, auth=None,
                               base_url=f"https://api.test:{server.port}")  # fmt: skip
    assert out == {"status": 200, "content_type": "text/plain", "body": "pong"}
    [got] = server.requests
    assert got.target == "/ping" and "authorization" not in got.headers and "x-api-key" not in got.headers


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_a_request_arrives_with_its_method_json_body_and_a_custom_auth_header(
    owner_sessionmaker, worker_sessionmaker, method: str
) -> None:
    async with serve(respond(201, b'{"id": 7}', JSON), tls_names=NAMES) as server:
        config = {"method": method, "path": "/items", "query": {"dry": False}, "headers": {"If-Match": '"v1"'},
                  "body": {"name": "é", "n": [1, None]}}  # fmt: skip
        out, _, _ = await call(owner_sessionmaker, worker_sessionmaker, Request, config, auth=("X-API-Key", TOKEN),
                               base_url=f"https://api.test:{server.port}/v1/")  # fmt: skip
    assert out == {"status": 201, "content_type": "application/json", "body": {"id": 7}}
    [got] = server.requests
    assert (got.method, got.target) == (method, "/v1/items?dry=false")
    assert json.loads(got.body) == {"name": "é", "n": [1, None]}
    assert (got.headers["content-type"], got.headers["if-match"]) == ("application/json", '"v1"')
    assert got.headers["x-api-key"] == TOKEN and "authorization" not in got.headers


async def test_a_delete_without_a_body_sends_none(owner_sessionmaker, worker_sessionmaker) -> None:
    async with serve(respond(204, b""), tls_names=NAMES) as server:
        config = {"method": "DELETE", "path": "/items/7"}
        out, _, _ = await call(owner_sessionmaker, worker_sessionmaker, Request, config,
                               base_url=f"https://api.test:{server.port}")  # fmt: skip
    assert out == {"status": 204, "content_type": None, "body": None}
    [got] = server.requests
    assert (got.method, got.target, got.body) == ("DELETE", "/items/7", b"") and "content-type" not in got.headers


@pytest.mark.parametrize(
    ("status", "code"), [(404, "http.not_found"), (401, "http.unauthorized"), (418, "http.refused")]
)
async def test_a_4xx_fails_with_its_status_and_none_of_its_body(
    owner_sessionmaker, worker_sessionmaker, status: int, code: str
) -> None:
    async with serve(respond(status, f"no such thing for Bearer {TOKEN}".encode()), tls_names=NAMES) as server:
        for node in (Get, Request):
            with pytest.raises(FatalError) as raised:
                await call(owner_sessionmaker, worker_sessionmaker, node, {"path": "/nope"},
                           base_url=f"https://api.test:{server.port}")  # fmt: skip
            assert raised.value.code == code and TOKEN not in raised.value.message
    assert len(server.requests) == 2


async def test_a_500_retries_a_read_and_leaves_a_write_unknown(owner_sessionmaker, worker_sessionmaker) -> None:
    async with serve(respond(500, b"boom"), tls_names=NAMES) as server:
        base = f"https://api.test:{server.port}"
        with pytest.raises(RetryableError) as retried:
            await call(owner_sessionmaker, worker_sessionmaker, Get, {}, base_url=base)
        with pytest.raises(OutcomeUnknownError) as unknown:
            await call(owner_sessionmaker, worker_sessionmaker, Request, {"body": {}}, base_url=base)
    assert (retried.value.code, unknown.value.code) == ("http.server_error", "http.outcome_unknown")
    assert [r.method for r in server.requests] == ["GET", "POST"]  # each sent once: the engine retries, not the node


async def test_a_body_over_1_mib_fails_the_step_on_the_wire(owner_sessionmaker, worker_sessionmaker) -> None:
    async with serve(
        respond(200, b"x" * (ANSWER_MAX + 1), (("content-type", "text/plain"),)), tls_names=NAMES
    ) as server:
        with pytest.raises(FatalError) as raised:
            await call(owner_sessionmaker, worker_sessionmaker, Get, {}, base_url=f"https://api.test:{server.port}")
    assert raised.value.code == "http.response_too_large"
    async with serve(respond(200, b"x" * ANSWER_MAX, (("content-type", "text/plain"),)), tls_names=NAMES) as server:
        out, _, _ = await call(owner_sessionmaker, worker_sessionmaker, Get, {},
                               base_url=f"https://api.test:{server.port}")  # fmt: skip
    assert out["status"] == 200 and len(out["body"]) == ANSWER_MAX


async def test_a_read_follows_a_redirect_to_its_own_origin_only(owner_sessionmaker, worker_sessionmaker) -> None:
    async def handler(request: Received, writer: asyncio.StreamWriter) -> None:
        if request.target == "/old":
            writer.write(b"HTTP/1.1 302 X\r\nlocation: /new\r\ncontent-length: 0\r\n\r\n")
        else:
            writer.write(b"HTTP/1.1 200 X\r\ncontent-length: 4\r\n\r\nhere")
        await writer.drain()

    async with serve(handler, tls_names=NAMES) as server:
        base = f"https://api.test:{server.port}"
        out, _, _ = await call(owner_sessionmaker, worker_sessionmaker, Get, {"path": "/old"}, base_url=base)
        with pytest.raises(OutcomeUnknownError):  # a write follows none
            await call(owner_sessionmaker, worker_sessionmaker, Request, {"path": "/old"}, base_url=base)
    assert out["body"] == "here"
    assert [(r.method, r.target) for r in server.requests] == [("GET", "/old"), ("GET", "/new"), ("POST", "/old")]
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in server.requests)


async def test_plain_http_reaches_only_an_allowlisted_address(owner_sessionmaker, worker_sessionmaker) -> None:
    async with serve(respond(200, b"{}", JSON)) as server:
        base = f"http://api.test:{server.port}"
        out, _, _ = await call(owner_sessionmaker, worker_sessionmaker, Get, {}, base_url=base)
        with pytest.raises(EgressRefused):
            await call(owner_sessionmaker, worker_sessionmaker, Get, {}, base_url=base, allowed=False)
    assert out["status"] == 200 and len(server.requests) == 1


@pytest.mark.parametrize(
    ("connection", "secret"),
    [
        ({"auth_header": "Authorization"}, {}),  # a name without its value
        ({}, {"auth_value": f"Bearer {TOKEN}"}),  # a value without its name
        ({"auth_header": "Host"}, {"auth_value": "evil.example.com"}),  # written past the API's check
        ({"auth_header": "X-HTTP-Method-Override"}, {"auth_value": "DELETE"}),
    ],
)
async def test_half_an_authentication_header_or_a_refused_one_sends_nothing(
    owner_sessionmaker, worker_sessionmaker, connection: dict[str, Any], secret: dict[str, Any]
) -> None:
    async with serve(respond(200, b"{}", JSON), tls_names=NAMES) as server:
        with pytest.raises(ConnectionUnavailable):
            stored = {"base_url": f"https://api.test:{server.port}", **connection}
            await call(owner_sessionmaker, worker_sessionmaker, Get, {}, base_url="", connection=stored, secret=secret)
    assert server.requests == []
