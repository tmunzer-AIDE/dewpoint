# SPDX-License-Identifier: Apache-2.0
"""The simulation tools: an agent simulates a draft or one of its steps and reads the result, runs a step that only
reads for real, and never one that writes."""

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.api.mcp.tool import MAX_RESULT
from dewpoint.apps.api.mcp.tools import TOOLS
from tests.apps.api.mcp.helpers import call, final, modern, post, previewed, told
from tests.apps.api.mcp.test_workflows import EMPTY, GRAPH, created, saved
from tests.apps.api.test_run_requests_api import keyed_app
from tests.apps.api.test_simulation_steps import looped, ran_loop
from tests.apps.test_admission import current
from tests.apps.test_admission_drafts import calling
from tests.core.auth.test_oauth import connected, new_person, rows
from tests.support.connections import add_connection
from tests.support.registry import sync_test_plugins

pytestmark = pytest.mark.usefixtures("development_deployment")
__all__ = [
    "keyed_app",
    "looped",
]  # the API with fixture keys, which admission seals a request's values with; a simulation of a loop

GREET = GRAPH["nodes"][0]["id"]
NEVER_WRITES = "An agent can't run a step that writes for real: a person does that in Dewpoint. Simulate it instead."
NAMES = ("get_step_inputs", "simulate", "run_step_live", "get_simulation")


@pytest.fixture(autouse=True)
async def built(keyed_app, admin_sessionmaker, dispatch_sessionmaker) -> None:
    await sync_test_plugins(admin_sessionmaker)
    await current(dispatch_sessionmaker)


async def drafted(app: Any, token: str, graph: Any = GRAPH, name: str = "Greeter") -> str:
    """A workflow whose draft is `graph`, at revision 2."""
    workflow = await created(app, token, name)
    await saved(app, token, workflow["id"], 1, graph)
    return str(workflow["id"])


async def told_ok(app: Any, token: str, name: str, /, **arguments: Any) -> Any:
    failed, body = await call(app, token, name, **arguments)
    assert not failed, body
    return body


def asked(wf: str, key: str = "a", **arguments: Any) -> dict[str, Any]:
    return {"workflow_id": wf, "revision": 2, "request_key": key, **arguments}


async def requests(owner: Any, columns: str = "mode") -> list[Any]:
    return await rows(owner, f"select {columns} from run_requests")  # noqa: S608


async def test_a_draft_is_simulated_and_its_request_is_read_back(served, signed_in) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    started = await told_ok(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    assert (started["mode"], started["status"], started["draft_revision"]) == ("simulate", "queued", 2)
    found = await told_ok(served, token, "get_simulation", workflow_id=wf, simulation_id=started["id"])
    assert set(found) == {"simulation", "steps"}
    assert found["simulation"]["request"]["id"] == started["id"]
    assert found["simulation"]["input"] == {"site": "HQ"}
    assert found["steps"]["given"] == "input"


async def test_a_simulation_too_large_to_return_comes_without_its_steps_previews(
    served, signed_in, monkeypatch
) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    started = await told_ok(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    target = {"workflow_id": wf, "simulation_id": started["id"]}
    whole = await told_ok(served, token, "get_simulation", **target)
    assert "more" not in whole
    previewed(monkeypatch, MAX_RESULT // 8)
    reduced = await told_ok(served, token, "get_simulation", **target)
    assert reduced["simulation"] == whole["simulation"]
    assert "get_step_attempts" in reduced["more"] and "`run_id`" in reduced["more"]
    kept = {name: value for name, value in final(0).items() if name not in ("input", "output", "effect")}
    assert [step["final"] for step in reduced["steps"]["steps"]] == [kept] * len(GRAPH["nodes"])
    previewed(monkeypatch, 10, error="e" * MAX_RESULT)
    failed, body = await call(served, token, "get_simulation", **target)
    assert (failed, body["error"]) == (True, "too_large")


async def test_a_step_in_a_loop_is_read_item_by_item_with_the_simulations_id(
    served, looped, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, wf, simulation = looped
    await ran_loop(owner_sessionmaker, ctx, simulation)
    async with owner_sessionmaker() as s, s.begin():  # as the dispatcher records once Temporal has it
        await s.execute(text("update run_requests set status = 'started' where id = :i"), {"i": simulation})
    reader = await new_person(owner_sessionmaker, api_settings, tenant=ctx.tenant_id)
    token = (await connected(api_sessionmaker, reader, api_settings, scopes=("read",))).access
    found = await told_ok(served, token, "get_simulation", workflow_id=str(wf), simulation_id=str(simulation))
    [step] = [step for step in found["steps"]["steps"] if step["key"] == "x"]
    assert (step["final"], step["statuses"]) == (None, {"succeeded": 1, "failed": 2, "skipped": 9})
    one = {"run_id": str(simulation), "step_id": step["step_id"]}
    attempts = await told_ok(served, token, "get_step_attempts", **one, iteration="l:0")
    assert [(a["iteration_key"], a["attempt"], a["status"]) for a in attempts["items"]] == [
        ("l:0", 1, "failed"),
        ("l:0", 2, "succeeded"),
    ]
    tool = TOOLS["get_step_attempts"]
    for said in (tool.description, tool.schema["properties"]["run_id"]["description"]):
        assert "simulation" in said


async def test_a_simulation_that_isnt_there_is_not_found(served, signed_in) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    failed, body = await call(served, token, "get_simulation", workflow_id=wf, simulation_id=str(uuid.uuid4()))
    assert (failed, body["error"]) == (True, "not_found")


async def test_the_same_key_starts_nothing_twice(served, signed_in, owner_sessionmaker) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    first = await told_ok(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    again = await told_ok(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    assert again["id"] == first["id"]
    assert len(await requests(owner_sessionmaker)) == 1


async def test_the_same_key_with_other_values_is_a_conflict(served, signed_in) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    await told_ok(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    failed, body = await call(served, token, "simulate", **asked(wf, input={"site": "Lab"}))
    assert (failed, body["error"]) == (True, "idempotency_conflict")


async def test_another_grants_same_key_is_its_own(
    served, signed_in, person, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    other = await new_person(owner_sessionmaker, api_settings, tenant=person.tenant)
    theirs = (await connected(api_sessionmaker, other, api_settings, scopes=("read", "draft", "run"))).access
    first = await told_ok(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    second = await told_ok(served, theirs, "simulate", **asked(wf, input={"site": "HQ"}))
    assert first["id"] != second["id"]


async def test_a_stale_revision_is_refused(served, signed_in) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    failed, body = await call(served, token, "simulate", **{**asked(wf, input={"site": "HQ"}), "revision": 1})
    assert failed
    assert (body["error"], body["draft_revision"]) == ("draft_conflict", 2)


async def test_an_invalid_draft_is_refused_with_its_diagnostics(served, signed_in) -> None:
    token = await signed_in()
    node = {"id": str(uuid.uuid4()), "key": "gone", "type": "gone.thing@1", "config": {}, "position": {"x": 0, "y": 0}}
    wf = await drafted(served, token, {**EMPTY, "nodes": [node]})
    failed, body = await call(served, token, "simulate", **asked(wf))
    assert (failed, body["error"]) == (True, "invalid")
    assert [d["code"] for d in body["diagnostics"]] == ["node.unknown_type"]


async def test_a_refusal_with_messages_tells_them(served, signed_in) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    failed, body = await call(served, token, "simulate", **asked(wf, input={"site": 5}))
    assert (failed, body["error"]) == (True, "input_invalid")
    assert body["messages"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"input": {}, "step_id": GREET},
        {"values": {}},
        {"absent": []},
        {"step_id": GREET, "absent": ["/trigger/site"] * 201},
        {"input": {}, "mode": "live"},
        {"input": {}, "confirm": "lab"},
    ],
)
async def test_input_and_a_step_together_are_refused_before_any_call(
    served, signed_in, owner_sessionmaker, arguments
) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    failed, body = await call(served, token, "simulate", **asked(wf, **arguments))
    assert (failed, body["error"]) == (True, "invalid_arguments")
    assert await requests(owner_sessionmaker) == []


@pytest.mark.parametrize("name", ["simulate", "run_step_live"])
@pytest.mark.parametrize("key", ["", "a b", "a\nb", "a\n", "é", "x" * 129])
async def test_a_request_key_that_cant_be_a_header_is_refused_before_any_call(
    served, signed_in, monkeypatch, name, key
) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    sent: list[Any] = []

    async def recorded(self: Api, *path: Any, **kw: Any) -> Any:
        sent.append(path)
        raise AssertionError("nothing is sent")

    monkeypatch.setattr(Api, "post", recorded)
    failed, body = await call(served, token, name, **asked(wf, key, step_id=GREET))
    assert (failed, body["error"]) == (True, "invalid_arguments")
    assert sent == []


@pytest.mark.parametrize("revision", [0, 2147483648, 1e300])
@pytest.mark.parametrize("name", ["get_step_inputs", "simulate", "run_step_live"])
async def test_a_revision_no_draft_can_have_is_refused(served, signed_in, name, revision) -> None:
    token = await signed_in()
    arguments = {"workflow_id": str(uuid.uuid4()), "revision": revision, "step_id": GREET}
    if name != "get_step_inputs":
        arguments["request_key"] = "a"
    failed, body = await call(served, token, name, **arguments)
    assert (failed, body["error"]) == (True, "invalid_arguments")
    assert [problem["path"] for problem in body["problems"]] == ["/revision"]


async def test_one_steps_inputs_are_listed(served, signed_in) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    found = await told_ok(served, token, "get_step_inputs", workflow_id=wf, step_id=GREET, revision=2)
    assert [entry["pointer"] for entry in found["entries"]] == ["/trigger/site"]


async def test_one_step_is_simulated_with_given_values(served, signed_in) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    started = await told_ok(served, token, "simulate", **asked(wf, step_id=GREET, values={"/trigger/site": "HQ"}))
    assert (started["mode"], started["target_step_id"]) == ("simulate", GREET)
    found = await told_ok(served, token, "get_simulation", workflow_id=wf, simulation_id=started["id"])
    assert found["simulation"]["seeds"] is not None
    assert found["steps"]["given"] == "seeded"


@pytest.fixture
async def connection(person, owner_sessionmaker) -> uuid.UUID:
    return await add_connection(owner_sessionmaker, person.tenant, config={"base_url": "https://dewpoint.test"})


async def test_a_reading_step_runs_live_and_a_writing_one_never_does(
    served, signed_in, connection, owner_sessionmaker
) -> None:
    token = await signed_in()
    reading = await drafted(served, token, calling("testkit.http_read@1", connection), "reading")
    writing = await drafted(served, token, calling("testkit.http_call@1", connection), "writing")
    step = calling("testkit.http_call@1", connection)["nodes"][0]["id"]
    refused = await call(served, token, "run_step_live", **asked(writing, "w", step_id=step))
    assert refused == (True, {"error": "not_for_agents", "message": NEVER_WRITES})
    assert await requests(owner_sessionmaker) == []
    started = await told_ok(served, token, "run_step_live", **asked(reading, "r", step_id=step))
    assert (started["mode"], started["target_step_id"]) == ("live", step)
    assert [row.mode for row in await requests(owner_sessionmaker)] == ["live"]


async def test_a_live_step_retried_under_its_key_starts_nothing_twice(
    served, signed_in, connection, owner_sessionmaker
) -> None:
    token = await signed_in()
    wf = await drafted(served, token, calling("testkit.http_read@1", connection), "reading")
    step = calling("testkit.http_read@1", connection)["nodes"][0]["id"]
    first = await told_ok(served, token, "run_step_live", **asked(wf, "r", step_id=step))
    again = await told_ok(served, token, "run_step_live", **asked(wf, "r", step_id=step))
    assert (again["id"], again["mode"]) == (first["id"], "live")
    assert [row.mode for row in await requests(owner_sessionmaker)] == ["live"]


async def test_a_start_the_server_cant_take_now_says_why(served, signed_in, owner_sessionmaker) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    async with owner_sessionmaker() as s, s.begin():
        await s.execute(text("delete from current_build"))
    failed, body = await call(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    assert (failed, body["error"]) == (True, "no_current_build")
    assert body["messages"]
    assert all(isinstance(message, str) for message in body["messages"])


async def test_a_step_of_a_type_the_catalogue_lacks_is_never_run_live(served, signed_in, owner_sessionmaker) -> None:
    token = await signed_in()
    step = str(uuid.uuid4())
    node = {"id": step, "key": "gone", "type": "gone.thing@1", "config": {}, "position": {"x": 0, "y": 0}}
    wf = await drafted(served, token, {**EMPTY, "nodes": [node]})
    failed, body = await call(served, token, "run_step_live", **asked(wf, step_id=step))
    assert (failed, body["error"]) == (True, "invalid")
    assert await requests(owner_sessionmaker) == []


async def test_run_step_live_never_confirms(served, signed_in, connection, monkeypatch) -> None:
    token = await signed_in()
    reading = await drafted(served, token, calling("testkit.http_read@1", connection), "reading")
    step = calling("testkit.http_read@1", connection)["nodes"][0]["id"]
    greeter = await drafted(served, token)
    post_, sent = Api.post, []

    async def recorded(self: Api, *path: Any, **kw: Any) -> Any:
        sent.append(kw.get("json"))
        return await post_(self, *path, **kw)

    monkeypatch.setattr(Api, "post", recorded)
    await told_ok(served, token, "simulate", **asked(greeter, "a", input={"site": "HQ"}))
    await told_ok(served, token, "simulate", **asked(greeter, "b", step_id=GREET, values={"/trigger/site": "HQ"}))
    await told_ok(served, token, "run_step_live", **asked(reading, "c", step_id=step))
    assert [body["mode"] for body in sent] == ["simulate", "simulate", "live"]
    assert not any("confirm" in json.dumps(body) for body in sent)
    for name in NAMES:
        assert "confirm" not in TOOLS[name].schema["properties"], name
    failed, body = await call(served, token, "run_step_live", **asked(reading, "d", step_id=step, confirm="lab"))
    assert (failed, body["error"]) == (True, "invalid_arguments")
    assert len(sent) == 3


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("get_step_inputs", {"revision": 1, "step_id": GREET}),
        ("simulate", {"revision": 1, "request_key": "a"}),
        ("run_step_live", {"revision": 1, "request_key": "a", "step_id": GREET}),
    ],
)
async def test_a_grant_without_run_cant_simulate(served, signed_in, name, arguments) -> None:
    token = await signed_in("read", "draft")
    message = modern("tools/call", name=name, arguments={"workflow_id": str(uuid.uuid4()), **arguments})
    answer = await post(served, token, message)
    assert (answer.status_code, answer.json()) == (403, {"error": "insufficient_scope"})
    assert 'scope="read draft run"' in answer.headers["WWW-Authenticate"]


async def test_a_read_only_grant_reads_a_simulation(served, signed_in, person, api_sessionmaker, api_settings) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    started = await told_ok(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    reader = (await connected(api_sessionmaker, person, api_settings, scopes=("read",))).access
    answered = await post(
        served,
        reader,
        modern("tools/call", name="get_simulation", arguments={"workflow_id": wf, "simulation_id": started["id"]}),
    )
    assert told(answered)[0] is False


async def test_a_simulation_started_by_an_agent_says_with_what(served, signed_in, owner_sessionmaker) -> None:
    token = await signed_in()
    wf = await drafted(served, token)
    await told_ok(served, token, "simulate", **asked(wf, input={"site": "HQ"}))
    [request] = await requests(owner_sessionmaker, "oauth_grant_id, oauth_client")
    [grant] = await rows(owner_sessionmaker, "select id from oauth_grants")
    assert (request.oauth_grant_id, request.oauth_client) == (grant.id, "Test agent")


def test_only_reading_tools_say_they_only_read() -> None:
    assert {name: (TOOLS[name].scopes, TOOLS[name].read_only) for name in NAMES} == {
        "get_step_inputs": (("read", "draft", "run"), True),
        "simulate": (("read", "draft", "run"), False),
        "run_step_live": (("read", "draft", "run"), False),
        "get_simulation": (("read",), True),
    }
