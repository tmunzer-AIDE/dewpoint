# SPDX-License-Identifier: Apache-2.0
"""Where a draft, or a published version, holds a value typed into a field marked sensitive: each place by its step and
field, never the value, and never "nowhere" for a graph that wasn't checked."""

import json
import secrets
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from dewpoint.apps import workflow_ops
from dewpoint.engine.graph.diagnostics import Diagnostic
from tests.apps.api.helpers import as_agent, member_client, session_client
from tests.apps.api.test_agent_principal import bare, person, scope_refusal
from tests.engine.graph.test_scan_budget import assigning, filled
from tests.support.graphs import G, nid, ref
from tests.support.registry import sync_test_plugins
from tests.support.workflows import seed_workflow

SENDER = str(nid("send"))


@pytest.fixture(autouse=True)
async def synced(admin_sessionmaker) -> None:
    await sync_test_plugins(admin_sessionmaker)


def sending(token: object) -> dict[str, Any]:
    return G().node("send", "testkit.ambiguous_send@1", {"token": token}).data()


def url(tenant_id: uuid.UUID, workflow_id: object) -> str:
    return f"/api/v1/t/{tenant_id}/workflows/{workflow_id}/sensitive-values"


async def drafted(c: Any, tenant_id: uuid.UUID, draft: dict[str, Any], name: str = "W") -> str:
    made = await c.post(f"/api/v1/t/{tenant_id}/workflows", json={"name": name, "draft": draft})
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def test_a_draft_without_one_has_no_field_at_its_revision(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    async with c:
        workflow = await drafted(c, tid, sending(ref("trigger.token")))
        first = await c.get(url(tid, workflow))
        path = f"/api/v1/t/{tid}/workflows/{workflow}/draft"
        saved = await c.put(path, json=G().data(), headers={"If-Match": "1"})
        assert saved.status_code == 200, saved.text
        second = await c.get(url(tid, workflow))
    assert (first.status_code, first.json()) == (200, {"draft_revision": 1, "fields": []})
    assert (second.status_code, second.json()) == (200, {"draft_revision": 2, "fields": []})


async def test_a_typed_value_is_named_by_its_step_and_field_only(app, owner_sessionmaker, api_settings) -> None:
    typed = secrets.token_hex(12)
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    async with c:
        r = await c.get(url(tid, await drafted(c, tid, sending(typed))))
    assert (r.status_code, r.json()) == (
        200,
        {"draft_revision": 1, "fields": [{"node": SENDER, "field": "/token"}]},
    )
    assert typed not in r.text


async def test_a_default_in_the_settings_has_no_step(app, owner_sessionmaker, api_settings) -> None:
    typed = secrets.token_hex(12)
    token = {"type": "string", "x-sensitive": True, "default": typed}
    draft = {**G().data(), "settings": {"input_schema": {"type": "object", "properties": {"token": token}}}}
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    async with c:
        r = await c.get(url(tid, await drafted(c, tid, draft)))
    field = {"node": None, "field": "/settings/input_schema/properties/token"}
    assert (r.status_code, r.json()) == (200, {"draft_revision": 1, "fields": [field]})
    assert typed not in r.text


async def test_a_place_reported_twice_is_listed_once(app, owner_sessionmaker, api_settings, monkeypatch) -> None:
    check = workflow_ops.check_draft

    async def twice(*args: Any) -> workflow_ops.Checked:
        checked = await check(*args)
        codes = ("sensitive.literal", "sensitive.default", "config.invalid")
        checked.diagnostics[:] = [Diagnostic(code=code, message="m", field="/settings/x") for code in codes]
        return checked

    monkeypatch.setattr(workflow_ops, "check_draft", twice)
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    async with c:
        r = await c.get(url(tid, await drafted(c, tid, G().data())))
    assert r.json()["fields"] == [{"node": None, "field": "/settings/x"}]


async def test_a_published_version_is_checked_by_its_id(app, owner_sessionmaker, api_settings) -> None:
    typed = secrets.token_hex(12)
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    _, leaky, held = await seed_workflow(owner_sessionmaker, tenant_id=tid, name="Leaky", graph=sending(typed))
    _, sound, clean = await seed_workflow(owner_sessionmaker, tenant_id=tid, name="Sound", graph=G().data())
    async with c:
        found = await c.get(url(tid, leaky), params={"version_id": str(held)})
        none = await c.get(url(tid, sound), params={"version_id": str(clean)})
    fields = [{"node": SENDER, "field": "/token"}]
    assert (found.status_code, found.json()) == (200, {"draft_revision": None, "fields": fields})
    assert typed not in found.text
    assert (none.status_code, none.json()) == (200, {"draft_revision": None, "fields": []})


async def test_only_this_workflows_versions_are_checked(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    _, _, version = await seed_workflow(owner_sessionmaker, tenant_id=tid, name="Other", graph=G().data())
    async with c:
        workflow = await drafted(c, tid, G().data())
        for asked in (version, uuid.uuid4()):
            r = await c.get(url(tid, workflow), params={"version_id": str(asked)})
            assert (r.status_code, r.json()) == (404, {"error": "not_found"})
        unknown = await c.get(url(tid, uuid.uuid4()))
    assert (unknown.status_code, unknown.json()) == (404, {"error": "not_found"})


async def test_another_tenants_workflow_is_not_found(app, owner_sessionmaker, api_settings) -> None:
    _, theirs = await session_client(app, owner_sessionmaker, api_settings, "owner")
    _, workflow, version = await seed_workflow(owner_sessionmaker, tenant_id=theirs, graph=G().data())
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    async with c:
        for tenant_id in (tid, theirs):
            for params in ({}, {"version_id": str(version)}):
                r = await c.get(url(tenant_id, workflow), params=params)
                assert (r.status_code, r.json()) == (404, {"error": "not_found"}), (tenant_id, params)


async def test_a_graph_that_cant_be_read_is_never_said_to_hold_none(app, owner_sessionmaker, api_settings) -> None:
    typed = secrets.token_hex(12)
    unreadable = {"graph_format": 1, "nodes": typed, "edges": []}
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    _, versioned, version = await seed_workflow(owner_sessionmaker, tenant_id=tid, name="Old", graph=unreadable)
    async with owner_sessionmaker() as s, s.begin():  # no route saves such a draft
        await s.execute(
            text("update workflows set draft = cast(:d as jsonb) where id = :w"),
            {"d": json.dumps(unreadable), "w": versioned},
        )
    async with c:
        for params in ({}, {"version_id": str(version)}):
            r = await c.get(url(tid, versioned), params=params)
            assert (r.status_code, r.json()) == (422, {"error": "invalid"}), params


async def test_whoever_may_see_the_workflow_may_ask(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    async with c:
        workflow = await drafted(c, tid, G().data())
    viewer, _ = await member_client(app, owner_sessionmaker, api_settings, tid, "viewer")
    async with viewer:
        assert (await viewer.get(url(tid, workflow))).status_code == 200
    # every role has `workflow.view`: only an agent's grant can lack it
    user = await person(owner_sessionmaker, tid, "owner")
    async with bare(app) as agent:
        with as_agent(user, tid, ["draft", "run"]):
            refused = await agent.get(url(tid, workflow))
    assert (refused.status_code, refused.json()) == (403, scope_refusal("read"))


async def test_a_step_type_no_longer_installed_doesnt_stop_the_check(app, owner_sessionmaker, api_settings) -> None:
    typed = secrets.token_hex(12)
    graph = sending(typed)
    graph["nodes"].append({"id": str(uuid.uuid4()), "key": "gone", "type": "gone.thing@1", "config": {}})
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    _, workflow, version = await seed_workflow(owner_sessionmaker, tenant_id=tid, graph=graph)
    async with c:
        r = await c.get(url(tid, workflow), params={"version_id": str(version)})
    assert (r.status_code, r.json()["fields"]) == (200, [{"node": SENDER, "field": "/token"}])


async def test_a_draft_that_cant_be_looked_through_is_refused_never_a_part_of_its_list(
    app, owner_sessionmaker, api_settings
) -> None:
    """It holds a typed value that was found, and more that wasn't looked at."""
    g = assigning(filled(200)).node("send", "testkit.ambiguous_send@1", {"token": secrets.token_hex(12)})
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "editor")
    async with c:
        r = await c.get(url(tid, await drafted(c, tid, json.loads(json.dumps(g.data())))))
    assert (r.status_code, r.json()) == (422, {"error": "too_costly"})
