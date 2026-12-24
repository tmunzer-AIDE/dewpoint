# SPDX-License-Identifier: Apache-2.0
"""What every tool shares: its arguments are checked against its schema before it runs, a route's refusal is told as
a tool error, a long list is cut and a result too large is refused."""

import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.api.mcp.tool import ToolError, answer, cut, retry_key, tenant
from dewpoint.apps.api.mcp.tools import TOOLS
from tests.apps.api.helpers import as_agent
from tests.apps.api.mcp.helpers import a_tool, call, modern, told
from tests.apps.api.test_agent_principal import bare

SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string", "format": "uuid"}, "n": {"type": "integer", "minimum": 1}},
    "required": ["id"],
    "additionalProperties": False,
}
AN_ID = str(uuid.uuid4())


@pytest.mark.parametrize(
    "arguments,path",
    [({}, ""), ({"id": "x"}, "/id"), ({"id": AN_ID, "n": 0}, "/n"), ({"id": AN_ID, "tenant_id": AN_ID}, "")],
)
async def test_an_argument_outside_the_schema_is_a_tool_error_and_the_tool_doesnt_run(
    served, signed_in, monkeypatch, arguments, path
) -> None:
    ran = []

    async def probe(api: Api, given: dict[str, Any]) -> object:
        ran.append(given)
        return {}

    a_tool(monkeypatch, probe, schema=SCHEMA)
    failed, body = await call(served, await signed_in(), "probe", **arguments)
    assert (failed, body["error"]) == (True, "invalid_arguments")
    assert body["message"]
    assert [problem["path"] for problem in body["problems"]] == [path]
    assert all(problem["message"] for problem in body["problems"])
    assert ran == []


async def test_a_uuid_argument_reaches_the_tool_as_a_uuid(served, signed_in, monkeypatch) -> None:
    seen = []

    async def probe(api: Api, given: dict[str, Any]) -> object:
        seen.append((type(given["id"]), str(given["id"]), given["n"]))
        return {}

    a_tool(monkeypatch, probe, schema=SCHEMA)
    assert await call(served, await signed_in(), "probe", id=AN_ID, n=2) == (False, {})
    assert seen == [(uuid.UUID, AN_ID, 2)]


@pytest.mark.parametrize(
    "status,body,code,message,details",
    [
        (403, {"error": "forbidden", "reason": "not_for_agents"}, "not_for_agents",
         "An agent can't do this: a person does it in Dewpoint.", {"reason": "not_for_agents"}),
        (403, {"error": "forbidden", "reason": "scope", "scopes": ["draft", "run"]}, "scope",
         "This connection wasn't given the scope this needs: draft, run",
         {"reason": "scope", "scopes": ["draft", "run"]}),
        (403, {"error": "forbidden"}, "forbidden",
         "The person who approved this connection isn't allowed to do this.", {}),
        (401, {"error": "unauthenticated"}, "unauthenticated", "This connection has ended. Connect again.", {}),
        (404, {"error": "not_found"}, "not_found", "Not found in this tenant.", {}),
        (404, {"error": "no_draft"}, "no_draft", "Not found in this tenant.", {}),
        (409, {"error": "draft_conflict", "draft_revision": 7}, "draft_conflict",
         "The draft changed since it was read. Read it again, then save over revision 7", {"draft_revision": 7}),
        (409, {"error": "idempotency_conflict"}, "idempotency_conflict",
         "This request_key was already used for a different request. Use a new one.", {}),
        (422, {"error": "invalid", "fields": ["name"]}, "invalid", "Dewpoint refused this.", {"fields": ["name"]}),
        (409, {"error": "not_published"}, "not_published", "Dewpoint refused this.", {}),
        (410, {"error": "expired"}, "expired", "Dewpoint refused this.", {}),
        (428, {"error": "confirm_required", "names": ["a"]}, "confirm_required", "Dewpoint refused this.",
         {"names": ["a"]}),
        (429, {"error": "rate_limited"}, "rate_limited", "Dewpoint refused this.", {}),
        (413, {"error": "too_large"}, "too_large", "Dewpoint refused this.", {}),
    ],
)  # fmt: skip
def test_a_routes_refusal_is_told_with_its_code_and_details(status, body, code, message, details) -> None:
    with pytest.raises(ToolError) as refused:
        answer(httpx.Response(status, json=body))
    assert (refused.value.code, refused.value.message, refused.value.details) == (code, message, details)


@pytest.mark.parametrize(
    "status,body",
    [
        (400, {"json": {"x": 1}}),
        (400, {"json": ["x"]}),
        (400, {"json": {"error": 7, "x": 1}}),
        (404, {"text": "<html>Not Found</html>"}),
        (413, {}),
    ],
)
def test_a_refusal_that_names_no_code_is_told_as_one(status, body) -> None:
    with pytest.raises(ToolError) as refused:
        answer(httpx.Response(status, **body))
    assert (refused.value.code, refused.value.message, refused.value.details) == (
        "refused",
        "Dewpoint refused this.",
        {},
    )


UNANSWERED = (
    "Dewpoint, or the system behind a connection, failed to answer. Trying again may work; if it keeps failing, "
    "tell the person."
)


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_gateway_failure_is_told_with_its_code_alone(status) -> None:
    with pytest.raises(ToolError) as refused:
        answer(httpx.Response(status, json={"error": "plugin_call_timeout", "trace": "x"}))
    assert (refused.value.code, refused.value.message, refused.value.details) == ("plugin_call_timeout", UNANSWERED, {})


@pytest.mark.parametrize(
    "status,body",
    [
        (500, {"json": {"error": "internal_error", "trace": "x"}}),
        (501, {"json": {"error": "plugin_call_timeout"}}),
        (502, {"json": {"error": "Some Free Text!"}}),
        (502, {"json": {"error": "a" * 65}}),
        (502, {"json": {"error": "trailing_newline\n"}}),
        (502, {"json": {"error": 7}}),
        (502, {"json": ["plugin_call_timeout"]}),
        (503, {"text": "<html>Service Unavailable</html>"}),
        (504, {}),
    ],
)
def test_any_other_failure_says_nothing_of_its_body(status, body) -> None:
    with pytest.raises(ToolError) as refused:
        answer(httpx.Response(status, **body))
    assert (refused.value.code, refused.value.message, refused.value.details) == (
        "unavailable",
        "Dewpoint failed to answer; try again later.",
        {},
    )


def test_a_success_is_its_json() -> None:
    assert answer(httpx.Response(200, json=[{"a": 1}])) == [{"a": 1}]
    assert answer(httpx.Response(201, json={"id": "x"})) == {"id": "x"}
    assert answer(httpx.Response(204)) == {}


async def test_a_tool_errors_details_reach_the_agent(served, signed_in, monkeypatch) -> None:
    async def probe(api: Api, given: dict[str, Any]) -> object:
        raise ToolError("invalid", "Dewpoint refused this.", {"diagnostics": [{"code": "c"}]})

    a_tool(monkeypatch, probe)
    assert await call(served, await signed_in(), "probe") == (
        True,
        {"error": "invalid", "message": "Dewpoint refused this.", "diagnostics": [{"code": "c"}]},
    )


async def test_the_tools_code_and_sentence_win_over_its_details(served, signed_in, monkeypatch) -> None:
    async def probe(api: Api, given: dict[str, Any]) -> object:
        raise ToolError("invalid", "Dewpoint refused this.", {"error": "other", "message": "another", "n": 1})

    a_tool(monkeypatch, probe)
    assert await call(served, await signed_in(), "probe") == (
        True,
        {"error": "invalid", "message": "Dewpoint refused this.", "n": 1},
    )


def test_a_routes_own_message_is_kept_as_detail() -> None:
    with pytest.raises(ToolError) as refused:
        answer(httpx.Response(422, json={"error": "invalid", "message": "the route's words"}))
    assert (refused.value.message, refused.value.details) == (
        "Dewpoint refused this.",
        {"detail": "the route's words"},
    )


async def test_a_problem_quoting_a_huge_value_is_cut(served, signed_in, monkeypatch) -> None:
    async def probe(api: Api, given: dict[str, Any]) -> object:
        return {}

    a_tool(monkeypatch, probe, schema=SCHEMA)
    failed, body = await call(served, await signed_in(), "probe", id=AN_ID, n="x" * 300_000)
    assert (failed, body["error"]) == (True, "invalid_arguments")
    [problem] = body["problems"]
    assert len(problem["message"]) == 500
    assert problem["message"].endswith("…")


async def test_a_result_over_the_cap_is_refused(served, signed_in, monkeypatch) -> None:
    async def probe(api: Api, given: dict[str, Any]) -> object:
        return "x" * given["size"]

    async def refuses(api: Api, given: dict[str, Any]) -> object:
        raise ToolError("invalid", "Dewpoint refused this.", {"said": "x" * 200_001})

    too_large = {
        "error": "too_large",
        "message": "The answer is too large to return. Ask for less: one step, one run, or a smaller list.",
    }
    token = await signed_in()
    a_tool(monkeypatch, probe)
    assert await call(served, token, "probe", size=200_001) == (True, too_large)
    assert await call(served, token, "probe", size=1000) == (False, "x" * 1000)
    a_tool(monkeypatch, refuses)
    assert await call(served, token, "probe") == (True, too_large)


def test_cut() -> None:
    assert cut([1, 2, 3], 3, "m") == [1, 2, 3]
    assert cut([1, 2, 3], 2, "m") == {"items": [1, 2], "more": "m"}


def test_a_retry_key_names_the_grant(person) -> None:
    with as_agent(person.user, person.tenant, ("run",)) as principal:
        assert retry_key("a") == {"Idempotency-Key": f"mcp:{principal.grant_id}:a"}
        assert tenant() == person.tenant


@pytest.mark.parametrize("asks", [tenant, lambda: retry_key("a")])
def test_outside_a_call_there_is_no_grant(asks) -> None:
    with pytest.raises(RuntimeError):
        asks()


@pytest.mark.parametrize("name", list(TOOLS))
def test_every_tool_declares_a_closed_described_schema(name) -> None:
    schema = TOOLS[name].schema
    Draft202012Validator.check_schema(schema)
    assert schema["additionalProperties"] is False
    assert all(prop.get("description") for prop in schema.get("properties", {}).values())


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e400"])
async def test_a_number_that_isnt_finite_is_refused_wherever_it_is(served, signed_in, monkeypatch, literal) -> None:
    ran = []

    async def probe(api: Api, given: dict[str, Any]) -> object:
        ran.append(given)
        return {}

    a_tool(monkeypatch, probe)
    headers, message = modern("tools/call", name="probe", arguments={"draft": {"nodes": [1.5, {"x": "#"}]}})
    body = json.dumps(message).replace('"#"', literal).encode()
    async with bare(served) as c:
        token = await signed_in()
        headers |= {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}"}  # fmt: skip
        answered = await c.post("/mcp", content=body, headers=headers)
    assert told(answered) == (True, {
        "error": "invalid_arguments",
        "message": "The arguments don't match the tool's schema.",
        "problems": [{"path": "/draft/nodes/1/x", "message": "A number must be finite."}],
    })  # fmt: skip
    assert ran == []


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_gateway_refusal_keeps_its_messages_and_nothing_else(status) -> None:
    body = {"error": "no_current_build", "messages": ["a", "b"], "trace": "x"}
    with pytest.raises(ToolError) as refused:
        answer(httpx.Response(status, json=body))
    assert (refused.value.code, refused.value.details) == ("no_current_build", {"messages": ["a", "b"]})


def test_a_gateway_refusals_messages_are_few_and_short() -> None:
    body = {"error": "no_current_build", "messages": ["x" * 600] * 30}
    with pytest.raises(ToolError) as refused:
        answer(httpx.Response(503, json=body))
    messages = refused.value.details["messages"]
    assert (len(messages), {len(m) for m in messages}) == (20, {500})


@pytest.mark.parametrize("messages", ["a", ["a", 7], {"a": "b"}, None, [["a"]]])
def test_messages_that_arent_a_list_of_strings_are_dropped_whole(messages) -> None:
    with pytest.raises(ToolError) as refused:
        answer(httpx.Response(503, json={"error": "no_current_build", "messages": messages}))
    assert (refused.value.code, refused.value.details) == ("no_current_build", {})


def _patterns(schema: object) -> Iterator[str]:
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "pattern" and isinstance(value, str):
                yield value
            else:
                yield from _patterns(value)
    elif isinstance(schema, list):
        for item in schema:
            yield from _patterns(item)


def test_no_published_pattern_needs_lookarounds() -> None:
    """A client may compile these with an engine that has none (RE2, Go, Rust)."""
    found = [pattern for tool in TOOLS.values() for pattern in _patterns(tool.schema)]
    assert found
    assert [pattern for pattern in found if "(?" in pattern] == []


def test_a_retry_key_that_cant_be_a_header_is_refused(person) -> None:
    with as_agent(person.user, person.tenant, ("run",)), pytest.raises(ToolError) as refused:
        retry_key("a\n")
    assert refused.value.code == "invalid_arguments"
    assert refused.value.details["problems"][0]["path"] == "/request_key"
