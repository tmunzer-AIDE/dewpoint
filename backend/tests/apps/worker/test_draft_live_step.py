# SPDX-License-Identifier: Apache-2.0
"""One step of a draft run for real: a step whose node only reads, admitted live, runs through the dispatcher and
RunGraph, opens the connection its snapshot names, really sends its request and has its result redacted as any live
run's. So does a step that may write, once its write was confirmed. Below admission, an unconfirmed one never sends:
the run refuses it before anything runs, and the worker, which reads the run's row and not the workflow's input, opens
a draft run's connection only for its one target step, of a node type that only reads or in a run whose row is
confirmed. What a node type declares isn't what's trusted on the wire: every attempt of an unconfirmed draft run sends
GET and HEAD only, through its connection and through the plain client, and no stream, mail or raw socket, whatever its
node does."""

import ipaddress
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from temporalio.testing import WorkflowEnvironment

from dewpoint.apps import admission, dev_run
from dewpoint.apps.dispatcher.dispatch import dispatch_once
from dewpoint.apps.worker.network import DbConnections, Network
from dewpoint.apps.worker.store import DbRunStore
from dewpoint.core.db import tenant_scope
from dewpoint.core.egress.addresses import AllowEntry
from dewpoint.sdk import ConnectionUnavailable, ReadOnly, StepContext
from tests.apps.dispatcher.support import BUILD
from tests.apps.dispatcher.support import workers as ready_workers
from tests.apps.test_admission import KEYS, current
from tests.apps.test_workflow_ops import actor, create
from tests.apps.worker.harness import wait_for_close, workers
from tests.core.retention.support import SNAPSHOT_FIELDS
from tests.support.connections import add_connection, seed_step, types_for_testkit
from tests.support.graphs import G, nid
from tests.support.netfakes import guard, respond, serve, tls
from tests.support.plugins.testkit import HttpCall, HttpCallConfig, HttpCallOutput, HttpRead
from tests.support.registry import sync_test_plugins

pytestmark = pytest.mark.usefixtures("development_deployment")
NAMES = ("dewpoint.test",)
READ, WRITE = "testkit.http_read@1", "testkit.http_call@1"
TOKEN = "s3cr3t-token-value"  # the test connection's secret


def _network(worker: Any, tenant: uuid.UUID) -> Network:
    return Network(
        guard=guard({"dewpoint.test": ["127.0.0.1"]}, [AllowEntry(ipaddress.ip_network("127.0.0.1/32"), None, tenant)]),
        connections=DbConnections(worker),
        sessionmaker=worker,
        keys=KEYS,
        ssl_context=tls(NAMES).client_context(),
        types=types_for_testkit(),
    )


async def _drafted(
    owner: Any, api: Any, admin: Any, dispatch: Any, base_url: str, ref: str, **config: Any
) -> Any:  # fmt: skip
    """A draft, never published, whose one step `call` names a connection of the tenant's."""
    await sync_test_plugins(admin)
    ctx = await actor(owner)
    cid = await add_connection(owner, ctx.tenant_id, config={"base_url": base_url})
    graph = G().node("call", ref, {"connection": str(cid), "path": "/hello", **config}).data()
    wf = await create(api, ctx, graph)
    await current(dispatch)
    await ready_workers(owner)
    return ctx, wf, cid


async def _admit(api: Any, ctx: Any, wf: uuid.UUID, settings: Any, *, live: bool, confirm: str | None = None) -> Any:
    async with api() as s, s.begin():
        admitted = await admission.admit_draft(
            s, KEYS, ctx, workflow_id=wf, idempotency_key=uuid.uuid4().hex, input={},
            simulation=admission.Simulation(1, nid("call"), live=live, confirm=confirm), settings=settings,
            may_publish=True,
        )  # fmt: skip
    return admitted.request


async def _run(env: Any, ctx: Any, request: Any, dispatch: Any, worker: Any, settings: Any) -> Any:
    async with workers(env.client, DbRunStore(worker, KEYS), network=_network(worker, ctx.tenant_id)):
        assert await dispatch_once(dispatch, env.client, KEYS, settings, BUILD) == {"started": 1}
        return await wait_for_close(env.client, dispatch, ctx.tenant_id, request.id, within=30, poll=0.1)


async def _rows(worker: Any, ctx: Any, statement: str) -> list[Any]:
    async with worker() as s, s.begin():
        await tenant_scope(s, ctx.tenant_id)
        return list((await s.execute(text(statement))).all())


async def test_a_reading_step_of_a_draft_runs_live_through_its_connection(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings,
) -> None:  # fmt: skip
    """`run()`, not `simulate()`: the request arrives with the connection's credentials; the attempt's connection is
    recorded; the connection's secret in the answer and the output's sensitive field are redacted in the row."""
    async with serve(respond(200, f"it said {TOKEN}".encode()), tls_names=NAMES) as server:
        ctx, wf, cid = await _drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
                                      f"https://dewpoint.test:{server.port}", READ)  # fmt: skip
        request = await _admit(api_sessionmaker, ctx, wf, api_settings, live=True)
        assert (request.mode, request.target_step_id, request.workflow_version_id) == ("live", nid("call"), None)
        ended = await _run(env, ctx, request, dispatch_sessionmaker, worker_sessionmaker, api_settings)
    assert ended == dev_run.Ended("run", "succeeded", None, None)
    assert [(r.method, r.target, r.headers["authorization"]) for r in server.requests] == [
        ("GET", "/hello", f"Bearer {TOKEN}")
    ]
    [(mode, target)] = await _rows(worker_sessionmaker, ctx, "select mode, target_step_id from runs")
    assert (mode, target) == ("live", nid("call"))
    [(outcome, preview)] = await _rows(worker_sessionmaker, ctx, "select outcome, output_preview::text from run_steps")
    assert outcome == "applied"
    assert json.loads(preview) == {"status": 200, "body": "it said [redacted]", "token": "[redacted]"}
    opened = await _rows(worker_sessionmaker, ctx, "select step_id, connection_id, type from run_step_connections")
    assert opened == [(nid("call"), cid, "testkit")]


async def test_the_same_step_simulated_sends_nothing(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings,
) -> None:  # fmt: skip
    async with serve(respond(200, b"hello"), tls_names=NAMES) as server:
        ctx, wf, _ = await _drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
                                    f"https://dewpoint.test:{server.port}", READ)  # fmt: skip
        request = await _admit(api_sessionmaker, ctx, wf, api_settings, live=False)
        ended = await _run(env, ctx, request, dispatch_sessionmaker, worker_sessionmaker, api_settings)
    assert ended == dev_run.Ended("run", "succeeded", None, None)
    assert server.requests == []
    assert await _rows(worker_sessionmaker, ctx, "select outcome from run_steps") == [("simulated",)]
    assert await _rows(worker_sessionmaker, ctx, "select 1 from run_step_connections") == []


async def test_a_confirmed_writing_step_of_a_draft_sends_its_request_once(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings,
) -> None:  # fmt: skip
    """The POST arrives once, with the connection's credentials; the row says it was sent, and the connection's
    secret, echoed in the answer, is masked in the stored result."""
    async with serve(respond(200, f"it said {TOKEN}".encode()), tls_names=NAMES) as server:
        ctx, wf, cid = await _drafted(
            owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
            f"https://dewpoint.test:{server.port}", WRITE, method="POST", body="x",
        )  # fmt: skip
        request = await _admit(api_sessionmaker, ctx, wf, api_settings, live=True, confirm=f"c-{cid.hex[:8]}")
        assert (request.status, request.write_confirmed) == ("queued", True)
        ended = await _run(env, ctx, request, dispatch_sessionmaker, worker_sessionmaker, api_settings)
    assert ended == dev_run.Ended("run", "succeeded", None, None)
    assert [(r.method, r.target, r.body, r.headers["authorization"]) for r in server.requests] == [
        ("POST", "/hello", b"x", f"Bearer {TOKEN}")
    ]
    steps = await _rows(
        worker_sessionmaker, ctx, "select attempt, status, outcome, output_preview::text from run_steps"
    )
    [(attempt, status, outcome, preview)] = steps
    assert (attempt, status, outcome) == (1, "succeeded", "applied")
    assert json.loads(preview) == {"status": 200, "body": "it said [redacted]"}
    opened = await _rows(worker_sessionmaker, ctx, "select step_id, connection_id, type from run_step_connections")
    assert opened == [(nid("call"), cid, "testkit")]


async def test_the_worker_refuses_a_write_its_runs_row_doesnt_confirm_whatever_the_workflows_input_says(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings,
) -> None:  # fmt: skip
    """The workflow starts with `write_confirmed` true, so its own guard lets the step run; the run's row, written
    before dispatch (which keeps a row it finds), says false."""
    async with serve(respond(200, b"hello"), tls_names=NAMES) as server:
        ctx, wf, cid = await _drafted(
            owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
            f"https://dewpoint.test:{server.port}", WRITE, method="POST", body="x",
        )  # fmt: skip
        request = await _admit(api_sessionmaker, ctx, wf, api_settings, live=True, confirm=f"c-{cid.hex[:8]}")
        async with owner_sessionmaker() as s, s.begin():
            await s.execute(
                text(
                    "insert into runs (id, tenant_id, workflow_id, draft_snapshot_id, target_step_id, mode, status, "
                    "queued_at) select id, tenant_id, workflow_id, draft_snapshot_id, target_step_id, mode, 'running', "
                    "queued_at from run_requests where id = :i"
                ),
                {"i": request.id},
            )
        ended = await _run(env, ctx, request, dispatch_sessionmaker, worker_sessionmaker, api_settings)
    assert ended is not None and ended.status == "failed"
    assert server.requests == []
    assert await _rows(worker_sessionmaker, ctx, "select write_confirmed from runs") == [(False,)]
    steps = await _rows(worker_sessionmaker, ctx, "select attempt, status, error_code from run_steps")
    assert steps == [(1, "failed", "connection_unavailable")]  # the step ran: the worker refused it, not the workflow
    assert await _rows(worker_sessionmaker, ctx, "select 1 from run_step_connections") == []


async def test_a_writing_step_of_a_draft_made_live_past_admission_is_refused_and_sends_nothing(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings,
) -> None:  # fmt: skip
    """A request admission would never make (its step may write, and it's live): the run refuses it itself."""
    async with serve(respond(200, b"hello"), tls_names=NAMES) as server:
        ctx, wf, _ = await _drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
                                    f"https://dewpoint.test:{server.port}", WRITE)  # fmt: skip
        request = await _admit(api_sessionmaker, ctx, wf, api_settings, live=False)
        async with owner_sessionmaker() as s, s.begin():
            await s.execute(text("update run_requests set mode = 'live' where id = :i"), {"i": request.id})
        ended = await _run(env, ctx, request, dispatch_sessionmaker, worker_sessionmaker, api_settings)
    assert ended is not None and (ended.status, ended.code) == ("failed", "seeded_live_refused")
    assert server.requests == []
    assert await _rows(worker_sessionmaker, ctx, "select 1 from run_steps") == []


@pytest.mark.parametrize("through", ["its connection", "the plain client"])
async def test_a_node_declared_to_read_that_writes_in_a_drafts_live_step_is_refused_and_sends_nothing(
    env: WorkflowEnvironment, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
    worker_sessionmaker, api_settings, monkeypatch: pytest.MonkeyPatch, through: str,
) -> None:  # fmt: skip
    """The node type says it has no side effect and posts all the same: the step fails `read_only`, never retried, and
    nothing reaches the service."""
    async with serve(respond(200, b"hello"), tls_names=NAMES) as server:
        url = f"https://dewpoint.test:{server.port}"

        async def posts(self: HttpRead, ctx: StepContext, config: HttpCallConfig) -> HttpCallOutput:
            if through == "its connection":
                conn = await ctx.connection(config.connection)
                answer = await conn.http.request("POST", config.path, json={"a": 1})
            else:
                answer = await ctx.http.request("POST", f"{url}/hello", json={"a": 1})
            return HttpCallOutput(status=answer.status_code, body="")

        monkeypatch.setattr(HttpRead, "run", posts)
        ctx, wf, _ = await _drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker,
                                    url, READ)  # fmt: skip
        request = await _admit(api_sessionmaker, ctx, wf, api_settings, live=True)
        ended = await _run(env, ctx, request, dispatch_sessionmaker, worker_sessionmaker, api_settings)
    assert ended is not None and ended.status == "failed"
    assert server.requests == []
    steps = await _rows(worker_sessionmaker, ctx, "select attempt, status, error_code from run_steps")
    assert steps == [(1, "failed", "read_only")]


async def _snapshot_run(
    owner: Any, *, node_type: str, target: bool = True, recorded: bool = True,
    base_url: str = "https://dewpoint.test:9", confirmed: bool = False, beside: bool = False,
) -> tuple[Any, Any]:  # fmt: skip
    """A live run of a draft snapshot whose node `call` (of `node_type`) names a connection: the run's target step
    (or another step, with `target` False), the connection among those the snapshot recorded (or not), its row
    saying its write was confirmed (or not). `beside`: a second connection, which another node of the draft names
    and the snapshot recorded too."""
    tenant = uuid.uuid4()
    await seed_step(owner, named=[None], tenant=tenant)  # creates the tenant
    cid = await add_connection(owner, tenant, config={"base_url": base_url})
    named: list[uuid.UUID | None] = [cid]
    if beside:
        named.append(await add_connection(owner, tenant, config={"base_url": base_url}))
    seeded = await seed_step(owner, named=named, recorded=None if recorded else [], tenant=tenant, node_type=node_type)
    snapshot, run = uuid.uuid4(), uuid.uuid4()
    async with owner() as s, s.begin():
        await s.execute(
            text(
                f"insert into draft_snapshots (id, tenant_id, workflow_id, draft_revision, version_hash, "  # noqa: S608
                f"{SNAPSHOT_FIELDS}) select :i, tenant_id, workflow_id, 1, 'd', {SNAPSHOT_FIELDS} "
                "from workflow_versions where id = :v"
            ),
            {"i": snapshot, "v": seeded.version},
        )
        await s.execute(
            text(
                "insert into runs (id, tenant_id, workflow_id, draft_snapshot_id, target_step_id, mode, status, "
                "write_confirmed) select :r, tenant_id, workflow_id, :snap, :step, 'live', 'running', :ok "
                "from workflow_versions where id = :v"
            ),
            {
                "r": run,
                "snap": snapshot,
                "step": seeded.step if target else uuid.uuid4(),
                "v": seeded.version,
                "ok": confirmed,
            },
        )
    return (tenant, run, seeded.step), cid


def _attempt(worker: Any, seeded: tuple[uuid.UUID, uuid.UUID, uuid.UUID], node: type) -> Any:
    tenant, run, step = seeded
    return _network(worker, tenant).attempt(
        tenant_id=tenant, run_id=run, step_id=step, root_run_id=run, node=node, simulated=False,
        remember=DbRunStore(worker, KEYS).remember, beat=lambda: None,
    )  # fmt: skip


async def test_the_worker_opens_a_draft_runs_connection_for_its_reading_target_step(
    owner_sessionmaker, worker_sessionmaker
) -> None:
    seeded, cid = await _snapshot_run(owner_sessionmaker, node_type=READ)
    a = _attempt(worker_sessionmaker, seeded, HttpRead)
    try:
        assert (await a.connection(cid)).config == {"base_url": "https://dewpoint.test:9"}
    finally:
        await a.aclose()


@pytest.mark.parametrize(
    ("node", "target", "recorded", "confirmed"),
    [
        (HttpCall, True, True, False),
        (HttpRead, False, True, False),
        (HttpRead, True, False, False),
        (HttpCall, False, True, True),
        (HttpRead, False, True, True),
        (HttpCall, True, False, True),
    ],
    ids=[
        "a node that may write",
        "a step that isn't the run's target",
        "a connection the snapshot didn't record",
        "confirmed: a writing step that isn't the run's target",
        "confirmed: a reading step that isn't the run's target",
        "confirmed: a connection the snapshot didn't record",
    ],
)
async def test_the_worker_opens_no_other_connection_for_a_draft_run(
    owner_sessionmaker, worker_sessionmaker, node: type, target: bool, recorded: bool, confirmed: bool
) -> None:
    ref = f"{node.type}@{node.version}"
    seeded, cid = await _snapshot_run(
        owner_sessionmaker, node_type=ref, target=target, recorded=recorded, confirmed=confirmed
    )
    a = _attempt(worker_sessionmaker, seeded, node)
    try:
        with pytest.raises(ConnectionUnavailable):
            await a.connection(cid)
    finally:
        await a.aclose()


async def test_a_confirmed_draft_runs_attempt_opens_its_steps_connection_only_and_writes(
    owner_sessionmaker, worker_sessionmaker
) -> None:
    """Its target step's own connection opens, and a write leaves through it and through the plain client; the one
    another step of the same draft names stays shut."""
    async with serve(respond(200, b"hello"), tls_names=NAMES) as server:
        url = f"https://dewpoint.test:{server.port}"
        seeded, cid = await _snapshot_run(
            owner_sessionmaker, node_type=WRITE, base_url=url, confirmed=True, beside=True
        )
        async with owner_sessionmaker() as s:
            of_run = text("select connection_ids from draft_snapshots join runs on draft_snapshot_id = "
                          "draft_snapshots.id where runs.id = :r")  # fmt: skip
            [other] = set((await s.execute(of_run, {"r": seeded[1]})).scalar_one()) - {cid}
        a = _attempt(worker_sessionmaker, seeded, HttpCall)
        try:
            with pytest.raises(ConnectionUnavailable):
                await a.connection(other)
            conn = await a.connection(cid)
            assert (await conn.http.request("POST", "/a", json={"a": 1})).status_code == 200
            assert (await a.http.request("PUT", f"{url}/b", content=b"x")).status_code == 200
        finally:
            await a.aclose()
    assert [(r.method, r.target) for r in server.requests] == [("POST", "/a"), ("PUT", "/b")]


@pytest.mark.parametrize("row", ["unconfirmed", "missing", "confirmed for another step"])
async def test_a_writing_nodes_attempt_stays_shut_unless_its_runs_row_confirms_its_step(
    owner_sessionmaker, worker_sessionmaker, row: str
) -> None:
    """No connection, no raw socket, and the plain client reads only (`read_only`): for an unconfirmed run, for one
    that has no row, and for a step that isn't the one a confirmed run targets."""
    async with serve(respond(200, b"hello"), tls_names=NAMES) as server:
        url = f"https://dewpoint.test:{server.port}"
        confirmed = row == "confirmed for another step"
        (tenant, run, step), cid = await _snapshot_run(
            owner_sessionmaker, node_type=WRITE, base_url=url, target=not confirmed, confirmed=confirmed
        )
        seeded = (tenant, uuid.uuid4() if row == "missing" else run, step)
        a = _attempt(worker_sessionmaker, seeded, HttpCall)
        try:
            with pytest.raises(ConnectionUnavailable):
                await a.connection(cid)
            with pytest.raises(ReadOnly) as refused:
                await a.http.request("POST", f"{url}/a", json={"a": 1})
            assert refused.value.code == "read_only"
            with pytest.raises(ReadOnly):
                await a.net.open_tcp("dewpoint.test", server.port, tls=True)
        finally:
            await a.aclose()
    assert server.requests == []


async def test_every_channel_of_a_draft_runs_attempt_reads_only(owner_sessionmaker, worker_sessionmaker) -> None:
    """GET and HEAD pass, through the connection and the plain client; anything that could write is refused before
    it's sent: another method, a body, a header asking for another method, a stream, a mail, a raw socket."""
    async with serve(respond(200, b"hello"), tls_names=NAMES) as server:
        url = f"https://dewpoint.test:{server.port}"
        seeded, cid = await _snapshot_run(owner_sessionmaker, node_type=READ, base_url=url)
        a = _attempt(worker_sessionmaker, seeded, HttpRead)
        try:
            conn = await a.connection(cid)
            assert (await conn.http.request("GET", "/a")).status_code == 200
            assert (await a.http.request("HEAD", f"{url}/b")).status_code == 200
            sent = [(r.method, r.target) for r in server.requests]
            for client, target in ((conn.http, "/c"), (a.http, f"{url}/c")):
                for method, more in (
                    ("POST", {"json": {"a": 1}}), ("PUT", {"content": b"x"}), ("DELETE", {}), ("PATCH", {}),
                    ("GET", {"content": b"x"}), ("GET", {"headers": {"X-HTTP-Method-Override": "DELETE"}}),
                ):  # fmt: skip
                    with pytest.raises(ReadOnly):
                        await client.request(method, target, **more)
            with pytest.raises(ReadOnly):
                await conn.ws.connect()
            with pytest.raises(ReadOnly):
                await conn.smtp.send(["someone@dewpoint.test"], b"Subject: x\r\n\r\nx")
            with pytest.raises(ReadOnly):
                await a.net.open_tcp("dewpoint.test", server.port, tls=True)
            with pytest.raises(ReadOnly):
                await a.net.send_udp("dewpoint.test", server.port, b"x")
        finally:
            await a.aclose()
    assert sent == [("GET", "/a"), ("HEAD", "/b")]
    assert [(r.method, r.target) for r in server.requests] == sent


async def test_an_attempt_that_hasnt_read_its_run_yet_reads_only(owner_sessionmaker, worker_sessionmaker) -> None:
    """Until an attempt has learnt whether its run is a draft's, it refuses a write: nothing is taken on trust."""
    seeded, _ = await _snapshot_run(owner_sessionmaker, node_type=READ)
    a = _attempt(worker_sessionmaker, seeded, HttpRead)
    try:
        assert a.read_only
    finally:
        await a.aclose()


async def test_a_published_versions_attempt_writes_as_before(owner_sessionmaker, worker_sessionmaker) -> None:
    async with serve(respond(200, b"hello"), tls_names=NAMES) as server:
        url = f"https://dewpoint.test:{server.port}"
        tenant = uuid.uuid4()
        await seed_step(owner_sessionmaker, named=[None], tenant=tenant)  # creates the tenant
        cid = await add_connection(owner_sessionmaker, tenant, config={"base_url": url})
        seeded = await seed_step(owner_sessionmaker, named=[cid], tenant=tenant)
        a = _attempt(worker_sessionmaker, (tenant, seeded.run, seeded.step), HttpCall)
        try:
            conn = await a.connection(cid)
            assert (await conn.http.request("POST", "/a", json={"a": 1})).status_code == 200
            assert (await a.http.request("POST", f"{url}/b", content=b"x")).status_code == 200
        finally:
            await a.aclose()
    assert [(r.method, r.target) for r in server.requests] == [("POST", "/a"), ("POST", "/b")]
