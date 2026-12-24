# SPDX-License-Identifier: Apache-2.0
"""The run tools: an agent lists and reads runs, starts a published workflow, which a retry never starts twice, and
cancels a run."""

import uuid
from typing import Any, get_args

import httpx
import pytest

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.api.mcp.tool import MAX_RESULT
from dewpoint.apps.api.mcp.tools import TOOLS
from dewpoint.apps.api.routes.runs import ListedStatus
from dewpoint.engine.runtime.scheduler import iteration_key
from tests.apps.api.helpers import member_client, session_client
from tests.apps.api.mcp.helpers import call, final, modern, post, previewed
from tests.apps.api.mcp.test_simulations import drafted, requests, told_ok
from tests.apps.api.mcp.test_workflows import GRAPH, created, saved
from tests.apps.api.test_run_requests_api import keyed_app
from tests.apps.test_admission import current
from tests.support.registry import sync_test_plugins

pytestmark = pytest.mark.usefixtures("development_deployment")
__all__ = ["keyed_app"]  # the API with fixture keys, which admission seals a request's values with

NAMES = ("list_runs", "get_run", "get_step_attempts", "start_run", "cancel_run")
STEP = GRAPH["nodes"][0]["id"]
# the same steps, one moved: another draft to publish
MOVED = {**GRAPH, "nodes": [{**GRAPH["nodes"][0], "position": {"x": 1, "y": 1}}, *GRAPH["nodes"][1:]]}
MORE = (
    "Ask again with `before` and `before_id` set to the last run's `queued_at` and `id`, and the same filters as now."
)


@pytest.fixture(autouse=True)
async def built(keyed_app, admin_sessionmaker, dispatch_sessionmaker) -> None:
    await sync_test_plugins(admin_sessionmaker)
    await current(dispatch_sessionmaker)


@pytest.fixture
async def publish(served, person, owner_sessionmaker, api_settings):
    """Publishes a workflow's draft as a person does, and answers the new version's id."""
    admin, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "admin")

    async def draft(workflow_id: str, revision: int = 2) -> str:
        url = f"/api/v1/t/{person.tenant}/workflows/{workflow_id}/publish"
        answered = await admin.post(url, headers={"If-Match": f'"{revision}"'})
        assert answered.status_code == 201, answered.text
        return str(answered.json()["version_id"])

    async with admin:
        yield draft


async def published(app: Any, token: str, publish: Any) -> tuple[str, str]:
    """A published workflow and its active version."""
    wf = await drafted(app, token)
    return wf, await publish(wf)


def asked(wf: str, key: str = "a", site: Any = "HQ", **arguments: Any) -> dict[str, Any]:
    return {"workflow_id": wf, "request_key": key, "input": {"site": site}, **arguments}


async def test_a_published_workflow_is_started_and_found(served, signed_in, publish) -> None:
    token = await signed_in()
    wf, version = await published(served, token, publish)
    started = await told_ok(served, token, "start_run", **asked(wf))
    assert (started["status"], started["mode"], started["version_id"]) == ("queued", "live", version)
    listed = await told_ok(served, token, "list_runs", workflow_id=wf)
    assert [run["id"] for run in listed] == [started["id"]]
    assert await told_ok(served, token, "list_runs", status="waiting") == listed
    assert await told_ok(served, token, "list_runs", status="succeeded") == []
    found = await told_ok(served, token, "get_run", run_id=started["id"])
    assert set(found) == {"run", "steps"}
    assert (found["run"]["id"], found["run"]["status"]) == (started["id"], "queued")
    assert [step["step_id"] for step in found["steps"]["steps"]] == [node["id"] for node in GRAPH["nodes"]]
    attempts = await told_ok(served, token, "get_step_attempts", run_id=started["id"], step_id=STEP, iteration="0")
    assert attempts == {"items": []}


async def test_a_run_too_large_to_return_comes_without_its_steps_previews(
    served, signed_in, publish, monkeypatch
) -> None:
    token = await signed_in()
    wf, _ = await published(served, token, publish)
    run_id = (await told_ok(served, token, "start_run", **asked(wf)))["id"]
    whole = await told_ok(served, token, "get_run", run_id=run_id)
    assert "more" not in whole
    previewed(monkeypatch, 10)
    small = await told_ok(served, token, "get_run", run_id=run_id)
    assert "more" not in small
    assert [step["final"] for step in small["steps"]["steps"]] == [final(10)] * len(GRAPH["nodes"])
    previewed(monkeypatch, MAX_RESULT // 8)
    reduced = await told_ok(served, token, "get_run", run_id=run_id)
    assert reduced["run"] == whole["run"]
    assert "get_step_attempts" in reduced["more"]
    kept = {name: value for name, value in final(0).items() if name not in ("input", "output", "effect")}
    assert reduced["steps"] == {
        **whole["steps"],
        "steps": [{**step, "final": kept} for step in whole["steps"]["steps"]],
    }


async def test_a_steps_iteration_is_asked_of_the_route(served, signed_in, monkeypatch) -> None:
    asked_, token = [], await signed_in()

    async def answers(self: Api, *path: Any, **kw: Any) -> httpx.Response:
        asked_.append((path[-1], kw))
        return httpx.Response(200, json={"items": []})

    monkeypatch.setattr(Api, "get", answers)
    step = {"run_id": str(uuid.uuid4()), "step_id": STEP}
    await told_ok(served, token, "get_step_attempts", **step, iteration="each:0/inner:2")
    await told_ok(served, token, "get_step_attempts", **step)
    assert asked_ == [
        ("attempts", {"params": {"iteration": "each:0/inner:2"}}),
        ("attempts", {"params": {"iteration": ""}}),
    ]


def test_an_iterations_key_is_described_as_the_engine_writes_it() -> None:
    described = TOOLS["get_step_attempts"].schema["properties"]["iteration"]["description"]
    for scope in ((("each", 0),), (("each", 0), ("inner", 2))):
        assert f"`{iteration_key(scope)}`" in described


async def test_the_same_key_starts_one_run(served, signed_in, publish, owner_sessionmaker) -> None:
    token = await signed_in()
    wf, _ = await published(served, token, publish)
    first = await told_ok(served, token, "start_run", **asked(wf))
    again = await told_ok(served, token, "start_run", **asked(wf))
    assert again["id"] == first["id"]
    await saved(served, token, wf, 2, MOVED)
    await publish(wf, 3)
    after = await told_ok(served, token, "start_run", **asked(wf))
    assert after["id"] == first["id"]
    failed, body = await call(served, token, "start_run", **asked(wf, site="Lab"))
    assert (failed, body["error"]) == (True, "idempotency_conflict")
    assert len(await requests(owner_sessionmaker)) == 1


async def test_another_version_published_since_is_refused(served, signed_in, publish, owner_sessionmaker) -> None:
    token = await signed_in()
    wf, earlier = await published(served, token, publish)
    await saved(served, token, wf, 2, MOVED)
    later = await publish(wf, 3)
    failed, body = await call(served, token, "start_run", **asked(wf, expected_version_id=earlier))
    assert (failed, body["error"], body["active_version_id"]) == (True, "version_changed", later)
    assert await requests(owner_sessionmaker) == []
    started = await told_ok(served, token, "start_run", **asked(wf, expected_version_id=later))
    assert started["version_id"] == later


async def test_a_workflow_never_published_cant_be_started(served, signed_in, owner_sessionmaker) -> None:
    token = await signed_in()
    wf = (await created(served, token))["id"]
    failed, body = await call(served, token, "start_run", workflow_id=wf, request_key="a")
    assert (failed, body["error"]) == (True, "not_active")
    assert await requests(owner_sessionmaker) == []


async def test_input_outside_the_workflows_schema_is_refused_with_why(
    served, signed_in, publish, owner_sessionmaker
) -> None:
    token = await signed_in()
    wf, _ = await published(served, token, publish)
    failed, body = await call(served, token, "start_run", **asked(wf, site=5))
    assert (failed, body["error"]) == (True, "input_invalid")
    assert body["messages"]
    assert await requests(owner_sessionmaker) == []


async def test_a_queued_run_is_cancelled_and_an_ended_one_is_told(served, signed_in, publish) -> None:
    token = await signed_in()
    wf, _ = await published(served, token, publish)
    started = await told_ok(served, token, "start_run", **asked(wf))
    cancelled = await told_ok(served, token, "cancel_run", run_id=started["id"])
    assert (cancelled["cancel"], cancelled["request"]["id"]) == ("cancelled", started["id"])
    failed, body = await call(served, token, "cancel_run", run_id=started["id"])
    assert (failed, body["error"]) == (True, "run_ended")


async def test_a_long_list_says_how_to_get_the_rest(served, signed_in, publish) -> None:
    token = await signed_in()
    wf, _ = await published(served, token, publish)
    started = [(await told_ok(served, token, "start_run", **asked(wf, key)))["id"] for key in ("a", "b", "c")]
    page = await told_ok(served, token, "list_runs", limit=2)
    assert set(page) == {"items", "more"}
    assert page["more"] == MORE
    assert [run["id"] for run in page["items"]] == started[:0:-1]
    last = page["items"][-1]
    rest = await told_ok(served, token, "list_runs", limit=2, before=last["queued_at"], before_id=last["id"])
    assert [run["id"] for run in rest] == started[:1]
    failed, body = await call(served, token, "list_runs", before=last["queued_at"])
    assert (failed, body["error"]) == (True, "invalid_cursor")
    failed, body = await call(served, token, "list_runs", before="yesterday", before_id=last["id"])
    assert (failed, body["error"]) == (True, "invalid")


async def test_a_run_started_by_an_agent_says_with_what(served, signed_in, publish) -> None:
    token = await signed_in()
    wf, _ = await published(served, token, publish)
    started = await told_ok(served, token, "start_run", **asked(wf))
    found = await told_ok(served, token, "get_run", run_id=started["id"])
    assert found["run"]["started_with"] == "Test agent"
    [listed] = await told_ok(served, token, "list_runs")
    assert listed["started_with"] == "Test agent"


async def test_a_grant_without_run_reads_runs_but_starts_and_cancels_none(
    served, signed_in, owner_sessionmaker
) -> None:
    token = await signed_in("read", "draft")
    assert await told_ok(served, token, "list_runs") == []
    for name, arguments in (
        ("start_run", {"workflow_id": str(uuid.uuid4()), "request_key": "a"}),
        ("cancel_run", {"run_id": str(uuid.uuid4())}),
    ):
        answered = await post(served, token, modern("tools/call", name=name, arguments=arguments))
        assert (answered.status_code, answered.json()) == (403, {"error": "insufficient_scope"}), name
    assert await requests(owner_sessionmaker) == []


async def test_a_person_made_a_viewer_after_consent_starts_and_cancels_nothing(
    served, signed_in, publish, person, owner_sessionmaker, api_settings
) -> None:
    """Consent never grants a viewer `run`, so a viewer's agent holds it only when the role changed afterwards."""
    token = await signed_in()
    wf, _ = await published(served, token, publish)
    queued = await told_ok(served, token, "start_run", **asked(wf))
    owner, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "owner")
    async with owner:
        url = f"/api/v1/t/{person.tenant}/members/{person.user.id}"
        demoted = await owner.patch(url, json={"role": "viewer"})
    assert demoted.status_code == 200, demoted.text
    whoami = await told_ok(served, token, "whoami")
    assert (whoami["role"], whoami["scopes"]) == ("viewer", ["read", "draft", "run"])
    refusal = {"error": "forbidden", "message": "The person who approved this connection isn't allowed to do this."}
    assert await call(served, token, "start_run", **asked(wf, "b")) == (True, refusal)
    assert await call(served, token, "cancel_run", run_id=queued["id"]) == (True, refusal)
    assert [tuple(row) for row in await requests(owner_sessionmaker, "id::text, status")] == [(queued["id"], "queued")]


async def test_another_tenants_run_is_not_found(served, signed_in, owner_sessionmaker, api_settings) -> None:
    stranger, other = await session_client(served, owner_sessionmaker, api_settings, "owner")
    async with stranger:
        base = f"/api/v1/t/{other}"
        theirs = await stranger.post(f"{base}/workflows", json={"name": "Theirs", "draft": GRAPH})
        assert theirs.status_code == 201, theirs.text
        wf = f"{base}/workflows/{theirs.json()['id']}"
        published_ = await stranger.post(f"{wf}/publish", headers={"If-Match": '"1"'})
        assert published_.status_code == 201, published_.text
        run = await stranger.post(f"{wf}/runs", headers={"Idempotency-Key": "k"}, json={"input": {"site": "HQ"}})
        assert run.status_code == 202, run.text
    token = await signed_in()
    run_id = run.json()["id"]
    for name, arguments in (("get_run", {}), ("get_step_attempts", {"step_id": STEP}), ("cancel_run", {})):
        failed, body = await call(served, token, name, run_id=run_id, **arguments)
        assert (failed, body["error"]) == (True, "not_found"), name
    assert await told_ok(served, token, "list_runs") == []
    assert [row.status for row in await requests(owner_sessionmaker, "status")] == ["queued"]


async def test_no_tool_reruns_imports_or_sends_a_csv(served, signed_in, publish, monkeypatch) -> None:
    token = await signed_in()
    wf, _ = await published(served, token, publish)
    post_, sent = Api.post, []

    async def recorded(self: Api, *path: Any, **kw: Any) -> Any:
        sent.append((path, kw.get("json") or {}))
        return await post_(self, *path, **kw)

    monkeypatch.setattr(Api, "post", recorded)
    run = (await told_ok(served, token, "start_run", **asked(wf)))["id"]
    await told_ok(served, token, "list_runs")
    await told_ok(served, token, "get_run", run_id=run)
    await told_ok(served, token, "get_step_attempts", run_id=run, step_id=STEP)
    await told_ok(served, token, "cancel_run", run_id=run)
    assert [path[-1] for path, _ in sent] == ["runs", "cancel"]
    for path, body in sent:
        assert str(path[-1]) not in ("rerun", "import")
        assert not {"csv", "names"} & set(body)


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("list_runs", {"limit": 0}),
        ("list_runs", {"limit": 51}),
        ("list_runs", {"status": "queued"}),
        ("list_runs", {"mode": "live"}),
        ("start_run", {"workflow_id": str(uuid.uuid4())}),
        ("start_run", {"workflow_id": str(uuid.uuid4()), "request_key": "a\n"}),
        ("start_run", {"workflow_id": str(uuid.uuid4()), "request_key": "a", "mode": "simulate"}),
        ("start_run", {"workflow_id": str(uuid.uuid4()), "request_key": "a", "csv": {}}),
    ],
)
async def test_arguments_outside_the_schema_are_refused_before_any_call(
    served, signed_in, monkeypatch, name, arguments
) -> None:
    token = await signed_in()

    async def refused(self: Api, *path: Any, **kw: Any) -> Any:
        raise AssertionError("nothing is sent")

    monkeypatch.setattr(Api, "get", refused)
    monkeypatch.setattr(Api, "post", refused)
    failed, body = await call(served, token, name, **arguments)
    assert (failed, body["error"]) == (True, "invalid_arguments")


def test_the_statuses_to_filter_by_are_the_routes() -> None:
    assert TOOLS["list_runs"].schema["properties"]["status"]["enum"] == list(get_args(ListedStatus))


def test_only_reading_tools_say_they_only_read() -> None:
    assert {name: (TOOLS[name].scopes, TOOLS[name].read_only) for name in NAMES} == {
        "list_runs": (("read",), True),
        "get_run": (("read",), True),
        "get_step_attempts": (("read",), True),
        "start_run": (("read", "run"), False),
        "cancel_run": (("read", "run"), False),
    }
