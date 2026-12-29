# SPDX-License-Identifier: Apache-2.0
"""The workflow tools: an agent creates a workflow, saves its draft over the revision it read, validates it and reads
a published version, each as the route answers, with the change audited as the agent's."""

import asyncio
import contextvars
import json
import secrets
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from dewpoint.apps.api.mcp import workflows
from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.plugin_loader import sync_installed
from dewpoint.core.workflows import service
from dewpoint.plugins.flow import PLUGIN as FLOW
from tests.apps.api.helpers import member_client, session_client
from tests.apps.api.mcp.helpers import call, modern, post, told
from tests.core.auth.test_oauth import only_grant
from tests.engine.graph.test_scan_budget import assigning, filled
from tests.support.graphs import cel, ref
from tests.support.registry import sync_test_plugins
from tests.support.workflows import seed_workflow

FIXTURE = Path(__file__).parents[5] / "frontend" / "e2e" / "fixtures" / "simulate.dewpoint.json"
GRAPH = json.loads(FIXTURE.read_text())["graph"]
EMPTY = {"graph_format": 1, "nodes": [], "edges": []}


@pytest.fixture(autouse=True)
async def synced(admin_sessionmaker) -> None:
    async with admin_sessionmaker() as s, s.begin():
        await sync_installed(s, [FLOW])


async def created(app: Any, token: str, name: str = "Greeter") -> dict[str, Any]:
    failed, body = await call(app, token, "create_workflow", name=name)
    assert not failed, body
    return body


async def saved(app: Any, token: str, workflow_id: str, revision: int, draft: Any) -> dict[str, Any]:
    failed, body = await call(app, token, "save_draft", workflow_id=workflow_id, revision=revision, draft=draft)
    assert not failed, body
    return body


async def read(app: Any, token: str, workflow_id: str, **version: str) -> dict[str, Any]:
    failed, body = await call(app, token, "get_workflow", workflow_id=workflow_id, **version)
    assert not failed, body
    return body


async def test_a_workflow_is_created_empty_then_read_with_its_revision(served, signed_in) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    assert (workflow["name"], workflow["draft"], workflow["draft_revision"]) == ("Greeter", EMPTY, 1)
    assert workflow["active_version_id"] is None
    found = await read(served, token, workflow["id"])
    assert (found["draft"], found["draft_revision"], found["active_version_id"]) == (EMPTY, 1, None)
    failed, listed = await call(served, token, "list_workflows")
    assert not failed
    assert [entry["name"] for entry in listed] == ["Greeter"]


async def test_archived_workflows_are_listed_only_when_asked_for(
    served, signed_in, person, owner_sessionmaker, api_settings
) -> None:
    token = await signed_in()
    old = await created(served, token, "Old")
    await created(served, token, "New")
    admin, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "admin")
    async with admin:
        archived = await admin.post(f"/api/v1/t/{person.tenant}/workflows/{old['id']}/archive")
    assert archived.status_code == 200, archived.text
    for arguments, names in (({}, ["New"]), ({"archived": False}, ["New"]), ({"archived": True}, ["Old"])):
        _, listed = await call(served, token, "list_workflows", **arguments)
        assert [entry["name"] for entry in listed] == names, arguments


async def test_a_long_list_of_workflows_is_cut(served, signed_in, monkeypatch) -> None:
    token = await signed_in()
    for name in ("A", "B", "C"):
        await created(served, token, name)
    monkeypatch.setattr(workflows, "MAX_WORKFLOWS", 2)
    failed, body = await call(served, token, "list_workflows")
    assert not failed
    assert set(body) == {"items", "more"}
    assert len(body["items"]) == 2
    assert body["more"] == "Narrow it with `query`."


async def test_workflows_are_found_by_a_part_of_their_name(served, signed_in, monkeypatch) -> None:
    token = await signed_in()
    for name in ("Alpha one", "Beta", "ALPHA two"):
        await created(served, token, name)
    monkeypatch.setattr(workflows, "MAX_WORKFLOWS", 2)
    for query, names in (("alpha", {"Alpha one", "ALPHA two"}), ("BET", {"Beta"}), ("gamma", set())):
        failed, listed = await call(served, token, "list_workflows", query=query)  # filtered first: nothing is cut
        assert not failed, listed
        assert {entry["name"] for entry in listed} == names, query
    failed, body = await call(served, token, "list_workflows", query="x" * 101)
    assert (failed, body["error"]) == (True, "invalid_arguments")


async def test_a_name_already_taken_is_told(served, signed_in) -> None:
    token = await signed_in()
    await created(served, token)
    failed, body = await call(served, token, "create_workflow", name="Greeter")
    assert (failed, body["error"]) == (True, "name_taken")


async def test_a_draft_is_saved_over_the_revision_it_was_read_at(served, signed_in) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    assert (await saved(served, token, workflow["id"], 1, GRAPH))["draft_revision"] == 2
    found = await read(served, token, workflow["id"])
    assert (found["draft"], found["draft_revision"]) == (GRAPH, 2)


async def test_a_stale_revision_is_refused_with_the_current_one(served, signed_in) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, GRAPH)
    failed, body = await call(served, token, "save_draft", workflow_id=workflow["id"], revision=1, draft=EMPTY)
    assert failed
    assert (body["error"], body["draft_revision"]) == ("draft_conflict", 2)
    assert set(body) == {"error", "draft_revision", "message"}
    assert body["message"].endswith("revision 2")
    found = await read(served, token, workflow["id"])
    assert (found["draft"], found["draft_revision"]) == (GRAPH, 2)


async def test_a_draft_that_isnt_a_graph_is_refused_with_diagnostics(served, signed_in) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    failed, body = await call(served, token, "save_draft", workflow_id=workflow["id"], revision=1, draft={"nodes": "x"})
    assert (failed, body["error"]) == (True, "invalid")
    assert body["diagnostics"]


async def test_validation_names_each_problems_step_and_field(served, signed_in) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    step = str(uuid.uuid4())
    node = {"id": step, "key": "check", "type": "flow.if@1", "config": {"condition": ""}, "position": {"x": 0, "y": 0}}
    await saved(served, token, workflow["id"], 1, {**EMPTY, "nodes": [node]})
    failed, body = await call(served, token, "validate_draft", workflow_id=workflow["id"])
    assert not failed, body
    assert (body["valid"], body["draft_revision"]) == (False, 2)
    assert [d["field"] for d in body["diagnostics"] if d["node"] == step] == ["/condition"]


async def test_a_published_version_is_read_by_its_id(
    served, signed_in, person, owner_sessionmaker, api_settings
) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, GRAPH)
    admin, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "admin")
    async with admin:
        base = f"/api/v1/t/{person.tenant}/workflows/{workflow['id']}"
        published = await admin.post(f"{base}/publish", headers={"If-Match": '"2"'})
        assert published.status_code == 201, published.text
        stored = (await admin.get(f"{base}/versions/{published.json()['version_id']}")).json()
    await saved(served, token, workflow["id"], 2, EMPTY)
    active = (await read(served, token, workflow["id"]))["active_version_id"]
    assert active == published.json()["version_id"]
    version = await read(served, token, workflow["id"], version_id=active)
    assert (version["id"], version["number"], version["graph"]) == (active, 1, stored["graph"])
    assert [n["key"] for n in version["graph"]["nodes"]] == [n["key"] for n in GRAPH["nodes"]]
    failed, body = await call(served, token, "get_workflow", workflow_id=workflow["id"], version_id=str(uuid.uuid4()))
    assert (failed, body["error"]) == (True, "not_found")


async def test_another_tenants_workflow_is_not_found(served, signed_in, owner_sessionmaker, api_settings) -> None:
    stranger, other = await session_client(served, owner_sessionmaker, api_settings, "owner")
    async with stranger:
        theirs = await stranger.post(f"/api/v1/t/{other}/workflows", json={"name": "Theirs", "draft": GRAPH})
    assert theirs.status_code == 201, theirs.text
    token = await signed_in()
    workflow_id = theirs.json()["id"]
    for name, arguments in (
        ("get_workflow", {}),
        ("save_draft", {"revision": 1, "draft": EMPTY}),
        ("validate_draft", {}),
    ):
        failed, body = await call(served, token, name, workflow_id=workflow_id, **arguments)
        assert (failed, body["error"]) == (True, "not_found"), name


async def test_an_agents_change_is_audited_with_via(
    served, signed_in, person, owner_sessionmaker, api_settings
) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, GRAPH)
    admin, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "admin")
    async with admin:
        entries = (await admin.get(f"/api/v1/t/{person.tenant}/audit")).json()
    *_, entry = [entry for entry in entries if entry["target_id"] == workflow["id"]]  # newest first: the oldest
    via = entry["details"]["via"]
    assert entry["action"] == "workflow.create"
    assert (set(via), via["kind"], via["client"]) == ({"kind", "grant_id", "client"}, "oauth", "Test agent")
    assert via["grant_id"] == str((await only_grant(owner_sessionmaker)).id)


async def _entries(app: Any, owner: Any, settings: Any, tenant: uuid.UUID, workflow_id: str) -> list[dict[str, Any]]:
    """The audit entries about the workflow, oldest first, as an admin of the tenant reads them."""
    admin, _ = await member_client(app, owner, settings, tenant, "admin")
    async with admin:
        entries = (await admin.get(f"/api/v1/t/{tenant}/audit")).json()
    return [entry for entry in reversed(entries) if entry["target_id"] == workflow_id]


async def test_an_agents_draft_save_is_audited_with_its_revision_and_hash(
    served, signed_in, person, owner_sessionmaker, api_settings
) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    answer = await saved(served, token, workflow["id"], 1, GRAPH)
    create, save = await _entries(served, owner_sessionmaker, api_settings, person.tenant, workflow["id"])
    assert (create["action"], save["action"]) == ("workflow.create", "workflow.draft.save")
    assert (save["actor_id"], save["target_type"]) == (str(person.user.id), "workflow")
    assert answer["graph_hash"]
    assert {key: value for key, value in save["details"].items() if key != "via"} == {
        "draft_revision": 2,
        "graph_hash": answer["graph_hash"],
    }
    via = save["details"]["via"]
    assert (via["kind"], via["grant_id"]) == ("oauth", str((await only_grant(owner_sessionmaker)).id))


async def test_a_refused_draft_save_is_not_audited(served, signed_in, person, owner_sessionmaker, api_settings) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    for revision, draft in ((7, EMPTY), (1, {"nodes": "x"})):  # a stale revision, then a draft that isn't a graph
        failed, _ = await call(served, token, "save_draft", workflow_id=workflow["id"], revision=revision, draft=draft)
        assert failed
    about = (served, owner_sessionmaker, api_settings, person.tenant, workflow["id"])
    assert [entry["action"] for entry in await _entries(*about)] == ["workflow.create"]
    await saved(served, token, workflow["id"], 1, GRAPH)  # the retry that succeeds: one entry, not three
    assert [entry["action"] for entry in await _entries(*about)] == ["workflow.create", "workflow.draft.save"]


async def test_a_persons_draft_save_is_not_audited(served, signed_in, person, owner_sessionmaker, api_settings) -> None:
    await signed_in()  # an agent is connected in the tenant: it changes nothing for another member's save
    editor, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "editor")
    base = f"/api/v1/t/{person.tenant}/workflows"
    async with editor:
        workflow = (await editor.post(base, json={"name": "By hand"})).json()
        put = await editor.put(f"{base}/{workflow['id']}/draft", json=GRAPH, headers={"If-Match": '"1"'})
    assert (put.status_code, put.json()["draft_revision"]) == (200, 2)
    about = (served, owner_sessionmaker, api_settings, person.tenant, workflow["id"])
    assert [entry["action"] for entry in await _entries(*about)] == ["workflow.create"]


async def test_the_entry_of_a_draft_with_a_sensitive_value_holds_no_part_of_it(
    served, signed_in, person, owner_sessionmaker, api_settings, admin_sessionmaker
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    token = await signed_in()
    workflow = await created(served, token)
    typed = secrets.token_hex(12)
    await saved(served, token, workflow["id"], 1, leaking(typed))
    *_, save = await _entries(served, owner_sessionmaker, api_settings, person.tenant, workflow["id"])
    assert save["action"] == "workflow.draft.save"
    assert typed not in json.dumps(save)
    assert set(save["details"]) == {"draft_revision", "graph_hash", "via"}


async def test_a_save_whose_entry_cannot_be_written_changes_nothing(served, signed_in, monkeypatch) -> None:
    token = await signed_in()
    workflow = await created(served, token)

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("no entry")

    monkeypatch.setattr(service, "record_draft_save", broken)
    try:
        failed, _ = await call(served, token, "save_draft", workflow_id=workflow["id"], revision=1, draft=GRAPH)
    except RuntimeError:
        failed = True
    assert failed
    found = await read(served, token, workflow["id"])
    assert (found["draft"], found["draft_revision"]) == (EMPTY, 1)


@pytest.mark.parametrize("revision", [1e300, 2147483648])
async def test_a_revision_no_draft_can_have_is_refused_before_any_call(served, signed_in, revision) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    failed, body = await call(served, token, "save_draft", workflow_id=workflow["id"], revision=revision, draft=EMPTY)
    assert (failed, body["error"]) == (True, "invalid_arguments")
    assert [problem["path"] for problem in body["problems"]] == ["/revision"]


def leaking(value: object) -> dict[str, Any]:
    """A draft whose step `send` has `value` in its field `token`, which its type marks sensitive."""
    node = {"id": str(uuid.uuid4()), "key": "send", "type": "testkit.ambiguous_send@1", "config": {"token": value},
            "position": {"x": 0, "y": 0}}  # fmt: skip
    return {**EMPTY, "nodes": [node]}


async def test_a_draft_holding_a_sensitive_value_is_never_handed_to_an_agent(
    served, signed_in, admin_sessionmaker
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    token = await signed_in()
    workflow = await created(served, token)
    typed = secrets.token_hex(12)
    draft = leaking(typed)
    await saved(served, token, workflow["id"], 1, draft)
    arguments = {"workflow_id": workflow["id"]}
    answered = await post(served, token, modern("tools/call", name="get_workflow", arguments=arguments))
    assert told(answered) == (True, {
        "error": "sensitive_value",
        "message": "This draft holds a value typed into a field marked sensitive. A person must remove it, or "
        "replace it with a reference, in Dewpoint before an agent can read the draft.",
        "draft_revision": 2,
        "fields": [{"step": draft["nodes"][0]["id"], "field": "/token"}],
    })  # fmt: skip
    assert typed not in answered.text


def with_settings(**settings: Any) -> dict[str, Any]:
    return {**EMPTY, "settings": settings}


def secret_field(**keywords: Any) -> dict[str, Any]:
    """An input schema whose field `token` is marked sensitive."""
    return {"type": "object", "properties": {"token": {"type": "string", "x-sensitive": True, **keywords}}}


SECRET_COLUMN = {"header": "Key", "name": "key", "type": "string", "sensitive": True}


@pytest.mark.parametrize(
    "holding,field",
    [
        (lambda typed: with_settings(input_schema=secret_field(default=typed)),
         "/settings/input_schema/properties/token"),
        (lambda typed: with_settings(input_schema=secret_field(enum=[typed])),
         "/settings/input_schema/properties/token/enum"),
        (lambda typed: with_settings(csv={"columns": [{**SECRET_COLUMN, "default": typed}]}),
         "/settings/csv/columns/0/default"),
    ],
    ids=["an input field's default", "an input field's enum", "a CSV column's default"],
)  # fmt: skip
async def test_a_draft_whose_settings_hold_a_sensitive_value_is_never_handed_to_an_agent(
    served, signed_in, holding, field
) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    typed = secrets.token_hex(12)
    await saved(served, token, workflow["id"], 1, holding(typed))
    arguments = {"workflow_id": workflow["id"]}
    answered = await post(served, token, modern("tools/call", name="get_workflow", arguments=arguments))
    failed, body = told(answered)
    assert (failed, body.get("error")) == (True, "sensitive_value")
    assert body["fields"] == [{"step": None, "field": field}]
    assert typed not in answered.text


@pytest.mark.parametrize("held", ["draft", "version"])
@pytest.mark.parametrize("count,more", [(50, {}), (51, {"more": 1}), (200, {"more": 150})])
async def test_only_the_first_places_of_a_sensitive_value_are_listed(
    served, signed_in, person, owner_sessionmaker, held, count, more
) -> None:
    typed = secrets.token_hex(12)
    names = [f"p{i:03}" for i in range(count)]
    secret = secret_field(default=typed)["properties"]["token"]
    draft = with_settings(input_schema={"type": "object", "properties": dict.fromkeys(names, secret)})
    _, workflow, version = await seed_workflow(owner_sessionmaker, tenant_id=person.tenant, graph=draft)
    arguments = {"workflow_id": str(workflow)}
    token = await signed_in()
    if held == "draft":
        await saved(served, token, str(workflow), 1, draft)
    else:
        arguments["version_id"] = str(version)
    answered = await post(served, token, modern("tools/call", name="get_workflow", arguments=arguments))
    failed, body = told(answered)
    assert (failed, body["error"]) == (True, "sensitive_value")
    listed = [{"step": None, "field": f"/settings/input_schema/properties/{name}"} for name in names[:50]]
    assert body["fields"] == listed
    assert {key: body[key] for key in body if key == "more"} == more
    assert typed not in answered.text


def beside(typed: str, *shared: str) -> dict[str, Any]:
    """A draft of a plain step, then the step `send` of `leaking`, which has the plain one's `shared` fields."""
    [send] = leaking(typed)["nodes"]
    plain = {**send, "id": str(uuid.uuid4()), "key": "plain", "type": "flow.transform@1", "config": {"fields": {}}}
    return {**EMPTY, "nodes": [plain, {**send, **{name: plain[name] for name in shared}}]}


def in_a_cycle(typed: str) -> dict[str, Any]:
    draft = beside(typed)
    one, two = (node["id"] for node in draft["nodes"])
    edges = [{"from": {"node": a, "port": "out"}, "to": {"node": b}} for a, b in ((one, two), (two, one))]
    return {**draft, "edges": edges}


def beside_an_unknown_type(typed: str) -> dict[str, Any]:
    draft = beside(typed)
    draft["nodes"][0]["type"] = "gone.thing@1"
    return draft


def given_to(typed: str, **config: Any) -> dict[str, Any]:
    """A draft whose step runs another workflow, giving it `typed`."""
    draft = leaking(typed)
    draft["nodes"][0] |= {"type": "flow.run_workflow@1", "config": {**config, "input": {"token": typed}}}
    return draft


def with_an_edge_to_a_missing_step(typed: str) -> dict[str, Any]:
    draft = leaking(typed)
    edge = {"from": {"node": draft["nodes"][0]["id"], "port": "out"}, "to": {"node": str(uuid.uuid4())}}
    return {**draft, "edges": [edge]}


def where_only_a_reference_goes(typed: str) -> dict[str, Any]:
    draft = leaking(typed)
    draft["nodes"][0]["type"] = "testkit.sealed@1"
    return draft


def assigned_under_an_unreadable_schema(typed: str) -> dict[str, Any]:
    draft = leaking(typed)
    draft["nodes"][0] |= {"type": "flow.set_variables@1", "config": {"assignments": {"token": typed}}}
    return {**draft, "settings": {"vars_schema": secret_field(pattern="^a")}}


def marked_under_then(typed: str) -> dict[str, Any]:
    properties = {"note": {"type": "string", "default": typed}, "token": {"type": "string"}}
    return with_settings(input_schema={"type": "object", "properties": properties, "then": secret_field()})


@pytest.mark.parametrize(
    "holding,step,field",
    [
        (lambda typed: beside(typed, "key"), 1, "/token"),
        (lambda typed: beside(typed, "id"), 1, "/token"),
        (in_a_cycle, 1, "/token"),
        (beside_an_unknown_type, 1, "/token"),
        (with_an_edge_to_a_missing_step, 0, "/token"),
        (lambda typed: leaking(cel(f"'{typed}' +")), 0, "/token"),
        (lambda typed: leaking({"$value": {"kind": "literal", "value": typed, "more": 1}}), 0, "/token"),
        (where_only_a_reference_goes, 0, "/token"),
        (assigned_under_an_unreadable_schema, 0, "/assignments/token"),
        (given_to, 0, "/input"),
        (lambda typed: with_settings(input_schema=secret_field(default=typed, pattern="^a")), None,
         "/settings/input_schema/properties/token"),
        (marked_under_then, None, "/settings/input_schema/properties/note"),
    ],
    ids=[
        "another step's key",
        "another step's id",
        "a cycle",
        "beside an unknown type",
        "an edge to a missing step",
        "a formula that can't be read",
        "a malformed value",
        "a value refused for its kind",
        "an assignment under an unreadable schema",
        "the input of a workflow not named",
        "a default in a schema with another problem",
        "a default in a schema with a mark that isn't read",
    ],
)  # fmt: skip
async def test_a_sensitive_value_beside_another_problem_is_never_handed_to_an_agent(
    served, signed_in, admin_sessionmaker, holding, step, field
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    token = await signed_in()
    workflow = await created(served, token)
    typed = secrets.token_hex(12)
    draft = holding(typed)
    await saved(served, token, workflow["id"], 1, draft)
    arguments = {"workflow_id": workflow["id"]}
    answered = await post(served, token, modern("tools/call", name="get_workflow", arguments=arguments))
    assert typed not in answered.text
    failed, body = told(answered)
    assert (failed, body["error"]) == (True, "sensitive_value")
    node = None if step is None else draft["nodes"][step]["id"]
    assert body["fields"] == [{"step": node, "field": field}]


async def test_a_value_written_for_an_unknown_workflow_is_read(served, signed_in) -> None:
    """No schema says which fields of a workflow that isn't there are sensitive."""
    token = await signed_in()
    workflow = await created(served, token)
    draft = given_to(secrets.token_hex(12), workflow_id=str(uuid.uuid4()))
    await saved(served, token, workflow["id"], 1, draft)
    assert (await read(served, token, workflow["id"]))["draft"] == draft


@pytest.mark.parametrize(
    "written",
    [ref, cel, lambda typed: cel(f"'{typed}'")],
    ids=["a reference's path", "a formula", "a formula's text"],
)
async def test_validation_never_says_what_was_typed_into_a_sensitive_field(
    served, signed_in, admin_sessionmaker, written
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    token = await signed_in()
    workflow = await created(served, token)
    typed = f"a{secrets.token_hex(12)}"  # a name, so that a formula made of it alone can be read
    draft = leaking(written(typed))
    await saved(served, token, workflow["id"], 1, draft)
    arguments = {"workflow_id": workflow["id"]}
    answered = await post(served, token, modern("tools/call", name="validate_draft", arguments=arguments))
    assert typed not in answered.text
    failed, body = told(answered)
    assert (failed, body["valid"]) == (False, False)
    assert {(d["node"], d["field"]) for d in body["diagnostics"]} == {(draft["nodes"][0]["id"], "/token")}
    assert "sensitive.literal" in [d["code"] for d in body["diagnostics"]]


async def test_a_version_holding_a_sensitive_value_is_never_handed_to_an_agent(
    served, signed_in, person, owner_sessionmaker, admin_sessionmaker
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    typed = secrets.token_hex(12)
    graph = leaking(typed)
    # written directly: no publish allows one
    _, workflow, version = await seed_workflow(owner_sessionmaker, tenant_id=person.tenant, graph=graph)
    arguments = {"workflow_id": str(workflow), "version_id": str(version)}
    token = await signed_in()
    answered = await post(served, token, modern("tools/call", name="get_workflow", arguments=arguments))
    assert told(answered) == (True, {
        "error": "sensitive_value",
        "message": "This version holds a value typed into a field marked sensitive, so an agent can't read it. A "
        "version never changes: a person must correct the draft in Dewpoint and publish it as a new version.",
        "fields": [{"step": graph["nodes"][0]["id"], "field": "/token"}],
    })  # fmt: skip
    assert typed not in answered.text


async def test_the_export_is_never_asked_for(served, signed_in, monkeypatch) -> None:
    """It refuses a draft for reasons that have nothing to do with a sensitive value."""
    get, asked = Api.get, []

    async def recorded(self: Api, *path: Any, **kw: Any) -> httpx.Response:
        asked.append(path[-1])
        return await get(self, *path, **kw)

    monkeypatch.setattr(Api, "get", recorded)
    token = await signed_in()
    workflow = await created(served, token)
    node = {"id": str(uuid.uuid4()), "key": "gone", "type": "gone.thing@1", "config": {}, "position": {"x": 0, "y": 0}}
    draft = {**EMPTY, "nodes": [node]}
    await saved(served, token, workflow["id"], 1, draft)
    assert (await read(served, token, workflow["id"]))["draft"] == draft
    assert [str(segment) for segment in asked] == ["sensitive-values", workflow["id"]]


INTERNAL = "Dewpoint failed to answer; its log says why."


@pytest.mark.parametrize("asked", ["draft", "version"])
@pytest.mark.parametrize(
    "status,answered,code,message",
    [
        (500, {"error": "internal"}, "unavailable", "Dewpoint failed to answer; try again later."),
        (404, {"error": "not_found"}, "not_found", "Not found in this tenant."),
        (403, {"error": "forbidden"}, "forbidden", "The person who approved this connection isn't allowed to do this."),
        (409, {"error": "busy"}, "busy", "Dewpoint refused this."),
        (422, {"error": "invalid"}, "invalid", "Dewpoint refused this."),
        (422, {"error": "too_costly"}, "too_costly", "Dewpoint refused this."),
        (200, {}, "internal_error", INTERNAL),
        (200, {"draft_revision": 2}, "internal_error", INTERNAL),
        (200, {"draft_revision": 2, "fields": None}, "internal_error", INTERNAL),
        (200, [], "internal_error", INTERNAL),
    ],
)
async def test_what_cant_be_checked_is_not_handed_over(
    served, signed_in, person, owner_sessionmaker, monkeypatch, asked, status, answered, code, message
) -> None:
    _, workflow, version = await seed_workflow(owner_sessionmaker, tenant_id=person.tenant, graph=GRAPH)
    get, others = Api.get, []

    async def failing(self: Api, *path: Any, **kw: Any) -> httpx.Response:
        if path[-1] == "sensitive-values":
            return httpx.Response(status, json=answered)
        others.append(path)
        return await get(self, *path, **kw)

    monkeypatch.setattr(Api, "get", failing)
    arguments = {"workflow_id": str(workflow)} | ({"version_id": str(version)} if asked == "version" else {})
    failed, body = await call(served, await signed_in(), "get_workflow", **arguments)
    assert (failed, body) == (True, {"error": code, "message": message})
    assert others == []


async def test_a_draft_too_costly_to_look_through_is_not_handed_over(
    served, signed_in, person, admin_sessionmaker
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    typed = secrets.token_hex(12)
    token = await signed_in()
    workflow = await created(served, token)
    draft = json.loads(json.dumps(assigning({**filled(200), "typed": typed}).data()))
    await saved(served, token, workflow["id"], 1, draft)
    failed, body = await call(served, token, "get_workflow", workflow_id=workflow["id"])
    assert (failed, body) == (True, {"error": "too_costly", "message": "Dewpoint refused this."})
    failed, body = await call(served, token, "validate_draft", workflow_id=workflow["id"])
    assert not failed and [d["code"] for d in body["diagnostics"]] == ["sensitive.too_costly"]
    assert typed not in json.dumps(body)


async def test_a_check_of_the_draft_is_none_of_a_version(
    served, signed_in, person, owner_sessionmaker, monkeypatch
) -> None:
    _, workflow, version = await seed_workflow(owner_sessionmaker, tenant_id=person.tenant, graph=GRAPH)
    get = Api.get

    async def of_the_draft(self: Api, *path: Any, **kw: Any) -> httpx.Response:
        return await get(self, *path)  # the query is lost

    monkeypatch.setattr(Api, "get", of_the_draft)
    arguments = {"workflow_id": str(workflow), "version_id": str(version)}
    failed, body = await call(served, await signed_in(), "get_workflow", **arguments)
    assert (failed, body) == (True, {"error": "internal_error", "message": INTERNAL})


def saving_after_each_check(
    monkeypatch: pytest.MonkeyPatch, another: httpx.AsyncClient, url: str, drafts: list[Any]
) -> list[int]:
    """Saves the next of `drafts` as another person each time the draft has been checked, before the tool is told so,
    while there is one. Returns the revision each check was of."""
    get, checked = Api.get, []

    async def save(draft: Any, revision: int) -> None:
        answered = await another.put(f"{url}/draft", json=draft, headers={"If-Match": f'"{revision}"'})
        assert answered.status_code == 200, answered.text

    async def saving(self: Api, *path: Any, **kw: Any) -> httpx.Response:
        response = await get(self, *path, **kw)
        if path[-1] == "sensitive-values":
            checked.append(response.json()["draft_revision"])
            if drafts:
                # in a context of its own: the other person's request isn't the agent's
                await asyncio.create_task(save(drafts.pop(0), checked[-1]), context=contextvars.Context())
        return response

    monkeypatch.setattr(Api, "get", saving)
    return checked


@pytest.mark.parametrize("leaks", [False, True])
async def test_a_draft_changed_between_check_and_read_is_checked_again(
    served, signed_in, person, owner_sessionmaker, api_settings, admin_sessionmaker, monkeypatch, leaks
) -> None:
    await sync_test_plugins(admin_sessionmaker)
    typed = secrets.token_hex(12)
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, GRAPH)
    editor, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "editor")
    async with editor:
        url = f"/api/v1/t/{person.tenant}/workflows/{workflow['id']}"
        checked = saving_after_each_check(monkeypatch, editor, url, [leaking(typed) if leaks else EMPTY])
        arguments = {"workflow_id": workflow["id"]}
        answered = await post(served, token, modern("tools/call", name="get_workflow", arguments=arguments))
    failed, body = told(answered)
    assert (checked, body["draft_revision"]) == ([2, 3], 3)
    if leaks:
        assert (failed, body["error"]) == (True, "sensitive_value")
        assert typed not in answered.text
    else:
        assert (failed, body["draft"]) == (False, EMPTY)


async def test_a_draft_that_keeps_changing_is_given_up_on(
    served, signed_in, person, owner_sessionmaker, api_settings, monkeypatch
) -> None:
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, GRAPH)
    editor, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "editor")
    async with editor:
        url = f"/api/v1/t/{person.tenant}/workflows/{workflow['id']}"
        checked = saving_after_each_check(monkeypatch, editor, url, [EMPTY, GRAPH, EMPTY, GRAPH])
        failed, body = await call(served, token, "get_workflow", workflow_id=workflow["id"])
    assert (failed, body) == (
        True,
        {"error": "draft_changing", "message": "The draft kept changing while it was read. Try again."},
    )
    assert checked == [2, 3, 4]


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("create_workflow", {"name": "Greeter"}),
        ("save_draft", {"workflow_id": str(uuid.uuid4()), "revision": 1, "draft": EMPTY}),
        ("validate_draft", {"workflow_id": str(uuid.uuid4())}),
    ],
)
async def test_a_read_only_grant_cant_create_or_save(served, signed_in, name, arguments) -> None:
    token = await signed_in("read")
    answer = await post(served, token, modern("tools/call", name=name, arguments=arguments))
    assert (answer.status_code, answer.json()) == (403, {"error": "insufficient_scope"})
    assert await call(served, token, "list_workflows") == (False, [])
