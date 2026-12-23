# SPDX-License-Identifier: Apache-2.0
"""Running a draft through the API: `POST …/draft/simulations` with `If-Match` (the draft revision) and an
`Idempotency-Key`, `{input}` for the workflow or `{target}` for a step alone. It needs `workflow.edit` and `run.start`,
answers 202 with the request, and refuses in the server's words: 409 for another revision, 422 for a draft that can't
run, for seeds, and for a step that can't run alone. `mode: "live"` runs one action for real: it needs
`connection.use` too, and is refused for a whole draft, a control step, or a connection that doesn't work; one that
writes also needs `workflow.publish` and, in `confirm`, its connection's name."""

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from dewpoint.apps.inputs import NOT_FINITE
from dewpoint.core.authz import permissions
from tests.apps.api.test_run_requests_api import JSON, NON_FINITE, as_role, keyed_app, with_number
from tests.apps.api.test_simulation_steps import ended, row, steps
from tests.apps.dispatcher.support import begin, workers
from tests.apps.test_admission import current
from tests.apps.test_admission_drafts import LOOP_GRAPH, STEPS_GRAPH, calling, drafted, simulate
from tests.apps.test_workflow_ops import create, save
from tests.support.connections import add_connection
from tests.support.graphs import G, nid

pytestmark = pytest.mark.usefixtures("development_deployment")
__all__ = ["keyed_app"]  # the run start tests' fixture: the API with fixture keys


def url(ctx: Any, wf: uuid.UUID) -> str:
    return f"/api/v1/t/{ctx.tenant_id}/workflows/{wf}/draft/simulations"


def headers(key: str = "k1", revision: int | str | None = 1) -> dict[str, str]:
    return {"Idempotency-Key": key} | ({} if revision is None else {"If-Match": f'"{revision}"'})


@pytest.fixture
async def ready(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker) -> Any:
    await current(dispatch_sessionmaker)
    return await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, STEPS_GRAPH)


async def test_an_editor_simulates_the_draft_and_gets_its_queued_request(
    keyed_app, ready, owner_sessionmaker, api_settings
) -> None:
    ctx, wf = ready
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    answer = await client.post(url(ctx, wf), json={"input": {}}, headers=headers())
    assert answer.status_code == 202, answer.text
    body = answer.json()
    assert {k: body[k] for k in ("status", "mode", "source", "version_id", "draft_revision", "target_step_id",
                                 "admission_checks")} == {
        "status": "queued", "mode": "simulate", "source": "manual", "version_id": None, "draft_revision": 1,
        "target_step_id": None, "admission_checks": [],
    }  # fmt: skip
    assert body["draft_snapshot_id"] and body["workflow_id"] == str(wf)
    again = await client.post(url(ctx, wf), json={"input": {}}, headers=headers())
    assert (again.status_code, again.json()["id"]) == (202, body["id"])  # an exact retry


@pytest.mark.parametrize(("role", "status"), [("viewer", 403), ("operator", 403), ("editor", 202), ("admin", 202)])
async def test_simulating_needs_workflow_edit_and_run_start(
    keyed_app, ready, owner_sessionmaker, api_settings, role, status
) -> None:
    ctx, wf = ready
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, role)
    answer = await client.post(url(ctx, wf), json={"input": {}}, headers=headers())
    assert answer.status_code == status, answer.text


async def test_the_revision_and_the_key_are_required(keyed_app, ready, owner_sessionmaker, api_settings) -> None:
    ctx, wf = ready
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    for sent, status, code in (
        ({"Idempotency-Key": "k1"}, 428, "revision_required"),
        (headers(revision="x"), 400, "bad_revision"),
        ({"If-Match": "1"}, 428, "idempotency_key_required"),
    ):
        answer = await client.post(url(ctx, wf), json={"input": {}}, headers=sent)
        assert (answer.status_code, answer.json()["error"]) == (status, code)


async def test_another_revision_is_a_conflict_naming_the_drafts(
    keyed_app, ready, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, wf = ready
    await save(api_sessionmaker, ctx, wf, STEPS_GRAPH)
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    answer = await client.post(url(ctx, wf), json={"input": {}}, headers=headers(revision=1))
    assert (answer.status_code, answer.json()) == (409, {"error": "draft_conflict", "draft_revision": 2})


async def test_a_draft_that_cant_run_seeds_and_targets_are_refused_in_the_servers_words(
    keyed_app, ready, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, wf = ready
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    missing = await client.post(url(ctx, wf), json={"target": {"step_id": str(nid("b"))}}, headers=headers("k1"))
    assert missing.status_code == 422
    assert missing.json() == {"error": "seed_missing", "problems": [{
        "code": "seed_missing", "pointer": "/steps/a/output/value",
        "message": "Give this value, or leave it absent if it may be.",
    }]}  # fmt: skip
    alone = await client.post(url(ctx, wf), json={"target": {"step_id": str(uuid.uuid4())}}, headers=headers("k2"))
    assert (alone.status_code, alone.json()["error"]) == (422, "target_invalid")
    both = await client.post(url(ctx, wf), json={"input": {"x": 1}, "target": {"step_id": str(nid("b"))}},
                             headers=headers("k3"))  # fmt: skip
    assert both.status_code == 422
    broken = await create(api_sessionmaker, ctx, G().node("z", "no.such@1").data(), name="broken")
    invalid = await client.post(url(ctx, broken), json={"input": {}}, headers=headers("k4"))
    assert (invalid.status_code, invalid.json()["error"]) == (422, "invalid")
    assert [d["code"] for d in invalid.json()["diagnostics"]] == ["node.unknown_type"]
    looped = await create(api_sessionmaker, ctx, LOOP_GRAPH, name="looped")
    loop = await client.post(url(ctx, looped), json={"target": {"step_id": str(nid("l"))}}, headers=headers("k5"))
    assert (loop.status_code, loop.json()["error"]) == (422, "target_invalid")


async def test_re_running_a_draft_run_or_a_published_child_of_one_is_refused(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """Spec §6.5: a draft run is never run again, on the published version or otherwise: simulate the draft again."""
    from sqlalchemy import text

    from tests.apps.test_admission import published
    from tests.core.retention.support import RECENT, snapshot, tree

    ctx, wf = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings)
    async with owner_sessionmaker() as s:
        active = (await s.execute(text("select active_version_id from workflows where id = :w"), {"w": wf})).scalar()
    rows = {"t": ctx.tenant_id, "w": wf, "v": active, "u": ctx.user.id}
    ran = await tree(owner_sessionmaker, rows, RECENT, snapshot=await snapshot(owner_sessionmaker, rows))
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "operator")
    for n, run_id in enumerate((ran["root"], ran["sub"])):
        answer = await client.post(f"/api/v1/t/{ctx.tenant_id}/runs/{run_id}/rerun", json={},
                                   headers={"Idempotency-Key": f"r{n}"})  # fmt: skip
        assert (answer.status_code, answer.json()["error"]) == (409, "draft_run")


async def test_the_runs_api_shows_a_draft_runs_snapshot_target_and_each_steps_effect(
    keyed_app, ready, owner_sessionmaker, api_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """Spec §6.5: a draft run, queued or started, names its snapshot and its target, and no version (D-b3: readable
    with `run.view`); a step shows what it did besides its output (4d-1a's `effect_preview`)."""
    from sqlalchemy import text

    from tests.apps.dispatcher.support import begin, workers

    ctx, wf = ready
    request = (await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("b"),
                              values={"/steps/a/output/value": 5})).request  # fmt: skip
    viewer = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "viewer")
    listed = await viewer.get(f"/api/v1/t/{ctx.tenant_id}/runs", params={"draft": "only"})  # left out by default
    shown = {k: v for k, v in listed.json()[0].items()
             if k in ("id", "version_id", "draft_snapshot_id", "target_step_id")}  # fmt: skip
    assert shown == {"id": str(request.id), "version_id": None, "draft_snapshot_id": str(request.draft_snapshot_id),
                     "target_step_id": str(nid("b"))}  # fmt: skip
    await workers(owner_sessionmaker)
    await begin(dispatch_sessionmaker, request, api_settings)
    async with owner_sessionmaker() as s, s.begin():  # as the worker's projection leaves it
        await s.execute(text("update run_requests set status = 'started' where id = :i"), {"i": request.id})
        await s.execute(text("update runs set started_at = now() where id = :i"), {"i": request.id})
        await s.execute(text("insert into run_steps (tenant_id, run_id, step_id, iteration_key, attempt, node_key, "
                             "status, effect_preview) values (:t, :r, :s, '', 1, 'b', 'succeeded', :e)"),
                        {"t": ctx.tenant_id, "r": request.id, "s": nid("b"), "e": '{"port": "true"}'})  # fmt: skip
    run = (await viewer.get(f"/api/v1/t/{ctx.tenant_id}/runs/{request.id}")).json()
    assert (run["version_id"], run["draft_snapshot_id"], run["target_step_id"]) == (
        None, str(request.draft_snapshot_id), str(nid("b")),
    )  # fmt: skip
    summary = (await viewer.get(f"/api/v1/t/{ctx.tenant_id}/runs/{request.id}/steps")).json()
    assert [(step["key"], step["final"]["effect"]) for step in summary["steps"]] == [("b", {"port": "true"})]


async def test_a_draft_snapshot_is_read_with_its_graph(
    keyed_app, ready, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    """Spec §6.5: B4a's version read, for a draft run's snapshot (`workflow.view`)."""
    ctx, wf = ready
    request = (await simulate(api_sessionmaker, ctx, wf, api_settings)).request
    viewer = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "viewer")
    base = f"/api/v1/t/{ctx.tenant_id}/workflows"
    answer = await viewer.get(f"{base}/{wf}/draft/snapshots/{request.draft_snapshot_id}")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert (body["id"], body["draft_revision"]) == (str(request.draft_snapshot_id), 1)
    assert [n["key"] for n in body["graph"]["nodes"]] == ["a", "b"] and body["expressions"] == []
    other = await create(api_sessionmaker, ctx, STEPS_GRAPH, name="other")
    for path in (f"{base}/{other}/draft/snapshots/{request.draft_snapshot_id}",
                 f"{base}/{wf}/draft/snapshots/{uuid.uuid4()}"):  # fmt: skip
        assert (await viewer.get(path)).status_code == 404


async def test_a_draft_taking_a_csv_isnt_simulated_whole_and_a_step_of_it_still_is(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """D-b7: whole, it's refused saying so, rows given or not (only an upload gives them); a step of it still runs
    (§7.1)."""
    from tests.apps.test_admission import CSV_GRAPH, TOKEN

    await current(dispatch_sessionmaker)
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, CSV_GRAPH)
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    for n, sent in enumerate(({"token": TOKEN}, {"token": TOKEN, "rows": [], "row_count": 0})):
        answer = await client.post(url(ctx, wf), json={"input": sent}, headers=headers(f"c{n}"))
        assert (answer.status_code, answer.json()["error"]) == (422, "csv_not_simulated"), answer.text
        assert TOKEN not in answer.text
    step = await client.post(url(ctx, wf), json={"target": {"step_id": str(nid("a"))}}, headers=headers("s"))
    assert step.status_code == 202, step.text


@pytest.mark.parametrize("literal", NON_FINITE)
async def test_an_input_or_a_seed_holding_nan_or_an_infinity_is_422_with_the_fixed_reason(
    keyed_app, ready, owner_sessionmaker, api_settings, literal: str
) -> None:
    """As a run's start (#106): the idempotency digest, the claims and Postgres JSONB can't hold such a number. Refused
    first, whatever the key holds, the input's or a seed's, with a fixed reason that never quotes it; nothing is
    recorded."""
    from sqlalchemy import text

    ctx, wf = ready
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    assert (await client.post(url(ctx, wf), json={"input": {}}, headers=headers("used"))).status_code == 202
    refused = (422, {"error": "input_invalid", "messages": [NOT_FINITE]})
    whole = with_number(literal, {"input": {"n": [1.5, {"x": "#"}]}})
    step = with_number(literal, {"target": {"step_id": str(nid("b")), "values": {"/steps/a/output/value": "#"}}})
    for body, key in ((whole, "used"), (whole, "w-new"), (step, "s-new")):
        answer = await client.post(url(ctx, wf), content=body, headers=JSON | headers(key))
        assert (answer.status_code, answer.json()) == refused, key
    async with owner_sessionmaker() as s:
        mine = text("select count(*) from run_requests where workflow_id = :w")
        assert (await s.execute(mine, {"w": wf})).scalar_one() == 1


@pytest.fixture
async def reading(ready, owner_sessionmaker, api_sessionmaker) -> Any:
    """A draft whose one step `call` only reads, through a connection of the tenant's; and the connection."""
    ctx, _ = ready
    cid = await add_connection(owner_sessionmaker, ctx.tenant_id, config={"base_url": "https://dewpoint.test"})
    return ctx, await create(api_sessionmaker, ctx, calling("testkit.http_read@1", cid), name="reading"), cid


def live(step: str = "call") -> dict[str, Any]:
    return {"target": {"step_id": str(nid(step))}, "mode": "live"}


async def test_a_step_that_only_reads_is_run_live_and_its_steps_say_what_was_sent(
    keyed_app, reading, owner_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    ctx, wf, _ = reading
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    answer = await client.post(url(ctx, wf), json=live(), headers=headers())
    assert answer.status_code == 202, answer.text
    body = answer.json()
    assert (body["mode"], body["target_step_id"], body["version_id"]) == ("live", str(nid("call")), None)
    again = await client.post(url(ctx, wf), json=live(), headers=headers())
    assert (again.status_code, again.json()["id"]) == (202, body["id"])  # an exact retry
    other = await client.post(url(ctx, wf), json={"target": live()["target"]}, headers=headers())
    assert (other.status_code, other.json()["error"]) == (409, "idempotency_conflict")  # the same key, simulated
    mine = (await client.get(url(ctx, wf))).json()
    assert [(r["id"], r["mode"]) for r in mine] == [(body["id"], "live")]
    request_id = uuid.UUID(body["id"])
    async with owner_sessionmaker() as s:
        request = (await s.execute(text("select * from run_requests where id = :i"), {"i": request_id})).one()
    await workers(owner_sessionmaker)
    await begin(dispatch_sessionmaker, request, api_settings)
    await row(owner_sessionmaker, ctx, request_id, "call", "", 1, "succeeded", at=1, outcome="applied")
    await ended(owner_sessionmaker, request_id)
    summary = (await client.get(steps(ctx, wf, request_id))).json()
    assert [(x["key"], x["origin"]) for x in summary["steps"]] == [("call", "sent")]
    state = (await client.get(f"{url(ctx, wf)}/{request_id}")).json()
    assert (state["request"]["mode"], state["run"]["status"]) == ("live", "succeeded")


async def test_a_live_step_needs_connection_use_too(
    keyed_app, reading, owner_sessionmaker, api_settings, monkeypatch
) -> None:
    ctx, wf, _ = reading
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    without = permissions.ROLE_PERMISSIONS["editor"] - {permissions.P.CONNECTION_USE}
    monkeypatch.setitem(permissions.ROLE_PERMISSIONS, "editor", without)
    refused = await client.post(url(ctx, wf), json=live(), headers=headers("k1"))
    assert (refused.status_code, refused.json()) == (403, {"error": "forbidden"})
    simulated = await client.post(url(ctx, wf), json={"target": live()["target"]}, headers=headers("k2"))
    assert simulated.status_code == 202, simulated.text


async def test_a_live_run_of_a_draft_or_of_a_control_step_or_with_a_connection_that_fails_is_refused(
    keyed_app, reading, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, wf, cid = reading
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    whole = await client.post(url(ctx, wf), json={"mode": "live"}, headers=headers("k1"))
    assert (whole.status_code, whole.json()["error"]) == (422, "live_step_required")
    graph = G().node("t", "flow.transform@1", {"fields": {"x": 1}}).data()
    control = await create(api_sessionmaker, ctx, graph, name="control")
    refused = await client.post(url(ctx, control), json={**live("t"), "confirm": "lab"}, headers=headers("k2"))
    assert (refused.status_code, refused.json()) == (422, {"error": "live_step_not_read_only", "messages": [
        "Only an action can run for real from a draft, and this step isn't one: simulate it instead."
    ]})  # fmt: skip
    async with owner_sessionmaker() as s, s.begin():
        await s.execute(text("update connections set status = 'error', name = 'lab' where id = :i"), {"i": cid})
    failing = await client.post(url(ctx, wf), json=live(), headers=headers("k3"))
    assert (failing.status_code, failing.json()) == (409, {"error": "connection_unusable", "messages": [
        "The connection `lab` failed its last check: verify it on the Connections page first."
    ]})  # fmt: skip
    bad = await client.post(url(ctx, wf), json={**live(), "mode": "for real"}, headers=headers("k4"))
    assert bad.status_code == 422
    async with owner_sessionmaker() as s:
        assert (await s.execute(text("select count(*) from run_requests"))).scalar_one() == 0


@pytest.fixture
async def writing(reading, owner_sessionmaker, api_sessionmaker) -> Any:
    """A draft whose one step `call` writes through the connection `lab`; and the connection."""
    ctx, _, cid = reading
    async with owner_sessionmaker() as s, s.begin():
        await s.execute(text("update connections set name = 'lab' where id = :i"), {"i": cid})
    return ctx, await create(api_sessionmaker, ctx, calling("testkit.http_call@1", cid), name="writing"), cid


async def test_an_editor_runs_a_writing_step_live_by_typing_its_connections_name(
    keyed_app, writing, owner_sessionmaker, api_settings
) -> None:
    ctx, wf, _ = writing
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    body = {**live(), "confirm": "lab"}
    answer = await client.post(url(ctx, wf), json=body, headers=headers())
    assert answer.status_code == 202, answer.text
    assert (answer.json()["mode"], answer.json()["status"]) == ("live", "queued")
    again = await client.post(url(ctx, wf), json=body, headers=headers())
    assert (again.status_code, again.json()["id"]) == (202, answer.json()["id"])  # an exact retry
    async with owner_sessionmaker() as s:
        assert (await s.execute(text("select write_confirmed from run_requests"))).scalars().all() == [True]


async def test_a_live_write_needs_workflow_publish_too(
    keyed_app, writing, reading, owner_sessionmaker, api_settings, monkeypatch
) -> None:
    ctx, wf, _ = writing
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    without = permissions.ROLE_PERMISSIONS["editor"] - {permissions.P.WORKFLOW_PUBLISH}
    monkeypatch.setitem(permissions.ROLE_PERMISSIONS, "editor", without)
    refused = await client.post(url(ctx, wf), json={**live(), "confirm": "lab"}, headers=headers("k1"))
    assert (refused.status_code, refused.json()) == (403, {"error": "forbidden"})
    async with owner_sessionmaker() as s:
        assert (await s.execute(text("select count(*) from run_requests"))).scalar_one() == 0
        entries = text("select count(*) from audit_log where action = 'run.request'")
        assert (await s.execute(entries)).scalar_one() == 0
    read = await client.post(url(ctx, reading[1]), json=live(), headers=headers("k2"))
    assert read.status_code == 202, read.text


async def test_an_unconfirmed_live_write_is_422_and_its_refusal_is_committed(
    keyed_app, writing, owner_sessionmaker, api_settings
) -> None:
    ctx, wf, cid = writing
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    body = {**live(), "confirm": "Lab"}
    refused = await client.post(url(ctx, wf), json=body, headers=headers("k1"))
    assert (refused.status_code, refused.json()["error"]) == (422, "live_write_unconfirmed")
    assert len(refused.json()["messages"]) == 1
    again = await client.post(url(ctx, wf), json=body, headers=headers("k1"))
    assert (again.status_code, again.json()) == (422, refused.json())  # an exact retry, never a 202
    corrected = await client.post(url(ctx, wf), json={**live(), "confirm": "lab"}, headers=headers("k1"))
    assert (corrected.status_code, corrected.json()["error"]) == (409, "idempotency_conflict")
    async with owner_sessionmaker() as s:
        rows = (await s.execute(text("select status, reason, write_confirmed from run_requests"))).all()
        found = text("select details from audit_log where action = 'run.request'")
        [details] = (await s.execute(found)).scalars()
    assert rows == [("refused", "live_write_unconfirmed", False)]
    assert (details["writes"], details["connection_id"], details["status"]) == (True, str(cid), "refused")


async def test_a_live_write_through_no_connection_or_a_failing_one_is_refused(
    keyed_app, writing, owner_sessionmaker, api_sessionmaker, api_settings, admin_sessionmaker
) -> None:
    ctx, wf, cid = writing
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    none = await create(api_sessionmaker, ctx, G().node("call", "testkit.ambiguous_send@1", {}).data(), name="none")
    refused = await client.post(url(ctx, none), json={**live(), "confirm": "lab"}, headers=headers("k1"))
    assert (refused.status_code, refused.json()["error"]) == (422, "live_step_no_connection")
    assert len(refused.json()["messages"]) == 1
    async with owner_sessionmaker() as s, s.begin():
        await s.execute(text("update connections set status = 'error' where id = :i"), {"i": cid})
    failing = await client.post(url(ctx, wf), json={**live(), "confirm": "lab"}, headers=headers("k2"))
    assert (failing.status_code, failing.json()) == (409, {"error": "connection_unusable", "messages": [
        "The connection `lab` failed its last check: verify it on the Connections page first."
    ]})  # fmt: skip


async def test_a_confirmation_is_200_characters_at_most(keyed_app, writing, owner_sessionmaker, api_settings) -> None:
    ctx, wf, _ = writing
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    long = await client.post(url(ctx, wf), json={**live(), "confirm": "x" * 201}, headers=headers())
    assert (long.status_code, long.json()) == (422, {"error": "invalid", "fields": ["confirm"]})
