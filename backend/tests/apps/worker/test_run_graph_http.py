# SPDX-License-Identifier: Apache-2.0
"""The HTTP API plugin end to end: a published workflow reading from an API and sending to it runs through admission,
the dispatcher and RunGraph against a local server (vetted, pinned and TLS-checked by the guard):

- every request carries the connection's authentication header, which the runtime attaches;
- the read's parsed body feeds the write through a ref;
- an answer that repeats the header's value, or its token alone, is masked in the steps' stored previews;
- a 404 fails the read with `http.not_found`, shown as the plugin wrote it;
- simulated, nothing is sent."""

import asyncio
import ipaddress
import json
from typing import Any

import pytest
from sqlalchemy import text
from temporalio.testing import WorkflowEnvironment

from dewpoint.apps import dev_run
from dewpoint.apps.dispatcher.dispatch import dispatch_once
from dewpoint.apps.plugin_loader import sync_installed
from dewpoint.apps.worker.network import DbConnections, Network, worker_types
from dewpoint.apps.worker.store import DbRunStore
from dewpoint.core.db import tenant_scope
from dewpoint.core.egress.addresses import AllowEntry
from dewpoint.plugins.flow import PLUGIN as FLOW
from dewpoint.plugins.http import PLUGIN as HTTP
from tests.apps.dispatcher.support import BUILD
from tests.apps.dispatcher.support import workers as ready_workers
from tests.apps.test_admission import KEYS, current
from tests.apps.test_workflow_ops import actor, create, publish
from tests.apps.worker.harness import wait_for_close, workers
from tests.support.connections import add_connection
from tests.support.graphs import G, ref
from tests.support.netfakes import Request, guard, serve, tls

pytestmark = pytest.mark.usefixtures("development_deployment")
HOST = "api.test"
NAMES = (HOST,)
TOKEN = "tok-" + "s3cr3t" * 5
VALUE = f"Bearer {TOKEN}"


async def api(request: Request, writer: asyncio.StreamWriter) -> None:
    """Echoes a read's credentials back, as a careless API might; takes a write; has nothing anywhere else."""
    if request.method == "GET" and request.target.startswith("/v1/whoami"):
        status, body = 200, {"id": 42, "seen": request.headers.get("authorization"), "token": TOKEN}
    elif request.method == "PUT" and request.target == "/v1/users/42":
        status, body = 200, {"saved": json.loads(request.body)}
    else:
        status, body = 404, {"detail": f"nothing here for {request.headers.get('authorization')}"}
    raw = json.dumps(body).encode()
    writer.write(f"HTTP/1.1 {status} X\r\ncontent-type: application/json\r\ncontent-length: {len(raw)}\r\n\r\n".encode()
                 + raw)  # fmt: skip
    await writer.drain()


async def _published(owner: Any, api_: Any, admin: Any, dispatch: Any, settings: Any, port: int, path: str) -> Any:
    async with admin() as s, s.begin():
        await sync_installed(s, [FLOW, HTTP])
    ctx = await actor(owner)
    config = {"base_url": f"https://{HOST}:{port}/v1", "auth_header": "Authorization"}
    cid = str(await add_connection(owner, ctx.tenant_id, type_key="http", config=config, secret={"auth_value": VALUE}))
    g = G()
    g.node("read", "http.get@1", {"connection": cid, "path": path, "query": {"tag": ["a", "b"]},
                                  "headers": {"Accept": "application/json"}})  # fmt: skip
    g.node("write", "http.request@1", {"connection": cid, "method": "PUT", "path": "/users/42",
                                       "body": {"id": ref("steps.read.output.body.id", default=None),
                                                "status": ref("steps.read.output.status"),
                                                "whole": ref("steps.read.output.body")}})  # fmt: skip
    g.edge("read", "write")
    wf = await create(api_, ctx, g.data())
    published = await publish(api_, ctx, wf, settings)
    assert published.version is not None, published
    await current(dispatch)
    await ready_workers(owner)
    return ctx, wf


async def _run(env: Any, ctx: Any, wf: Any, dispatch: Any, worker: Any, settings: Any, *, simulate: bool) -> Any:
    loopback = AllowEntry(ipaddress.ip_network("127.0.0.1/32"), None, ctx.tenant_id)
    network = Network(
        guard=guard({HOST: ["127.0.0.1"]}, [loopback]), connections=DbConnections(worker), sessionmaker=worker,
        keys=KEYS, ssl_context=tls(NAMES).client_context(), types=worker_types([HTTP]),
    )  # fmt: skip
    request = await dev_run.admit(dispatch, KEYS, tenant_id=ctx.tenant_id, workflow_id=wf, input={},
                                  simulate=simulate, idempotency_key=f"http-{simulate}")  # fmt: skip
    async with workers(env.client, DbRunStore(worker, KEYS), plugins=(HTTP,), network=network):
        assert await dispatch_once(dispatch, env.client, KEYS, settings, BUILD) == {"started": 1}
        return request, await wait_for_close(env.client, dispatch, ctx.tenant_id, request.id, within=60, poll=0.1)


async def _steps(worker: Any, tenant: Any) -> list[Any]:
    async with worker() as s, s.begin():
        await tenant_scope(s, tenant)
        return list((await s.execute(text(
            "select node_key, status, error_code, output_preview::text, input_preview::text, error_message, outcome "
            "from run_steps where status <> 'not_started' order by node_key"
        ))).all())  # fmt: skip


async def test_a_read_feeds_a_write_and_an_echoed_secret_is_masked_where_it_is_stored(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings,
) -> None:  # fmt: skip
    async with serve(api, tls_names=NAMES) as server:
        ctx, wf = await _published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
                                   api_settings, server.port, "/whoami")  # fmt: skip
        _, ended = await _run(env, ctx, wf, dispatch_sessionmaker, worker_sessionmaker, api_settings, simulate=False)
    assert ended == dev_run.Ended("run", "succeeded", None, None), ended
    assert [(r.method, r.target) for r in server.requests] == [("GET", "/v1/whoami?tag=a&tag=b"),
                                                                ("PUT", "/v1/users/42")]  # fmt: skip
    assert all(r.headers["authorization"] == VALUE for r in server.requests)
    sent = json.loads(server.requests[1].body)  # the read's parsed body, through refs: a part of it needs a default
    assert (sent["id"], sent["status"], sent["whole"]["id"]) == (42, 200, 42)
    rows = await _steps(worker_sessionmaker, ctx.tenant_id)
    assert [(r[0], r[1]) for r in rows] == [("read", "succeeded"), ("write", "succeeded")]
    read = json.loads(rows[0][3])
    assert read["status"] == 200 and read["body"]["id"] == 42  # the answer is there
    assert all(TOKEN not in (r[3] or "") + (r[4] or "") for r in rows)  # and its echo of the secret isn't
    assert read["body"]["seen"] != VALUE and read["body"]["token"] != TOKEN


async def test_a_404_fails_the_read_with_its_status_as_the_code(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings,
) -> None:  # fmt: skip
    async with serve(api, tls_names=NAMES) as server:
        ctx, wf = await _published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
                                   api_settings, server.port, "/missing")  # fmt: skip
        _, ended = await _run(env, ctx, wf, dispatch_sessionmaker, worker_sessionmaker, api_settings, simulate=False)
    assert ended is not None and ended.status == "failed", ended
    assert [r.method for r in server.requests] == ["GET"]  # a 404 isn't retried, and the write never ran
    [row] = await _steps(worker_sessionmaker, ctx.tenant_id)
    assert (row[0], row[1], row[2]) == ("read", "failed", "http.not_found")
    assert row[5] == "The server answered 404: nothing is at this path." and TOKEN not in str(tuple(row))
    assert row[6] == "applied"  # the request got its answer: the run's page says it was sent


async def test_simulated_nothing_is_sent(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings,
) -> None:  # fmt: skip
    async with serve(api, tls_names=NAMES) as server:
        ctx, wf = await _published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
                                   api_settings, server.port, "/whoami")  # fmt: skip
        _, ended = await _run(env, ctx, wf, dispatch_sessionmaker, worker_sessionmaker, api_settings, simulate=True)
    assert ended is not None and ended.status == "succeeded", ended
    assert server.requests == []
    rows = await _steps(worker_sessionmaker, ctx.tenant_id)
    assert [json.loads(r[3]) for r in rows] == [{"status": 200, "content_type": None, "body": None}] * 2
