# SPDX-License-Identifier: Apache-2.0
"""The tools for the step-type catalogue, connections and pickers: each answers what its route answers, the catalogue
as a searchable summary, and a connection never with its secret."""

import json
import secrets
import uuid
from typing import Any

import httpx
import pytest

from dewpoint.apps.api.mcp import catalogue
from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.plugin_loader import sync_installed
from dewpoint.core.http import agent_principal
from dewpoint.engine.graph.model import TYPE_REF_PATTERN
from dewpoint.plugins.flow import PLUGIN as FLOW
from dewpoint.plugins.http import PLUGIN as HTTP
from tests.apps.api.helpers import member_client
from tests.apps.api.mcp.helpers import LEGACY, call, legacy, modern, post, told
from tests.support.plugins.testkit import TESTKIT

SUMMARY = {"ref", "title", "description", "kind", "side_effect", "credentials"}


@pytest.fixture(autouse=True)
async def synced(admin_sessionmaker) -> None:
    async with admin_sessionmaker() as s, s.begin():
        await sync_installed(s, [FLOW, TESTKIT, HTTP])


async def test_step_types_are_searched_and_summarised(served, signed_in) -> None:
    token = await signed_in()
    failed, everything = await call(served, token, "list_step_types")
    assert not failed
    refs = [entry["ref"] for entry in everything]
    assert refs == sorted(refs)
    _, found = await call(served, token, "list_step_types", query="TransForm")
    [transform] = [entry for entry in found if entry["ref"] == "flow.transform@1"]
    assert set(transform) == SUMMARY
    # the query is looked for in the ref, the title and the description, each on its own
    for part in ("ref", "title", "description"):
        _, by_part = await call(served, token, "list_step_types", query=transform[part][:100].swapcase())
        assert "flow.transform@1" in [entry["ref"] for entry in by_part], part
    assert await call(served, token, "list_step_types", query="no such thing") == (False, [])
    _, actions = await call(served, token, "list_step_types", kind="action")
    assert actions
    assert {entry["kind"] for entry in actions} == {"action"}
    assert len(actions) < len(everything)


async def test_a_long_catalogue_is_cut_with_a_way_to_narrow_it(served, signed_in, monkeypatch) -> None:
    monkeypatch.setattr(catalogue, "MAX_STEP_TYPES", 2)
    failed, body = await call(served, await signed_in(), "list_step_types")
    assert not failed
    assert set(body) == {"items", "more"}
    assert len(body["items"]) == 2
    assert body["more"] == "Narrow it with `query` or `kind`."


async def test_one_step_type_has_its_schema_ports_and_side_effect(served, signed_in) -> None:
    token = await signed_in()
    failed, entry = await call(served, token, "get_step_type", ref="flow.transform@1")
    assert not failed
    assert entry["ref"] == "flow.transform@1"
    assert {"config_schema", "ports", "side_effect"} <= set(entry)
    assert "more" not in entry
    assert await call(served, token, "get_step_type", ref="flow.nothing@1") == (
        True,
        {"error": "unknown_step_type", "message": "No step type has this ref. Find one with list_step_types."},
    )


def compact(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def at(value: Any, pointer: str) -> Any:
    for token in pointer.split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        value = value[int(token)] if isinstance(value, list) else value[token]
    return value


def cuts(value: Any) -> list[str]:
    if isinstance(value, dict):
        if set(value) == {"$cut"}:
            return [value["$cut"]]
        return [found for child in value.values() for found in cuts(child)]
    return [found for child in value for found in cuts(child)] if isinstance(value, list) else []


def big_schema(fields: int = 40, size: int = 2_000) -> dict[str, Any]:
    leaf = {"type": "string", "description": "d" * size}
    nested = {"type": "object", "properties": {"inner": {"anyOf": [leaf, {"type": "null"}]}}}
    return {"type": "object", "properties": {f"field_{n}": nested for n in range(fields)}}


def a_step_type(monkeypatch: pytest.MonkeyPatch, config: Any, output: Any) -> None:
    """Makes `test.big@1`, with these schemas, the whole catalogue."""

    async def entries(api: Api) -> list[dict[str, Any]]:
        return [{"ref": "test.big@1", "title": "Big", "config_schema": config, "output_schema": output}]

    monkeypatch.setattr(catalogue, "_step_types", entries)


def test_a_small_schema_is_unchanged() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    assert catalogue.shortened(schema, "", catalogue.SCHEMA_BUDGET) == schema


def test_a_schema_over_the_budget_is_cut_where_it_can_be_read_from() -> None:
    schema = big_schema()
    short = catalogue.shortened(schema, "", 40_000)
    assert compact(short) <= 40_000
    found = cuts(short)
    assert found
    assert all(isinstance(at(schema, pointer), dict | list) for pointer in found)
    # the greatest depth that fits: the leaves are cut, not the fields around them
    assert "/properties/field_0/properties/inner/anyOf/0" in found
    # a subtree's own cuts are still named from the schema's root
    below = catalogue.shortened(schema["properties"]["field_0"], "/properties/field_0", 100)
    assert cuts(below) == ["/properties/field_0/properties/inner"]


def test_a_schema_too_wide_to_fit_is_cut_to_its_first_level() -> None:
    schema = {"a": {"b": 1}, **{f"k{n}": "x" * 100 for n in range(20)}}
    short = catalogue.shortened(schema, "", 100)
    assert short == {**schema, "a": {"$cut": "/a"}}


def test_an_empty_object_or_array_below_the_cut_is_kept() -> None:
    schema = {"a": {}, "b": [], "c": {"d": "x" * 500}}
    assert catalogue.shortened(schema, "", 100) == {"a": {}, "b": [], "c": {"$cut": "/c"}}


def test_a_cut_pointer_is_escaped() -> None:
    schema = {"properties": {"a/b~c": {"description": "d" * 500}}}
    short = catalogue.shortened(schema, "", 100)
    assert short == {"properties": {"a/b~c": {"$cut": "/properties/a~1b~0c"}}}


async def test_a_cut_part_is_read_with_part_and_path(served, signed_in, monkeypatch) -> None:
    config = big_schema()
    config["properties"]["a/b~c"] = {"type": "object", "properties": {"z": {"description": "d" * 50_000}}}
    a_step_type(monkeypatch, config, {"type": "object"})
    token = await signed_in()
    failed, entry = await call(served, token, "get_step_type", ref="test.big@1")
    assert not failed
    assert entry["more"] == (
        "A part marked $cut was left out. Read it with get_step_type, `part` set to config_schema or output_schema "
        "and `path` set to the $cut value."
    )
    assert entry["output_schema"] == {"type": "object"}
    assert compact(entry["config_schema"]) <= catalogue.SCHEMA_BUDGET
    for pointer in (cuts(entry["config_schema"])[0], "/properties/a~1b~0c"):
        failed, part = await call(served, token, "get_step_type", ref="test.big@1", part="config_schema", path=pointer)
        assert not failed
        assert (part["ref"], part["part"], part["path"]) == ("test.big@1", "config_schema", pointer)
        if "more" not in part:
            assert part["schema"] == at(config, pointer)
    # the part that holds one huge string can't be cut below its first level: it comes whole
    failed, whole = await call(
        served, token, "get_step_type", ref="test.big@1", part="config_schema",
        path="/properties/a~1b~0c/properties/z",
    )  # fmt: skip
    assert whole["schema"] == {"description": "d" * 50_000}
    assert "more" not in whole
    # a part that is itself cut names each left-out place from the schema's root, not from the part
    failed, part = await call(
        served, token, "get_step_type", ref="test.big@1", part="config_schema", path="/properties"
    )
    assert not failed
    assert cuts(part["schema"]) == [
        *(f"/properties/field_{n}/properties/inner" for n in range(40)),
        "/properties/a~1b~0c/properties/z",
    ]
    assert part["more"] == entry["more"]
    failed, root = await call(served, token, "get_step_type", ref="test.big@1", part="config_schema")
    assert (root["path"], root["schema"], "more" in root) == ("", entry["config_schema"], True)


@pytest.mark.parametrize(
    "path", ["/nothing", "/properties/a/type/x", "/required/1", "/required/01", "/required/-1", "/required/x"]
)
async def test_an_unknown_path_is_told(served, signed_in, monkeypatch, path) -> None:
    a_step_type(monkeypatch, {"properties": {"a": {"type": "string"}}, "required": ["a"]}, {})
    token = await signed_in()
    arguments = {"ref": "test.big@1", "part": "config_schema"}
    assert await call(served, token, "get_step_type", **arguments, path="/required/0") == (
        False,
        {**arguments, "path": "/required/0", "schema": "a"},
    )
    assert await call(served, token, "get_step_type", **arguments, path=path) == (
        True,
        {"error": "unknown_path", "message": "This step type's schema has nothing at that path."},
    )


@pytest.mark.parametrize("arguments", [{"path": "/a"}, {"part": "ports"}, {"part": "config_schema", "path": "a"}])
async def test_a_part_or_path_outside_the_schema_is_refused(served, signed_in, arguments) -> None:
    failed, body = await call(served, await signed_in(), "get_step_type", ref="flow.transform@1", **arguments)
    assert (failed, body["error"]) == (True, "invalid_arguments")


async def test_a_huge_step_type_still_answers(served, signed_in, monkeypatch) -> None:
    config = big_schema(fields=700, size=1_000)
    assert compact(config) > 700_000
    a_step_type(monkeypatch, config, config)
    failed, entry = await call(served, await signed_in(), "get_step_type", ref="test.big@1")
    assert not failed
    assert "more" in entry


@pytest.mark.parametrize("ref", ["a/b", "..", "x%2Fy", ""])
@pytest.mark.parametrize("name,more", [("get_step_type", {}), ("list_options", {"field": "site_id"})])
async def test_a_ref_that_isnt_one_is_refused_before_any_call(served, signed_in, monkeypatch, name, more, ref) -> None:
    async def never(self: Api, *path: Any, **kw: Any) -> httpx.Response:
        raise AssertionError("the API was called")

    token = await signed_in()
    monkeypatch.setattr(Api, "get", never)
    monkeypatch.setattr(Api, "post", never)
    failed, body = await call(served, token, name, ref=ref, **more)
    assert (failed, body["error"]) == (True, "invalid_arguments")


def test_a_ref_is_the_engines() -> None:
    for name in ("get_step_type", "list_options"):
        [tool] = [tool for tool in catalogue.TOOLS if tool.name == name]
        assert tool.schema["properties"]["ref"]["pattern"] == TYPE_REF_PATTERN


async def test_connections_are_listed_without_their_secret(
    served, signed_in, person, owner_sessionmaker, api_settings
) -> None:
    planted = secrets.token_urlsafe(24)
    admin, _ = await member_client(served, owner_sessionmaker, api_settings, person.tenant, "admin")
    body = {
        "type": "http",
        "name": "Keyed API",
        "config": {"base_url": "https://api.one.test", "auth_header": "X-API-Key"},
        "secret": {"auth_value": planted},
    }
    async with admin:
        created = await admin.post(f"/api/v1/t/{person.tenant}/connections", json=body)
    assert created.status_code == 201, created.status_code
    answer = await post(served, await signed_in("read"), modern("tools/call", name="list_connections", arguments={}))
    assert planted not in answer.text
    failed, [entry] = told(answer)
    assert not failed
    assert (entry["name"], entry["type"], entry["secret_set"]) == ("Keyed API", "http", True)


async def test_connections_need_read_and_options_need_draft(served, signed_in) -> None:
    """Every grant carries `read`, so a grant of `read` alone lists connections and is refused their options."""
    token = await signed_in("read")
    assert await call(served, token, "list_connections") == (False, [])
    request = modern("tools/call", name="list_options", arguments={"ref": "flow.transform@1", "field": "nope"})
    answer = await post(served, token, request)
    assert (answer.status_code, answer.json()) == (403, {"error": "insufficient_scope"})


async def test_options_for_a_field_that_has_none_is_told(served, signed_in) -> None:
    failed, body = await call(served, await signed_in(), "list_options", ref="flow.transform@1", field="nope")
    assert (failed, body["error"]) == (True, "not_an_options_field")


@pytest.mark.parametrize("given", [{}, {"connection_id": str(uuid.uuid4()), "query": "hq"}])
async def test_options_are_asked_of_the_tenants_route(served, signed_in, person, monkeypatch, given) -> None:
    asked = []

    async def answers(self: Api, *path: Any, **kw: Any) -> httpx.Response:
        asked.append((path, kw))
        return httpx.Response(200, json={"options": [{"value": "a", "label": "HQ"}]})

    token = await signed_in("read", "draft")
    monkeypatch.setattr(Api, "post", answers)
    assert await call(served, token, "list_options", ref="testkit.pick@1", field="site_id", **given) == (
        False,
        {"options": [{"value": "a", "label": "HQ"}]},
    )
    assert asked == [
        (
            ("api", "v1", "t", person.tenant, "node-types", "testkit.pick@1", "options"),
            {"json": {"field": "site_id", "connection_id": None, "query": "", **given}},
        )
    ]


@pytest.mark.parametrize("revision", [modern, legacy])
async def test_whoami_is_unchanged(served, signed_in, person, revision) -> None:
    token = await signed_in("read", "draft")
    if revision is legacy:
        start = await post(served, token, legacy("initialize", protocolVersion=LEGACY, capabilities={},
                                                 clientInfo={"name": "test", "version": "1"}))  # fmt: skip
        assert start.status_code == 200, start.text
    assert told(await post(served, token, revision("tools/call", name="whoami", arguments={}))) == (
        False,
        {
            "email": person.user.email,
            "tenant_id": str(person.tenant),
            "role": "editor",
            "scopes": ["read", "draft"],
            "client": "Test agent",
        },
    )
    assert agent_principal.get() is None
