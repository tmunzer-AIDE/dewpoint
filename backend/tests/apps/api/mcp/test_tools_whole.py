# SPDX-License-Identifier: Apache-2.0
"""The tools as a set: they are the design's, their scopes are those their routes need, none lets a secret out, and
what the server tells an agent is enough to build a valid draft."""

import json
import logging
import re
import secrets
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from dewpoint.apps.api.mcp.endpoint import INSTRUCTIONS
from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.api.mcp.tools import TOOLS
from dewpoint.apps.dispatcher import start_call
from dewpoint.core import logs
from dewpoint.sdk import fields
from tests.apps.api.helpers import member_client
from tests.apps.api.mcp.helpers import a_tool, legacy, modern, post, told
from tests.apps.api.mcp.test_simulations import drafted, told_ok
from tests.apps.api.mcp.test_workflows import GRAPH, created, saved
from tests.apps.api.test_agent_principal import READ, SCOPE_TABLE, WF, T
from tests.apps.api.test_plugin_calls_api import fake, worker
from tests.apps.api.test_run_requests_api import keyed_app
from tests.apps.dispatcher.conftest import env
from tests.apps.dispatcher.support import workers as ready_workers
from tests.apps.dispatcher.test_draft_simulations import ran
from tests.apps.test_admission import current
from tests.apps.test_admission_drafts import calling
from tests.core.auth.test_oauth import consent, redeem
from tests.support.connections import add_connection
from tests.support.logs import rendered, stdlib_restored
from tests.support.registry import sync_test_plugins

pytestmark = pytest.mark.usefixtures("development_deployment")
# a Temporal server of these tests; a worker and the service it reaches; the API with fixture keys
__all__ = ["env", "fake", "keyed_app", "worker"]

# Each tool's routes, by the tool's name; a second word names another way to call it, with routes of its own.
CATALOGUE = ("GET", "/api/v1/node-types")  # outside a tenant: any agent reads it
SIMULATIONS = WF + "/draft/simulations"
ROUTES: dict[str, set[tuple[str, str]]] = {
    "whoami": set(),
    "list_step_types": {CATALOGUE},
    "get_step_type": {CATALOGUE},
    "list_connections": {("GET", T + "/connections")},
    "list_options": {("POST", T + "/node-types/{ref}/options")},
    "list_workflows": {("GET", T + "/workflows")},
    "get_workflow": {("GET", WF), ("GET", WF + "/sensitive-values")},
    "get_workflow version": {("GET", WF + "/versions/{version_id}"), ("GET", WF + "/sensitive-values")},
    "create_workflow": {("POST", T + "/workflows")},
    "save_draft": {("PUT", WF + "/draft")},
    "validate_draft": {("POST", WF + "/validate")},
    "get_step_inputs": {("GET", WF + "/draft/steps/{step_id}/seeds")},
    "simulate": {("POST", SIMULATIONS)},
    "simulate step": {("POST", SIMULATIONS)},
    "run_step_live": {("POST", SIMULATIONS)},
    "get_simulation": {("GET", SIMULATIONS + "/{request_id}"), ("GET", SIMULATIONS + "/{request_id}/steps")},
    "list_runs": {("GET", T + "/runs")},
    "get_run": {("GET", T + "/runs/{run_id}"), ("GET", T + "/runs/{run_id}/steps")},
    "get_step_attempts": {("GET", T + "/runs/{run_id}/steps/{step_id}/attempts")},
    "start_run": {("POST", WF + "/runs")},
    "cancel_run": {("POST", T + "/runs/{request_id}/cancel")},
}
GREET = GRAPH["nodes"][0]["id"]
EXAMPLE = {
    "graph_format": 1,
    "nodes": [
        {
            "id": "3f0c1d52-7a4e-4b8e-9c1a-5d2e6f7a8b90",
            "key": "greet",
            "type": "flow.transform@1",
            "config": {"fields": {"greeting": {"$value": {"kind": "cel", "expr": "'Hello ' + trigger.site"}}}},
            "position": {"x": 0, "y": 140},
        }
    ],
    "edges": [],
    "settings": {"input_schema": {"type": "object", "properties": {"site": {"type": "string"}}, "required": ["site"]}},
}


@pytest.fixture
async def built(keyed_app, admin_sessionmaker, dispatch_sessionmaker) -> None:
    await sync_test_plugins(admin_sessionmaker)
    await current(dispatch_sessionmaker)


def tool_of(called: str) -> str:
    return called.split()[0]


def arguments(
    workflow: str, version: str, simulation: str, run: str, reading: tuple[str, str], connection: str
) -> dict[str, Any]:
    """Arguments for each entry of ROUTES that its tool's schema accepts, about these things."""
    draft = {"workflow_id": workflow, "revision": 2}
    return {
        "whoami": {},
        "list_step_types": {},
        "get_step_type": {"ref": "flow.transform@1"},
        "list_connections": {},
        "list_options": {"ref": "testkit.pick@1", "field": "site_id", "connection_id": connection, "query": "si"},
        "list_workflows": {"query": "gre"},
        "get_workflow": {"workflow_id": workflow},
        "get_workflow version": {"workflow_id": workflow, "version_id": version},
        "create_workflow": {"name": f"W {uuid.uuid4().hex[:8]}"},
        "validate_draft": {"workflow_id": workflow},
        "get_step_inputs": {**draft, "step_id": GREET},
        "simulate": {**draft, "request_key": "simulate", "input": {"site": "HQ"}},
        "simulate step": {**draft, "request_key": "step", "step_id": GREET, "values": {"/trigger/site": "HQ"}},
        "run_step_live": {
            "request_key": "run_step_live",
            "workflow_id": reading[0],
            "revision": 2,
            "step_id": reading[1],
        },
        "get_simulation": {"workflow_id": workflow, "simulation_id": simulation},
        "list_runs": {},
        "get_run": {"run_id": run},
        "get_step_attempts": {"run_id": run, "step_id": GREET},
        "start_run": {
            "request_key": "start_run",
            "workflow_id": workflow,
            "input": {"site": "HQ"},
            "expected_version_id": version,
        },
        "cancel_run": {"run_id": run},
        "save_draft": {**draft, "draft": GRAPH},
    }


def unknown() -> dict[str, Any]:
    """Arguments about things that don't exist."""
    ids = [str(uuid.uuid4()) for _ in range(7)]
    return arguments(ids[0], ids[1], ids[2], ids[3], (ids[4], ids[5]), ids[6])


@pytest.fixture
def existing(built, worker, fake, served, signed_in, person, owner_sessionmaker, api_settings) -> Any:
    """Makes, as an agent with every scope, what the tools can be asked about: arguments that every tool
    succeeds with. `secret` is that of both connections: the one a step reads through, and the one a worker opens to
    list a picker's values from a local service."""

    async def make(secret: str) -> dict[str, Any]:
        token = await signed_in()
        workflow = await drafted(served, token)
        admin, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "admin")
        async with admin:
            url = f"/api/v1/t/{person.tenant}/workflows/{workflow}/publish"
            published = await admin.post(url, headers={"If-Match": '"2"'})
            kit = {
                "type": "testkit",
                "name": "Picker",
                "config": {"base_url": f"https://dewpoint.test:{fake[1].port}"},
                "secret": {"token": secret},
            }
            picker = await admin.post(f"/api/v1/t/{person.tenant}/connections", json=kit)
        assert published.status_code == 201, published.text
        assert picker.status_code == 201, picker.status_code
        given = {"workflow_id": workflow, "input": {"site": "HQ"}}
        run = await told_ok(served, token, "start_run", **given, request_key="run")
        simulation = await told_ok(served, token, "simulate", **given, request_key="simulation", revision=2)
        connection = await add_connection(
            owner_sessionmaker, person.tenant, config={"base_url": "https://dewpoint.test"}, secret={"token": secret}
        )
        graph = calling("testkit.http_read@1", connection)
        reading = await drafted(served, token, graph, "Reading")
        version = published.json()["version_id"]
        step_read = (reading, graph["nodes"][0]["id"])
        return arguments(workflow, version, simulation["id"], run["id"], step_read, picker.json()["id"])

    return make


def test_the_tools_are_exactly_the_designs() -> None:
    assert set(TOOLS) == {
        "whoami", "list_step_types", "get_step_type", "list_connections", "list_options", "list_workflows",
        "get_workflow", "create_workflow", "save_draft", "validate_draft", "get_step_inputs", "simulate",
        "run_step_live", "get_simulation", "list_runs", "get_run", "get_step_attempts", "start_run", "cancel_run",
    }  # fmt: skip


def test_each_tool_says_whether_it_changes_anything() -> None:
    assert {name for name, tool in TOOLS.items() if not tool.read_only} == {
        "create_workflow", "save_draft", "simulate", "run_step_live", "start_run", "cancel_run",
    }  # fmt: skip


def test_each_tools_scopes_are_those_its_routes_need() -> None:
    assert {tool_of(called) for called in ROUTES} == set(TOOLS)
    for name in ROUTES:
        tool, needed = TOOLS[tool_of(name)], {READ}
        for route in ROUTES[name] - {CATALOGUE}:
            scopes = SCOPE_TABLE[route]
            assert scopes is not None, (name, route)
            needed |= set(scopes)
        assert needed == set(tool.scopes) | {READ}, name


def template(method: str, path: str) -> tuple[str, str]:
    """The route a request's path is for: of those that match, the one with the most of it written out."""
    found = [
        route
        for route in (*SCOPE_TABLE, CATALOGUE)
        if route[0] == method and re.fullmatch(re.sub(r"\{\w+\}", "[^/]+", route[1]), path)
    ]
    assert found, (method, path)
    return min(found, key=lambda route: route[1].count("{"))


async def test_a_grant_with_exactly_a_tools_scopes_is_never_refused_for_scope(
    served, existing, signed_in, monkeypatch
) -> None:
    known, request, sent = await existing(secrets.token_urlsafe(24)), Api._request, set()

    async def recorded(self: Api, method: str, url: str, **kw: Any) -> Any:
        sent.add(template(method, url))
        return await request(self, method, url, **kw)

    monkeypatch.setattr(Api, "_request", recorded)
    tokens: dict[tuple[str, ...], str] = {}
    assert set(known) == set(ROUTES)
    for asked in (known, unknown()):
        for name, given in asked.items():
            scopes = tuple(dict.fromkeys((READ, *TOOLS[tool_of(name)].scopes)))
            if scopes not in tokens:
                tokens[scopes] = await signed_in(*scopes)
            sent.clear()
            answer = await post(served, tokens[scopes], modern("tools/call", name=tool_of(name), arguments=given))
            assert answer.status_code == 200, (name, answer.text)
            failed, body = told(answer)
            assert not (failed and body["error"] in ("scope", "forbidden", "not_for_agents")), (name, body)
            if asked is known:
                assert not failed, (name, body)
                assert sent == ROUTES[name], name
            else:
                assert sent <= ROUTES[name], name


REFUSED: dict[str, dict[str, Any]] = {
    "get_step_type": {"ref": "flow.nothing@1"},
    "create_workflow": {"name": "Greeter"},
    "list_options": {"ref": "flow.nothing@1", "field": "nope"},
    "list_runs": {"before": "yesterday", "before_id": str(uuid.uuid4())},
}


async def test_no_answer_and_no_log_line_holds_a_secret(
    served, existing, person, api_sessionmaker, api_settings, monkeypatch, caplog
) -> None:
    """Each tool succeeds once and is refused once. A worker really opens the planted connection to list a picker's
    values, and its log is searched too. A step's own use of its connection is not covered: nothing runs what is
    started here. The code and its verifier are spent before the log is captured, so for those two this searches only
    what comes after."""
    planted = secrets.token_urlsafe(24)
    known = await existing(planted)
    asked = await consent(api_sessionmaker, person, api_settings, scopes=("read", "draft", "run"))
    tokens = await redeem(api_sessionmaker, asked, api_settings)
    hidden = {"connection": planted, "access": tokens.access, "refresh": tokens.refresh, "code": asked.code,
              "verifier": asked.verifier}  # fmt: skip
    refused = {**unknown(), **REFUSED}
    for name in ("whoami", "list_step_types", "list_connections", "list_workflows"):  # nothing they take is refused
        refused[name] = {"another": True}

    async def breaks(api: Api, given: dict[str, Any]) -> object:
        raise RuntimeError(f"a detail holding {planted} and {tokens.access}")

    answers = []
    with stdlib_restored(), rendered() as lines:
        logs.configure()  # as the API's process is
        caplog.set_level(logging.DEBUG)
        for given, fails in ((known, False), (refused, True)):
            assert set(given) == set(ROUTES)
            for name in given:
                answer = await post(
                    served, tokens.access, modern("tools/call", name=tool_of(name), arguments=given[name])
                )
                assert told(answer)[0] == fails, (name, answer.text)
                answers.append(answer)
        a_tool(monkeypatch, breaks)
        broken = await post(served, tokens.access, modern("tools/call", name="probe", arguments={}))
        assert told(broken)[1]["error"] == "internal_error"
        answers.append(broken)
        written = "\n".join([*lines(), caplog.text, *(repr(vars(record)) for record in caplog.records)])
    assert "mcp_tool_failed" in written
    for what, value in hidden.items():
        assert value not in written, what
        for answer in answers:
            assert value not in answer.text and value not in str(answer.headers), what


async def test_a_sensitive_input_is_never_read_back(
    built, env, served, signed_in, person, owner_sessionmaker, dispatch_sessionmaker, worker_sessionmaker, api_settings
) -> None:
    """A simulation, then a real run, each given a secret in an input field marked sensitive and run to its end by a
    worker: no reading tool answers the secret, though a step copies it where no schema marks it."""
    schema = {
        "type": "object",
        "properties": {"token": {"type": "string", "x-sensitive": True}, "site": {"type": "string"}},
        "required": ["token", "site"],
    }
    config = {"fields": {"copy": ref("trigger.token"), "site": ref("trigger.site")}}
    copies, echoes = step("copies", "flow.transform@1", config), step("echoes", "testkit.echo@1", {})
    echoes["config"] = {"value": ref("steps.copies.output.copy")}
    edge = {"from": {"node": copies["id"], "port": "out"}, "to": {"node": echoes["id"]}}
    graph = {"graph_format": 1, "nodes": [copies, echoes], "edges": [edge], "settings": {"input_schema": schema}}
    typed, token = secrets.token_urlsafe(24), await signed_in()
    workflow = await drafted(served, token, graph)
    admin, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "admin")
    async with admin:
        url = f"/api/v1/t/{person.tenant}/workflows/{workflow}/publish"
        published = await admin.post(url, headers={"If-Match": '"2"'})
    assert published.status_code == 201, published.text
    await ready_workers(owner_sessionmaker)
    start_call.install(env.client)

    async def ended(name: str, **more: Any) -> str:
        """Starts one with the tool `name` and runs it to its end."""
        given = {"workflow_id": workflow, "request_key": name, "input": {"token": typed, "site": "HQ"}, **more}
        answered = await post(served, token, modern("tools/call", name=name, arguments=given))
        failed, body = told(answered)
        assert not failed, body
        assert typed not in answered.text
        request = SimpleNamespace(id=body["id"])
        ctx = SimpleNamespace(tenant_id=person.tenant)
        result = await ran(env, ctx, request, dispatch_sessionmaker, worker_sessionmaker, api_settings)
        assert result.status == "succeeded", result.error
        return str(body["id"])

    simulation, run = await ended("simulate", revision=2), await ended("start_run")
    reads: list[tuple[str, dict[str, Any]]] = [
        ("get_simulation", {"workflow_id": workflow, "simulation_id": simulation}),
        ("get_run", {"run_id": run}),
        ("list_runs", {}),
        *(
            ("get_step_attempts", {"run_id": of, "step_id": s["id"]})
            for of in (simulation, run)
            for s in (copies, echoes)
        ),
    ]
    # the copies are there, masked: the steps' previews were read (a simulated step wraps its example)
    shown = {
        "get_simulation": [{"copy": "[redacted]", "site": "HQ"}, {"value": {"simulated": "[redacted]"}}],
        "get_run": [{"copy": "[redacted]", "site": "HQ"}, {"value": "[redacted]"}],
    }
    for name, given in reads:
        answered = await post(served, token, modern("tools/call", name=name, arguments=given))
        failed, body = told(answered)
        assert not failed, (name, body)
        assert typed not in answered.text, name
        if name in shown:
            assert [s["final"]["output"] for s in body["steps"]["steps"]] == shown[name], name


def values() -> list[dict[str, Any]]:
    """Each computed value INSTRUCTIONS writes as an example."""
    found, decoder = [], json.JSONDecoder()
    for start in re.finditer(r'\{"\$value"', INSTRUCTIONS):
        found.append(decoder.raw_decode(INSTRUCTIONS, start.start())[0])
    return found


def test_the_instructions_name_every_step_of_the_loop_and_fit() -> None:
    assert len(INSTRUCTIONS) < 7000
    for word in ("list_step_types", "get_step_type", "save_draft", "validate_draft", "simulate", "get_simulation",
                 '"$value"', "graph_format"):  # fmt: skip
        assert word in INSTRUCTIONS, word
    known = {*TOOLS, "graph_format", "input_schema", "config_schema"}
    known |= {argument for tool in TOOLS.values() for argument in tool.schema["properties"]}
    for quoted in re.findall(r"`([^`]+)`", INSTRUCTIONS):
        for word in re.findall(r"[$\w]+", quoted):
            assert "_" not in word or "$" in word or word in known, word


def test_the_instructions_name_the_marks_a_schema_carries() -> None:
    for mark in (fields.CONNECTION, fields.OPTIONS, fields.LITERAL, fields.KINDS, fields.SENSITIVE, "$cut"):
        assert f"`{mark}`" in INSTRUCTIONS, mark


async def test_the_instructions_example_draft_is_valid(built, served, signed_in) -> None:
    assert json.dumps(EXAMPLE) in INSTRUCTIONS
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, EXAMPLE)
    checked = await told_ok(served, token, "validate_draft", workflow_id=workflow["id"])
    assert (checked["valid"], checked["diagnostics"]) == (True, [])


async def test_each_value_the_instructions_show_is_valid_in_a_step_after_the_example(built, served, signed_in) -> None:
    shown = values()
    assert {value["$value"]["kind"] for value in shown} == {"literal", "ref", "template", "cel"}
    after = {
        "id": str(uuid.uuid4()),
        "key": "after",
        "type": "flow.transform@1",
        "config": {"fields": {f"v{n}": value for n, value in enumerate(shown)}},
    }
    edge = {"from": {"node": EXAMPLE["nodes"][0]["id"], "port": "out"}, "to": {"node": after["id"]}}
    draft = {**EXAMPLE, "nodes": [*EXAMPLE["nodes"], after], "edges": [edge]}
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, draft)
    checked = await told_ok(served, token, "validate_draft", workflow_id=workflow["id"])
    assert (checked["valid"], checked["diagnostics"]) == (True, [])


def step(key: str, ref: str, config: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"id": str(uuid.uuid4()), "key": key, "type": ref, "config": config, **more}


def ref(path: str, **default: Any) -> dict[str, Any]:
    return {"$value": {"kind": "ref", "path": path, **default}}


def cel(expr: str) -> dict[str, Any]:
    return {"$value": {"kind": "cel", "expr": expr}}


async def test_the_shapes_the_instructions_describe_are_valid(built, served, signed_in) -> None:
    """Branches that meet, a switch's own ports, a loop read through what it collects, an error port, an optional
    input field, a variable, a filter and the workflow's outputs; and what they say is refused, is."""
    optional = "has(trigger.note) ? trigger.note : ''"
    assert f"`{optional}`" in INSTRUCTIONS
    skipped = "has(steps.<key>.output) ? steps.<key>.output.<field> : ''"
    assert f"`{skipped}`" in INSTRUCTIONS
    assert "After a step set to continue, its output and its error both need a default" in INSTRUCTIONS
    skipped = skipped.replace("<key>", "yes").replace("<field>", "note")
    check = step("check", "flow.if@1", {"condition": cel("size(trigger.sites) > 0")})
    yes = step("yes", "flow.transform@1", {"fields": {"note": cel(optional)}}, options={"on_error": "port"})
    no = step("no", "flow.transform@1", {"fields": {"n": 1}}, options={"on_error": "continue"})
    why = {name: ref(f"steps.yes.error.{name}") for name in ("message", "code", "attempt")}
    failed = step("failed", "flow.transform@1", {"fields": why})
    text = {"$value": {"kind": "template", "parts": [{"text": "n: "}, {"ref": "steps.no.output.n", "default": "0"}]}}
    joined = {"note": ref("steps.yes.output.note", default="none"), "tested": cel(skipped), "text": text,
              "why": ref("steps.no.error.message", default="")}  # fmt: skip
    meet = step("meet", "flow.transform@1", {"fields": joined})
    each = step("each", "flow.loop@1", {"items": ref("trigger.sites"), "collect": ref("steps.mark.output.site")})
    mark = step("mark", "flow.transform@1", {"fields": {"site": ref("item"), "at": ref("index")}})
    count = step(
        "count",
        "flow.transform@1",
        {"fields": {"all": ref("steps.each.output.items")}},
        options={"on_error": "continue"},
    )
    cases = [{"port": "many", "when": cel("size(trigger.sites) > 9")}]
    switch = step("switch", "flow.switch@1", {"cases": cases})
    put = step("put", "flow.set_variables@1", {"assignments": {"seen": cel("size(trigger.sites)")}})
    keep = step(
        "keep", "flow.filter@1", {"items": ref("trigger.sites"), "predicate": cel("item != '' && index < vars.seen")}
    )
    ends = [step(key, "flow.transform@1", {"fields": {"first": ref("trigger.sites[0]", default="")}}) for key in "xy"]

    def edge(source: dict[str, Any], port: str, to: dict[str, Any]) -> dict[str, Any]:
        return {"from": {"node": source["id"], "port": port}, "to": {"node": to["id"]}}

    properties = {"sites": {"type": "array", "items": {"type": "string"}}, "note": {"type": "string"}}
    draft = {
        "graph_format": 1,
        "nodes": [check, yes, no, failed, meet, each, mark, count, put, keep, switch, *ends],
        "edges": [
            edge(check, "true", yes), edge(check, "false", no), edge(yes, "error", failed), edge(yes, "out", meet),
            edge(no, "out", meet), edge(meet, "out", each), edge(each, "body", mark), edge(each, "done", count),
            edge(count, "out", put), edge(put, "out", keep), edge(keep, "out", switch),
            edge(switch, "many", ends[0]), edge(switch, "default", ends[1]),
        ],
        "settings": {
            "input_schema": {"type": "object", "properties": properties, "required": ["sites"]},
            "vars_schema": {"type": "object", "properties": {"seen": {"type": "integer", "default": 0}}},
            "outputs": {"sites": ref("steps.count.output.all", default=[])},
        },
    }  # fmt: skip
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, draft)
    checked = await told_ok(served, token, "validate_draft", workflow_id=workflow["id"])
    assert (checked["valid"], checked["diagnostics"]) == (True, [])

    part = {"ref": "steps.no.output.n", "default": 0}
    wrong = {
        "note": ref("steps.yes.output.note"),
        "tested": cel("has(steps.yes.output.note) ? steps.yes.output.note : ''"),
        "text": {"$value": {"kind": "template", "parts": [part]}},
        "why": ref("steps.no.error.message"),
    }
    meet["config"] = {"fields": wrong}
    draft["settings"]["outputs"] = {"sites": ref("steps.count.output.all")}
    put["config"] = {"assignments": {"seen": cel("size(steps.mark.output.site)")}}
    yes["config"] = {"fields": {"note": ref("trigger.note")}}
    await saved(served, token, workflow["id"], 2, draft)
    checked = await told_ok(served, token, "validate_draft", workflow_id=workflow["id"])
    assert not checked["valid"]
    assert {(d["node"], d["code"], d["field"]) for d in checked["diagnostics"] if d["severity"] == "error"} >= {
        (put["id"], "ref.out_of_scope", "/assignments/seen"),
        (meet["id"], "ref.conditional", "/fields/note"),
        (meet["id"], "cel.conditional_ref", "/fields/tested"),
        (meet["id"], "value.syntax", "/fields/text"),
        (meet["id"], "ref.conditional", "/fields/why"),  # `no` may have succeeded
        (None, "ref.conditional", "/settings/outputs/sites"),  # `count` may fail and the run go on
        (yes["id"], "ref.conditional", "/fields/note"),
    }


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_tools_list_over_the_wire(served, signed_in, revision) -> None:
    answer = await post(served, await signed_in(), revision("tools/list"))
    listed = answer.json()["result"]["tools"]
    assert {tool["name"] for tool in listed} == set(TOOLS)
    assert len(listed) == 19
    for tool in listed:
        assert tool["inputSchema"] == TOOLS[tool["name"]].schema
        assert tool["annotations"]["readOnlyHint"] is TOOLS[tool["name"]].read_only
