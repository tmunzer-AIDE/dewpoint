# SPDX-License-Identifier: Apache-2.0
"""A draft simulation's admission (B8; the simulation design §6.3): frozen on a snapshot of the revision it names, of
a workflow never published or disabled; an exact retry is the original request whatever the draft became; what can't
run blocks it, what a simulation never meets is reported and kept; the input checked against the draft's trigger
schema, or a step's seeds against its contract, marked where sensitive. A step asked for live: a reading action as it
is, a writing one only once its connection's name is typed, its refusals kept with their audit entry."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import text

from dewpoint.apps import admission
from dewpoint.apps.inputs import RESERVED_INPUT, TOO_COSTLY_TO_CHECK
from dewpoint.apps.plugin_loader import sync_installed
from dewpoint.core.claims import secret_index
from dewpoint.core.claims import service as claims
from dewpoint.core.claims.cipher import ClaimCipher
from dewpoint.core.db import tenant_scope
from dewpoint.core.workflows import service
from dewpoint.engine import ENGINE_ABI
from dewpoint.plugins.flow import PLUGIN
from dewpoint.sdk import Node, Plugin, SideEffect, StepContext, connection_field
from tests.apps.test_admission import KEYS, OPEN_GRAPH, TOKEN, TOKEN_GRAPH, current
from tests.apps.test_inputs import COSTLY, hard_to_look_through, looked_through, picky
from tests.apps.test_workflow_ops import actor, create, save, update
from tests.support.connections import add_connection
from tests.support.graphs import G, nid, ref
from tests.support.plugins.testkit import TESTKIT
from tests.support.registry import sync_test_plugins

pytestmark = pytest.mark.usefixtures("development_deployment")

STEPS = (
    G().node("a", "testkit.echo@1", {"value": 1}).node("b", "testkit.echo@1", {"value": ref("steps.a.output.value")})
)
STEPS_GRAPH = STEPS.edge("a", "b").data() | {"settings": {"input_schema": {"type": "object"}}}
SENSITIVE_READ = G().node("t", "testkit.echo@1", {"value": ref("trigger.token")}).data() | {
    "settings": {"input_schema": TOKEN_GRAPH["settings"]["input_schema"]}
}
PLAIN_READ = G().node("p", "testkit.echo@1", {"value": ref("trigger.site")}).data() | {
    "settings": {"input_schema": {"type": "object", "properties": {"site": {"type": "string"}}, "required": ["site"]}}
}
LOOP_GRAPH = (
    G().node("l", "flow.loop@1", {"items": [1, 2]}).node("x", "testkit.echo@1", {"value": ref("item")})
    .edge("l", "x", "body").data() | {"settings": {"input_schema": {"type": "object"}}}
)  # fmt: skip


async def drafted(owner: Any, api: Any, admin: Any, graph: Any = OPEN_GRAPH) -> tuple[Any, uuid.UUID]:
    """A workflow with a draft, never published."""
    await sync_test_plugins(admin)
    ctx = await actor(owner)
    return ctx, await create(api, ctx, graph)


async def simulate(api: Any, ctx: Any, wf: uuid.UUID, settings: Any, *, key: str = "s1", revision: int = 1,
                   input: dict[str, Any] | None = None, target: uuid.UUID | None = None,
                   values: dict[str, Any] | None = None, absent: tuple[str, ...] = (), live: bool = False,
                   confirm: str | None = None, may_publish: bool = True) -> admission.Admitted:  # fmt: skip
    async with api() as s, s.begin():
        return await admission.admit_draft(
            s, KEYS, ctx, workflow_id=wf, idempotency_key=key, input=input or {},
            simulation=admission.Simulation(revision, target, values or {}, absent, live, confirm), settings=settings,
            may_publish=may_publish,
        )  # fmt: skip


async def envelope(dispatch: Any, ctx: Any, request_id: uuid.UUID) -> Any:
    async with dispatch() as s, s.begin():
        await tenant_scope(s, ctx.tenant_id)
        return await claims.read_envelope(s, ClaimCipher(KEYS), ctx.tenant_id, request_id=request_id)


async def marked(dispatch: Any, ctx: Any, request_id: uuid.UUID) -> tuple[Any, tuple[str, ...]]:
    """The request's marks record and its run tree's secret index (nothing indexed: no strings)."""
    async with dispatch() as s, s.begin():
        await tenant_scope(s, ctx.tenant_id)
        marks = await claims.read_marks_record(s, ClaimCipher(KEYS), ctx.tenant_id, request_id=request_id)
        index = await secret_index.read(s, ClaimCipher(KEYS, purpose=secret_index.PURPOSE), ctx.tenant_id, request_id)
    return marks, index.strings


@pytest.fixture
async def built(dispatch_sessionmaker) -> None:
    await current(dispatch_sessionmaker)


@pytest.mark.usefixtures("built")
async def test_a_draft_is_simulated_on_a_snapshot_of_its_revision_published_or_not(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings
) -> None:
    """D-b1: a workflow never published, or disabled, is simulated: testing before the first publish is the point."""
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker)
    r = (await simulate(api_sessionmaker, ctx, wf, api_settings)).request
    assert (r.status, r.source, r.mode, r.workflow_version_id, r.draft_revision, r.target_step_id) == (
        "queued", "manual", "simulate", None, 1, None,
    )  # fmt: skip
    async with owner_sessionmaker() as s:
        found = text("select workflow_id, draft_revision, created_by, graph_hash from draft_snapshots where id = :i")
        snapshot = (await s.execute(found, {"i": r.draft_snapshot_id})).one()
        details = (await s.execute(text("select details from audit_log where action = 'run.request'"))).scalar_one()
    assert snapshot[:3] == (wf, 1, ctx.user.id)
    assert details == {"workflow_id": str(wf), "source": "manual", "mode": "simulate", "status": "queued",
                       "draft_snapshot_id": str(r.draft_snapshot_id), "draft_revision": 1,
                       "graph_hash": snapshot.graph_hash}  # fmt: skip
    await update(api_sessionmaker, ctx, wf, enabled=False)
    again = await simulate(api_sessionmaker, ctx, wf, api_settings, key="s2")
    assert again.new and again.request.draft_snapshot_id == r.draft_snapshot_id  # the same draft: its snapshot


@pytest.mark.usefixtures("built")
async def test_a_revision_the_draft_moved_past_is_refused(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings
) -> None:
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker)
    await save(api_sessionmaker, ctx, wf, OPEN_GRAPH)
    with pytest.raises(service.DraftConflictError) as refused:
        await simulate(api_sessionmaker, ctx, wf, api_settings, revision=1)
    assert refused.value.current_revision == 2


@pytest.mark.usefixtures("built")
async def test_an_exact_retry_is_the_original_request_whatever_the_draft_became(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings
) -> None:
    """Spec §6.3, step 1: the key first; a retry never rebuilds today's draft, nor meets a later refusal."""
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker)
    first = (await simulate(api_sessionmaker, ctx, wf, api_settings, input={"site": "a"})).request
    await save(api_sessionmaker, ctx, wf, G().node("z", "no.such@1").data())  # revision 2: it wouldn't validate
    retry = await simulate(api_sessionmaker, ctx, wf, api_settings, input={"site": "a"})
    assert (retry.new, retry.request.id, retry.request.draft_snapshot_id) == (False, first.id, first.draft_snapshot_id)
    for changed in ({"input": {"site": "b"}}, {"revision": 2}, {"target": nid("a")}):
        with pytest.raises(admission.IdempotencyConflictError):
            await simulate(api_sessionmaker, ctx, wf, api_settings, **{"input": {"site": "a"}, **changed})


@pytest.mark.usefixtures("built")
async def test_what_cant_run_blocks(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings) -> None:
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker,
                            G().node("z", "no.such@1").data())  # fmt: skip
    with pytest.raises(admission.DraftInvalidError) as invalid:
        await simulate(api_sessionmaker, ctx, wf, api_settings)
    assert [d.code for d in invalid.value.blocking] == ["node.unknown_type"]


@pytest.mark.usefixtures("built")
async def test_the_input_is_checked_against_the_drafts_trigger_schema_and_its_sensitive_parts_marked(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, TOKEN_GRAPH)
    for refused, key in (({"site": "a"}, "s1"), ({"token": TOKEN, "rows": []}, "s2")):
        with pytest.raises(admission.AdmissionRefusedError) as e:
            await simulate(api_sessionmaker, ctx, wf, api_settings, key=key, input=refused)
        assert e.value.reason == "input_invalid"
    assert e.value.messages == [RESERVED_INPUT]
    r = (await simulate(api_sessionmaker, ctx, wf, api_settings, key="s3", input={"token": TOKEN})).request
    assert await envelope(dispatch_sessionmaker, ctx, r.id) == {"token": TOKEN}
    assert await marked(dispatch_sessionmaker, ctx, r.id) == (["/token"], (TOKEN,))


@pytest.mark.usefixtures("built")
@pytest.mark.parametrize(
    "schema,input",
    [(picky(60), COSTLY), (hard_to_look_through(), looked_through())],
    ids=["to check", "to look through"],
)
async def test_an_input_too_costly_is_refused_and_nothing_is_written(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings, schema, input
) -> None:
    graph = G().node("a", "testkit.echo@1", {"value": 1}).data() | {"settings": {"input_schema": schema}}
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, graph)
    with pytest.raises(admission.AdmissionRefusedError) as e:
        await simulate(api_sessionmaker, ctx, wf, api_settings, input=input)
    assert (e.value.reason, e.value.messages) == ("input_invalid", [TOO_COSTLY_TO_CHECK])
    async with owner_sessionmaker() as s:
        for table in ("run_requests", "run_inputs"):
            assert (await s.execute(text(f"select count(*) from {table}"))).scalar_one() == 0  # noqa: S608


async def test_a_simulation_needs_a_current_build_of_its_abi(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker)
    await current(dispatch_sessionmaker, age=timedelta(minutes=5))
    with pytest.raises(admission.AdmissionRefusedError) as e:
        await simulate(api_sessionmaker, ctx, wf, api_settings)
    assert e.value.reason == "no_current_build"
    await current(dispatch_sessionmaker, abi=ENGINE_ABI + 1)
    with pytest.raises(admission.AdmissionRefusedError) as e:
        await simulate(api_sessionmaker, ctx, wf, api_settings)
    assert e.value.reason == "version_unusable"


@pytest.mark.usefixtures("built")
async def test_a_step_is_simulated_alone_with_its_seeds_sensitive_ones_marked(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """A seed is split as the run's input is, and stays in the envelope; one the contract marks sensitive (a
    sensitive input) is in the request's marks record and its string in the run tree's secret index, as the run's own
    input would be. A seed whose schema doesn't mark it (an echo's output, which declares nothing) is neither."""
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, PLAIN_READ)
    r = (
        await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("p"), values={"/trigger/site": "a"})
    ).request
    assert (r.target_step_id, r.mode) == (nid("p"), "simulate")
    assert await envelope(dispatch_sessionmaker, ctx, r.id) == {"values": {"/trigger/site": "a"}, "absent": []}
    assert await marked(dispatch_sessionmaker, ctx, r.id) == ([], ())
    for n, (graph, target, pointer, value, marks, secrets) in enumerate([
        (SENSITIVE_READ, nid("t"), "/trigger/token", TOKEN, ["/values/~1trigger~1token"], (TOKEN,)),
        (STEPS_GRAPH, nid("b"), "/steps/a/output/value", "plain-text", [], ()),
    ]):  # fmt: skip
        other = await create(api_sessionmaker, ctx, graph, name=f"w{n}")
        r = (await simulate(api_sessionmaker, ctx, other, api_settings, key=f"k{n}", target=target,
                            values={pointer: value})).request  # fmt: skip
        assert await envelope(dispatch_sessionmaker, ctx, r.id) == {"values": {pointer: value}, "absent": []}
        assert await marked(dispatch_sessionmaker, ctx, r.id) == (marks, secrets)


@pytest.mark.usefixtures("built")
async def test_seeds_the_contract_doesnt_take_are_refused_naming_each(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings
) -> None:
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, STEPS_GRAPH)
    cases = [  # (values, absent, the refusal's code, its pointers)
        ({}, (), "seed_missing", ["/steps/a/output/value"]),
        ({"/steps/a/output/value": 5, "/trigger/x": 1}, (), "seed_unknown", ["/trigger/x"]),
        ({"/steps/a/output/value": 5, "/run/id": "r"}, (), "seed_unknown", ["/run/id"]),
    ]
    for n, (values, absent, code, pointers) in enumerate(cases):
        with pytest.raises(admission.SeedsRefusedError) as e:
            await simulate(api_sessionmaker, ctx, wf, api_settings, key=f"k{n}", target=nid("b"), values=values,
                           absent=absent)  # fmt: skip
        assert (e.value.reason, [p.pointer for p in e.value.problems]) == (code, pointers)
    looped = await create(api_sessionmaker, ctx, LOOP_GRAPH, name="loop")
    with pytest.raises(admission.SeedsRefusedError) as e:
        await simulate(api_sessionmaker, ctx, looped, api_settings, key="alias", target=nid("x"),
                       values={"/loops/l/item": 1})  # fmt: skip
    assert e.value.reason == "seed_alias"


@pytest.mark.usefixtures("built")
async def test_a_step_that_cant_run_alone_is_refused(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings
) -> None:
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, LOOP_GRAPH)
    for n, target in enumerate((nid("l"), uuid.uuid4())):  # a loop; no step of the draft
        with pytest.raises(admission.AdmissionRefusedError) as e:
            await simulate(api_sessionmaker, ctx, wf, api_settings, key=f"t{n}", target=target)
        assert e.value.reason == "target_invalid"


def calling(ref: str, connection: uuid.UUID) -> dict[str, Any]:
    """A draft whose step `call`, of `ref`, names `connection`."""
    return G().node("call", ref, {"connection": str(connection), "path": "/"}).data()


@pytest.mark.usefixtures("built")
async def test_a_step_that_only_reads_is_admitted_live_and_its_audit_entry_says_so(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    ctx = await actor(owner_sessionmaker)
    cid = await add_connection(owner_sessionmaker, ctx.tenant_id, config={"base_url": "https://dewpoint.test"})
    wf = await create(api_sessionmaker, ctx, calling("testkit.http_read@1", cid))
    r = (await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("call"), live=True)).request
    assert (r.status, r.source, r.mode, r.workflow_version_id, r.target_step_id) == (
        "queued", "manual", "live", None, nid("call"),
    )  # fmt: skip
    async with owner_sessionmaker() as s:
        details = (await s.execute(text("select details from audit_log where action = 'run.request'"))).scalar_one()
    assert (details["mode"], details["target_step_id"], details["draft_revision"]) == ("live", str(nid("call")), 1)
    # the same key simulating is another request, never this one's exact retry
    with pytest.raises(admission.IdempotencyConflictError):
        await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("call"))


@pytest.mark.usefixtures("built")
async def test_a_whole_draft_is_never_run_live(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings
) -> None:
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, STEPS_GRAPH)
    with pytest.raises(admission.AdmissionRefusedError) as refused:
        await simulate(api_sessionmaker, ctx, wf, api_settings, live=True)
    assert refused.value.reason == "live_step_required"
    async with owner_sessionmaker() as s:
        assert (await s.execute(text("select count(*) from run_requests"))).scalar_one() == 0


@pytest.mark.usefixtures("built")
async def test_a_control_step_is_never_run_live(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings
) -> None:
    graph = G().node("t", "flow.transform@1", {"fields": {"x": 1}}).data()
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, graph)
    with pytest.raises(admission.AdmissionRefusedError) as refused:
        await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("t"), live=True, confirm="lab")
    assert refused.value.reason == "live_step_not_read_only"


@pytest.mark.usefixtures("built")
@pytest.mark.parametrize("problem", ["unknown", "wrong_type", "failing"])
async def test_a_live_step_needs_connections_that_exist_and_work_and_a_simulation_only_reports_them(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings, problem: str
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    ctx = await actor(owner_sessionmaker)
    cid = uuid.uuid4()
    if problem != "unknown":
        kind = "mist" if problem == "wrong_type" else "testkit"
        cid = await add_connection(owner_sessionmaker, ctx.tenant_id, type_key=kind, config={})
    if problem == "failing":
        async with owner_sessionmaker() as s, s.begin():
            await s.execute(text("update connections set status = 'error' where id = :i"), {"i": cid})
    wf = await create(api_sessionmaker, ctx, calling("testkit.http_read@1", cid))
    with pytest.raises(admission.AdmissionRefusedError) as refused:
        await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("call"), live=True)
    assert refused.value.reason == "connection_unusable" and len(refused.value.messages) == 1
    simulated = await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("call"))
    assert simulated.new and simulated.request.mode == "simulate"


WRITE = "testkit.http_call@1"


async def rename(owner: Any, cid: uuid.UUID, name: str) -> None:
    async with owner() as s, s.begin():
        await s.execute(text("update connections set name = :n where id = :i"), {"n": name, "i": cid})


async def connected(owner: Any, ctx: Any, name: str) -> uuid.UUID:
    cid = await add_connection(owner, ctx.tenant_id, config={"base_url": "https://dewpoint.test"})
    await rename(owner, cid, name)
    return cid


async def recorded(owner: Any) -> tuple[list[Any], list[Any]]:
    """Every request row and the details of every `run.request` audit entry."""
    async with owner() as s:
        rows = (await s.execute(text("select * from run_requests order by queued_at"))).all()
        found = text("select details from audit_log where action = 'run.request' order by seq")
        return list(rows), list((await s.execute(found)).scalars())


@pytest.fixture
async def writing(built, owner_sessionmaker, api_sessionmaker, admin_sessionmaker) -> Any:
    """A draft whose step `call` writes through the connection `Lab org`; and the connection."""
    await sync_test_plugins(admin_sessionmaker)
    ctx = await actor(owner_sessionmaker)
    cid = await connected(owner_sessionmaker, ctx, "Lab org")
    return ctx, await create(api_sessionmaker, ctx, calling(WRITE, cid)), cid


@pytest.mark.parametrize("confirm", ["Lab org", "  Lab org\n"])
async def test_a_writing_step_is_admitted_live_once_its_connections_name_is_typed(
    writing, owner_sessionmaker, api_sessionmaker, api_settings, confirm: str
) -> None:
    ctx, wf, cid = writing
    admitted = await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("call"), live=True, confirm=confirm)
    r = admitted.request
    assert (admitted.new, admitted.messages) == (True, ())
    assert (r.status, r.mode, r.target_step_id, r.write_confirmed) == ("queued", "live", nid("call"), True)
    _, [details] = await recorded(owner_sessionmaker)
    assert (details["writes"], details["connection_id"], details["mode"], details["status"]) == (
        True, str(cid), "live", "queued",
    )  # fmt: skip


@pytest.mark.parametrize("ref", [WRITE, "testkit.ambiguous_call@1"])
@pytest.mark.parametrize("confirm", [None, "", "  ", "Other org", "lab org", "Lab  org"])
async def test_an_unconfirmed_write_is_refused_and_the_attempt_recorded(
    writing, owner_sessionmaker, api_sessionmaker, api_settings, ref: str, confirm: str | None
) -> None:
    ctx, _, cid = writing
    wf = await create(api_sessionmaker, ctx, calling(ref, cid), name="writes")
    given = {"target": nid("call"), "live": True, "confirm": confirm}
    refused = await simulate(api_sessionmaker, ctx, wf, api_settings, **given)
    r = refused.request
    assert (refused.new, r.status, r.reason, r.write_confirmed, r.envelope_id) == (
        True, "refused", "live_write_unconfirmed", False, None,
    )  # fmt: skip
    assert len(refused.messages) == 1
    [row], [details] = await recorded(owner_sessionmaker)
    assert (row.status, row.reason, row.mode, row.target_step_id, row.draft_revision) == (
        "refused", "live_write_unconfirmed", "live", nid("call"), 1,
    )  # fmt: skip
    assert (details["writes"], details["connection_id"], details["status"], details["reason"]) == (
        True, str(cid), "refused", "live_write_unconfirmed",
    )  # fmt: skip
    if confirm == "Other org":  # what was typed is kept nowhere
        assert confirm not in str(row) + str(details)
    retried = await simulate(api_sessionmaker, ctx, wf, api_settings, **given)
    assert (retried.new, retried.request.id, retried.messages) == (False, r.id, refused.messages)
    assert (await simulate(api_sessionmaker, ctx, wf, api_settings, key="s2", target=nid("call"))).new  # simulated


async def test_the_connections_name_is_the_stored_one_not_the_one_the_client_read(
    writing, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, wf, cid = writing
    await rename(owner_sessionmaker, cid, "Production org")
    given = {"target": nid("call"), "live": True}
    old = await simulate(api_sessionmaker, ctx, wf, api_settings, key="old", confirm="Lab org", **given)
    assert (old.request.status, old.request.reason) == ("refused", "live_write_unconfirmed")
    now = await simulate(api_sessionmaker, ctx, wf, api_settings, key="now", confirm="Production org", **given)
    assert (now.request.status, now.request.write_confirmed) == ("queued", True)


@pytest.mark.parametrize("confirm", ["Lab org", "wrong"])
async def test_a_write_through_a_connection_that_fails_is_refused_before_its_confirmation_is_compared(
    writing, owner_sessionmaker, api_sessionmaker, api_settings, confirm: str
) -> None:
    ctx, wf, cid = writing
    async with owner_sessionmaker() as s, s.begin():
        await s.execute(text("update connections set status = 'error' where id = :i"), {"i": cid})
    given = {"target": nid("call"), "live": True, "confirm": confirm}
    refused = await simulate(api_sessionmaker, ctx, wf, api_settings, **given)
    assert (refused.request.status, refused.request.reason) == ("refused", "connection_unusable")
    assert refused.messages == (
        "The connection `Lab org` failed its last check: verify it on the Connections page first.",
    )
    _, [details] = await recorded(owner_sessionmaker)
    assert (details["writes"], details["connection_id"]) == (True, str(cid))
    retried = await simulate(api_sessionmaker, ctx, wf, api_settings, **given)
    assert not retried.new  # the request keeps its reason, not its messages: a sentence that names no connection
    assert retried.messages == ("This step's connection couldn't be used: check it on the Connections page first.",)


async def test_a_name_stored_with_spaces_around_it_is_confirmed_without_them_and_a_blank_one_never(
    writing, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, wf, cid = writing
    given = {"target": nid("call"), "live": True}
    await rename(owner_sessionmaker, cid, "  Lab org ")
    for n, confirm in enumerate(("Lab org", "  Lab org ")):
        r = (await simulate(api_sessionmaker, ctx, wf, api_settings, key=f"k{n}", confirm=confirm, **given)).request
        assert (r.status, r.write_confirmed) == ("queued", True)
    await rename(owner_sessionmaker, cid, "  ")
    for n, confirm in enumerate(("  ", "", None)):
        r = (await simulate(api_sessionmaker, ctx, wf, api_settings, key=f"b{n}", confirm=confirm, **given)).request
        assert (r.status, r.reason) == ("refused", "live_write_unconfirmed")


async def test_a_connection_the_tenant_doesnt_have_confirms_nothing(
    writing, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, _, _ = writing
    other = await actor(owner_sessionmaker)
    theirs = await connected(owner_sessionmaker, other, "Their org")
    wf = await create(api_sessionmaker, ctx, calling(WRITE, theirs), name="theirs")
    for n, confirm in enumerate(("Their org", "", None)):
        refused = await simulate(api_sessionmaker, ctx, wf, api_settings, key=f"k{n}", target=nid("call"), live=True,
                                 confirm=confirm)  # fmt: skip
        assert (refused.request.status, refused.request.reason) == ("refused", "connection_unusable")


class CopyConfig(BaseModel):
    """By name `alphabet` comes first; as declared, and as the stored schema lists them (shorter keys first), `zeta`."""

    zeta: uuid.UUID | None = connection_field("testkit", default=None)
    alphabet: uuid.UUID | None = connection_field("testkit", default=None)


class CopyOutput(BaseModel):
    pass


class Copy(Node):
    type = "pairkit.copy"
    version = 1
    title = "Copy"
    Config = CopyConfig
    Output = CopyOutput
    credentials = ("testkit",)
    side_effect = SideEffect.IDEMPOTENT

    async def run(self, ctx: StepContext, config: CopyConfig) -> CopyOutput:
        return CopyOutput()


PAIRKIT = Plugin(name="pairkit", version="0.0.0", nodes=(Copy,))


@pytest.fixture
async def copying(writing, admin_sessionmaker, owner_sessionmaker) -> Any:
    """A tenant with two connections, `Lab org` and `Backup org`, and a node type that writes through two."""
    ctx, _, main = writing
    async with admin_sessionmaker() as s, s.begin():
        await sync_installed(s, [PLUGIN, TESTKIT, PAIRKIT])
    return ctx, main, await connected(owner_sessionmaker, ctx, "Backup org")


async def test_a_step_with_two_connections_is_confirmed_by_the_first_fields_in_name_order(
    copying, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    """The first field by name that has a value, whatever order the fields are declared, stored or written in."""
    ctx, lab, backup = copying
    both = G().node("copy", "pairkit.copy@1", {"zeta": str(backup), "alphabet": str(lab)}).data()
    wf = await create(api_sessionmaker, ctx, both, name="both")
    given = {"target": nid("copy"), "live": True}
    second = await simulate(api_sessionmaker, ctx, wf, api_settings, key="k1", confirm="Backup org", **given)
    assert (second.request.status, second.request.reason) == ("refused", "live_write_unconfirmed")
    first = await simulate(api_sessionmaker, ctx, wf, api_settings, key="k2", confirm="Lab org", **given)
    assert (first.request.status, first.request.write_confirmed) == ("queued", True)
    only = G().node("copy", "pairkit.copy@1", {"zeta": str(backup)}).data()  # `alphabet` has no value: passed over
    wf = await create(api_sessionmaker, ctx, only, name="only")
    alone = await simulate(api_sessionmaker, ctx, wf, api_settings, key="k3", confirm="Backup org", **given)
    assert (alone.request.status, alone.request.write_confirmed) == ("queued", True)
    _, entries = await recorded(owner_sessionmaker)
    assert [e["connection_id"] for e in entries] == [str(lab), str(lab), str(backup)]


@pytest.mark.parametrize("confirm", [None, "", "Lab org"])
async def test_a_writing_step_that_names_no_connection_is_refused(
    copying, owner_sessionmaker, api_sessionmaker, api_settings, confirm: str | None
) -> None:
    ctx, _, _ = copying
    wf = await create(api_sessionmaker, ctx, G().node("copy", "pairkit.copy@1", {}).data(), name="none")
    refused = await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("copy"), live=True, confirm=confirm)
    assert (refused.request.status, refused.request.reason) == ("refused", "live_step_no_connection")
    _, [details] = await recorded(owner_sessionmaker)
    assert details["writes"] is True and "connection_id" not in details


async def test_a_live_write_needs_the_right_to_publish_and_leaves_nothing_without_it(
    writing, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, wf, cid = writing
    given = {"target": nid("call"), "live": True, "may_publish": False}
    for confirm in ("Lab org", "wrong"):
        with pytest.raises(admission.PublishRequiredError):
            await simulate(api_sessionmaker, ctx, wf, api_settings, confirm=confirm, **given)
    assert await recorded(owner_sessionmaker) == ([], [])
    with pytest.raises(service.DraftConflictError):  # the draft's own checks come first
        await simulate(api_sessionmaker, ctx, wf, api_settings, revision=2, **given)
    reading = await create(api_sessionmaker, ctx, calling("testkit.http_read@1", cid), name="reads")
    assert (await simulate(api_sessionmaker, ctx, reading, api_settings, **given)).request.status == "queued"


@pytest.mark.parametrize("confirm", [None, "", "wrong", "Lab org"])
async def test_a_reading_step_needs_no_confirmation_and_never_says_it_was_confirmed(
    writing, owner_sessionmaker, api_sessionmaker, api_settings, confirm: str | None
) -> None:
    ctx, _, cid = writing
    wf = await create(api_sessionmaker, ctx, calling("testkit.http_read@1", cid), name="reads")
    r = (
        await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("call"), live=True, confirm=confirm)
    ).request
    assert (r.status, r.mode, r.write_confirmed) == ("queued", "live", False)
    _, [details] = await recorded(owner_sessionmaker)
    assert "writes" not in details and "connection_id" not in details


async def test_a_confirmed_write_is_never_replayed_for_anything_else(
    writing, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, _, cid = writing
    config = {"connection": str(cid), "path": ref("steps.a.output.value")}
    graph = G().node("a", "testkit.echo@1", {"value": "/x"}).node("call", WRITE, config).node("other", WRITE, config)
    wf = await create(api_sessionmaker, ctx, graph.edge("a", "call").edge("a", "other").data(), name="two")
    given: dict[str, Any] = {"target": nid("call"), "live": True, "confirm": "Lab org",
                             "values": {"/steps/a/output/value": "/x"}}  # fmt: skip
    first = await simulate(api_sessionmaker, ctx, wf, api_settings, **given)
    retry = await simulate(api_sessionmaker, ctx, wf, api_settings, **given)
    assert (first.request.status, retry.new, retry.request.id) == ("queued", False, first.request.id)
    for changed in ({"confirm": "lab org"}, {"confirm": None}, {"values": {"/steps/a/output/value": "/y"}},
                    {"target": nid("other")}, {"live": False}, {"revision": 2}):  # fmt: skip
        with pytest.raises(admission.IdempotencyConflictError):
            await simulate(api_sessionmaker, ctx, wf, api_settings, **{**given, **changed})
    unconfirmed = await simulate(api_sessionmaker, ctx, wf, api_settings, key="s2", **{**given, "confirm": None})
    assert unconfirmed.request.reason == "live_write_unconfirmed"  # a new key needs its own confirmation
