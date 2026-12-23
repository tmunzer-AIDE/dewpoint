# SPDX-License-Identifier: Apache-2.0
"""The flow plugin's node types as `GET /api/v1/node-types` serves them, written as the TypeScript fixture the web
client's tests use (`frontend/src/test/nodeTypes.ts`, by `dewpoint plugins node-types-fixture`): the manifests the
plugin loader prepares, as PostgreSQL keeps them, through the route's own rows and answer model. A manifest that
changes fails a test until the file is written again. No server, settings or database."""

import json
from dataclasses import replace
from typing import Any

from dewpoint.apps.api.routes.node_types import palette
from dewpoint.apps.plugin_loader import prepare
from dewpoint.plugins.flow import PLUGIN

COMMAND = "uv run dewpoint plugins node-types-fixture > ../frontend/src/test/nodeTypes.ts"


def as_stored(value: Any) -> Any:
    """A JSON value as a `jsonb` column gives it back: an object's keys shortest first, then by their bytes. The
    registry keeps manifests in one, and the editor lays a step's fields out in the order its schema lists them."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: (len(k.encode()), k.encode()))
        return {k: as_stored(value[k]) for k in keys}
    if isinstance(value, list):
        return [as_stored(v) for v in value]
    return value


def flow_types() -> list[dict[str, Any]]:
    """The flow plugin's node types, by type and version, as the palette's answer holds them."""
    rows = [replace(row, manifest=as_stored(row.manifest)) for _, rows in prepare([PLUGIN]) for row in rows]
    return palette(sorted(rows, key=lambda row: (row.type, row.version)))


def name_of(node_type: dict[str, Any]) -> str:
    """`flow.run_workflow`, version 1, is `RUN_WORKFLOW`; a later version says so (`RUN_WORKFLOW_2`)."""
    name = str(node_type["type"]).removeprefix("flow.").replace(".", "_").upper()
    return name if node_type["version"] == 1 else f"{name}_{node_type['version']}"


def typescript() -> str:
    types = flow_types()
    out = [
        "// SPDX-License-Identifier: Apache-2.0",
        "// Generated, do not edit: the flow plugin's node types as GET /api/v1/node-types serves them, written by",
        "// backend/src/dewpoint/apps/api/node_types_fixture.py. Write it again from backend/ with",
        f"// `{COMMAND}`.",
        "// Node types no plugin has, made up for tests, are in madeUpTypes.ts.",
        'import type { NodeType } from "../lib/workflows";',
        "",
    ]
    for node_type in types:
        body = json.dumps(node_type, indent=2, ensure_ascii=False, allow_nan=False)
        out += [f"export const {name_of(node_type)}: NodeType = {body};", ""]
    out += ["/** Every one of them, as the palette lists them. */"]
    out += [f"export const FLOW: NodeType[] = [{', '.join(name_of(t) for t in types)}];"]
    return "\n".join(out) + "\n"
