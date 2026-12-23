# SPDX-License-Identifier: Apache-2.0
"""The web client's tests use the flow plugin's node types from `frontend/src/test/nodeTypes.ts`. This holds that file
to what the API serves. A manifest changed: write the file again with
`uv run dewpoint plugins node-types-fixture > ../frontend/src/test/nodeTypes.ts`."""

import json
from pathlib import Path

from typer.testing import CliRunner

from dewpoint.apps.api.node_types_fixture import as_stored, flow_types, typescript
from dewpoint.apps.cli.main import app
from tests.apps.api.helpers import session_client
from tests.support.registry import sync_test_plugins

FIXTURE = Path(__file__).resolve().parents[4] / "frontend" / "src" / "test" / "nodeTypes.ts"


def test_the_web_clients_fixture_is_what_the_generator_writes() -> None:
    assert FIXTURE.read_text() == typescript()


def test_the_command_prints_the_fixture() -> None:
    result = CliRunner().invoke(app, ["plugins", "node-types-fixture"])
    assert result.exit_code == 0
    assert result.output == typescript()


def test_keys_come_back_shortest_first_then_by_their_bytes() -> None:
    stored = as_stored({"items": 1, "collect": {"b": 1, "a": 2}, "é": 3, "zz": [{"y": 1, "x": 2}]})
    assert (
        json.dumps(stored, ensure_ascii=False)
        == '{"zz": [{"x": 2, "y": 1}], "é": 3, "items": 1, "collect": {"a": 2, "b": 1}}'
    )


async def test_the_generator_writes_what_the_api_serves(
    admin_sessionmaker, app, owner_sessionmaker, api_settings
) -> None:
    """Through the database: the same rows, each object's keys in the same order (the editor lays a step's fields out
    in its schema's order)."""
    await sync_test_plugins(admin_sessionmaker)
    c, _ = await session_client(app, owner_sessionmaker, api_settings, "viewer")
    async with c:
        r = await c.get("/api/v1/node-types")
    assert r.status_code == 200, r.text
    served = [t for t in json.loads(r.text) if t["type"].startswith("flow.")]
    assert [json.dumps(t) for t in served] == [json.dumps(t) for t in flow_types()]
