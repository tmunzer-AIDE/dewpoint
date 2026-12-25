# SPDX-License-Identifier: Apache-2.0
"""A draft whose schema is too large written out in full is answered about at once by every route that checks a draft:
the schema is refused before anything reads it, so none of them walks what it writes out."""

import uuid
from typing import Any

import pytest

from tests.apps.api.helpers import session_client
from tests.apps.api.mcp.conftest import person, served, signed_in  # noqa: F401
from tests.apps.api.mcp.helpers import modern, post, told
from tests.apps.api.mcp.test_workflows import created, saved
from tests.engine.test_schema_refs import doubling
from tests.support.graphs import G, nid, ref
from tests.support.registry import sync_test_plugins

LABELS = ["input_schema", "vars_schema"]
LEVELS = 18  # a quarter of a million parts written out: seconds, not minutes, for a reader that walks them
TOO_LARGE = "settings.schema_too_large"


@pytest.fixture(autouse=True)
async def synced(admin_sessionmaker) -> None:
    await sync_test_plugins(admin_sessionmaker)


def draft(label: str) -> dict[str, Any]:
    g = G().node("set", "flow.set_variables@1", {"assignments": {"k": ref("trigger.k")}})
    g.node("read", "flow.transform@1", {"fields": {"a": ref("vars.k"), "b": ref("trigger.k")}}).edge("set", "read")
    plain = {"type": "object", "properties": {"k": {"type": "string", "default": ""}}}
    other = "vars_schema" if label == "input_schema" else "input_schema"
    return {**g.data(), "settings": {label: doubling(LEVELS, "allOf"), other: plain}}


async def drafted(c: Any, tenant_id: uuid.UUID, label: str) -> str:
    made = await c.post(f"/api/v1/t/{tenant_id}/workflows", json={"name": "W", "draft": draft(label)})
    assert made.status_code == 201, made.text
    return f"/api/v1/t/{tenant_id}/workflows/{made.json()['id']}"


@pytest.mark.parametrize("label", LABELS)
async def test_validating_a_draft_with_a_refused_schema_names_it(app, owner_sessionmaker, api_settings, label) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    async with c:
        r = await c.post(f"{await drafted(c, tid, label)}/validate")
    assert r.status_code == 200, r.text
    found = [(d["code"], d["field"]) for d in r.json()["diagnostics"] if d["code"].startswith("settings.")]
    assert (r.json()["valid"], found) == (False, [(TOO_LARGE, f"/settings/{label}")])


@pytest.mark.parametrize("label", LABELS)
async def test_the_other_routes_that_read_such_a_draft_answer(app, owner_sessionmaker, api_settings, label) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    async with c:
        path = await drafted(c, tid, label)
        answers = {
            "export": await c.get(f"{path}/export"),
            "sensitive-values": await c.get(f"{path}/sensitive-values"),
            "scope": await c.get(f"{path}/draft/scope", params={"node": str(nid("read")), "field": "/fields/a"}),
            "samples": await c.get(f"{path}/draft/samples", params={"node": str(nid("read"))}),
            "start-form": await c.get(f"{path}/draft/start-form", params={"revision": 1}),
            "seeds": await c.get(f"{path}/draft/steps/{nid('read')}/seeds", params={"revision": 1}),
        }
    statuses = {name: r.status_code for name, r in answers.items()}
    assert statuses == {
        "export": 200,
        "sensitive-values": 200,
        "scope": 200,
        "samples": 200,
        "start-form": 200,
        "seeds": 422,  # no step of a draft that doesn't validate is run
    }
    assert answers["sensitive-values"].json()["fields"] == []
    refused = answers["seeds"].json()
    assert refused["error"] == "invalid" and TOO_LARGE in [d["code"] for d in refused["diagnostics"]]


@pytest.mark.parametrize("label", LABELS)
async def test_an_agent_reads_and_validates_such_a_draft(served, signed_in, label) -> None:  # noqa: F811
    token = await signed_in()
    workflow = await created(served, token)
    await saved(served, token, workflow["id"], 1, draft(label))
    arguments = {"workflow_id": workflow["id"]}
    failed, read = told(await post(served, token, modern("tools/call", name="get_workflow", arguments=arguments)))
    assert (failed, read["draft_revision"]) == (False, 2)
    failed, checked = told(await post(served, token, modern("tools/call", name="validate_draft", arguments=arguments)))
    assert not failed and TOO_LARGE in [d["code"] for d in checked["diagnostics"]]
