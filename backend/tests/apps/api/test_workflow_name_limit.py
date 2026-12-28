# SPDX-License-Identifier: Apache-2.0
"""A name in a workflow document has a length limit, told on save; within it, the routes that read a draft answer
about one with very many values under long names: none writes a path for each value."""

import uuid
from typing import Any

import pytest

from dewpoint.engine.graph.model import MAX_NAME
from tests.apps.api.helpers import session_client
from tests.support.graphs import G, nid
from tests.support.registry import sync_test_plugins

TOLD = f"A name can be at most {MAX_NAME} characters long."


@pytest.fixture(autouse=True)
async def synced(admin_sessionmaker) -> None:
    await sync_test_plugins(admin_sessionmaker)


def draft(name: str, values: int) -> dict[str, Any]:
    return G().node("a", "testkit.echo@1", {"value": {name: [0] * values}}).data()


async def test_a_draft_with_a_name_past_the_limit_isnt_saved(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    long = "n" * (MAX_NAME + 1)
    async with c:
        made = await c.post(f"/api/v1/t/{tid}/workflows", json={"name": "W", "draft": draft(long, 1)})
        listed = await c.get(f"/api/v1/t/{tid}/workflows")
    assert made.status_code == 422, made.text
    told = [(d["code"], d["field"], d["message"]) for d in made.json()["diagnostics"]]
    assert told == [("graph.format", "/nodes/0/config/value", TOLD)]
    assert long not in made.text and listed.json() == []


async def test_the_routes_answer_about_many_values_under_names_at_the_limit(
    app, owner_sessionmaker, api_settings
) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    async with c:
        made = await c.post(f"/api/v1/t/{tid}/workflows", json={"name": "W", "draft": draft("n" * MAX_NAME, 100_000)})
        assert made.status_code == 201, made.text
        path = f"/api/v1/t/{tid}/workflows/{uuid.UUID(made.json()['id'])}"
        answers = {
            "validate": await c.post(f"{path}/validate"),
            "export": await c.get(f"{path}/export"),
            "sensitive-values": await c.get(f"{path}/sensitive-values"),
            "scope": await c.get(f"{path}/draft/scope", params={"node": str(nid("a")), "field": "/value"}),
        }
    assert {name: r.status_code for name, r in answers.items()} == dict.fromkeys(answers, 200)
    assert answers["validate"].json()["valid"] is True
    assert answers["sensitive-values"].json()["fields"] == []
