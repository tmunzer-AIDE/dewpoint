# SPDX-License-Identifier: Apache-2.0
"""The tools that say who the agent acts as, which step types there are, which connections the tenant has, and what a
step's picker offers."""

import json
from typing import Any

from sqlalchemy import select

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.api.mcp.tool import Tool, ToolError, answer, arguments_schema, cut, tenant
from dewpoint.core.db import user_scope
from dewpoint.core.http import agent_principal
from dewpoint.core.models.tenancy import Membership
from dewpoint.engine.graph.model import TYPE_REF_PATTERN

MAX_STEP_TYPES = 100
SCHEMA_BUDGET = 40_000  # characters of one schema's compact JSON before parts of it are left out
MAX_CUT_DEPTH = 8
SCHEMAS = ("config_schema", "output_schema")
_MORE = (
    "A part marked $cut was left out. Read it with get_step_type, `part` set to config_schema or output_schema and "
    "`path` set to the $cut value."
)
SUMMARY = ("ref", "title", "description", "kind", "side_effect", "credentials")

_REF = {
    "type": "string",
    "pattern": TYPE_REF_PATTERN,
    "maxLength": 100,
    "description": "A step type's ref, as list_step_types gives it: its name, `@` and its version.",
}


async def _whoami(api: Api, arguments: dict[str, Any]) -> object:
    principal = agent_principal.get()
    if principal is None:
        raise RuntimeError("a tool runs only as an agent")
    async with api.app.state.sessionmaker() as s, s.begin():
        await user_scope(s, principal.user.id)
        query = select(Membership.role).where(
            Membership.tenant_id == principal.tenant_id, Membership.user_id == principal.user.id
        )
        role = (await s.execute(query)).scalar_one_or_none()
    if role is None:
        raise ToolError("not_a_member", "The person who approved this connection is no longer a member of its tenant.")
    return {
        "email": principal.user.email,
        "tenant_id": str(principal.tenant_id),
        "role": role,
        "scopes": list(principal.scopes),
        "client": principal.client,
    }


async def _step_types(api: Api) -> list[dict[str, Any]]:
    return answer(await api.get("api", "v1", "node-types"))  # type: ignore[no-any-return]


async def _list_step_types(api: Api, arguments: dict[str, Any]) -> object:
    query, kind = arguments.get("query", "").casefold(), arguments.get("kind")
    found = [
        {key: entry[key] for key in SUMMARY}
        for entry in await _step_types(api)
        if (kind is None or entry["kind"] == kind)
        and any(query in entry[part].casefold() for part in ("ref", "title", "description"))
    ]
    found.sort(key=lambda entry: entry["ref"])
    return cut(found, MAX_STEP_TYPES, "Narrow it with `query` or `kind`.")


def _cut_below(value: Any, pointer: str, levels: int) -> Any:
    """A copy of `value` keeping `levels` of objects and arrays; each one below them that holds something is named by
    its JSON Pointer."""
    if not isinstance(value, dict | list) or not value:
        return value
    if not levels:
        return {"$cut": pointer}
    if isinstance(value, list):
        return [_cut_below(child, f"{pointer}/{index}", levels - 1) for index, child in enumerate(value)]
    return {
        key: _cut_below(child, f"{pointer}/{key.replace('~', '~0').replace('/', '~1')}", levels - 1)
        for key, child in value.items()
    }


def shortened(value: Any, pointer_prefix: str, budget: int) -> Any:
    """`value` whole when its compact JSON has at most `budget` characters. Otherwise a copy cut at the greatest depth
    that fits, or at its first level when none does; `pointer_prefix` is where `value` is in its schema."""

    def fits(found: Any) -> bool:
        return len(json.dumps(found, ensure_ascii=False, separators=(",", ":"))) <= budget

    if fits(value):
        return value
    for depth in range(MAX_CUT_DEPTH, 0, -1):
        found = _cut_below(value, pointer_prefix, depth)
        if fits(found):
            break
    return found


def _resolve(schema: Any, path: str) -> Any:
    """What the JSON Pointer `path` (RFC 6901) names in `schema`."""
    found = schema
    for token in path.split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(found, dict) and token in found:
            found = found[token]
        elif isinstance(found, list) and token in map(str, range(len(found))):
            found = found[int(token)]
        else:
            raise ToolError("unknown_path", "This step type's schema has nothing at that path.")
    return found


async def _get_step_type(api: Api, arguments: dict[str, Any]) -> object:
    ref, part = arguments["ref"], arguments.get("part")
    entry = next((entry for entry in await _step_types(api) if entry["ref"] == ref), None)
    if entry is None:
        raise ToolError("unknown_step_type", "No step type has this ref. Find one with list_step_types.")
    if part is None:
        short = {name: shortened(entry[name], "", SCHEMA_BUDGET) for name in SCHEMAS}
        cut_any = any(short[name] != entry[name] for name in SCHEMAS)
        return {**entry, **short, **({"more": _MORE} if cut_any else {})}
    path = arguments.get("path", "")
    subtree = _resolve(entry[part], path)
    found = shortened(subtree, path, SCHEMA_BUDGET)
    return {"ref": ref, "part": part, "path": path, "schema": found, **({"more": _MORE} if found != subtree else {})}


async def _list_connections(api: Api, arguments: dict[str, Any]) -> object:
    return answer(await api.get("api", "v1", "t", tenant(), "connections"))


async def _list_options(api: Api, arguments: dict[str, Any]) -> object:
    connection_id = arguments.get("connection_id")
    body = {
        "field": arguments["field"],
        "connection_id": None if connection_id is None else str(connection_id),
        "query": arguments.get("query", ""),
    }
    return answer(await api.post("api", "v1", "t", tenant(), "node-types", arguments["ref"], "options", json=body))


TOOLS: tuple[Tool, ...] = (
    Tool(
        name="whoami",
        description="Who you act as in Dewpoint: the person who approved this connection, the tenant it is for, "
        "their role in it, and the scopes they granted.",
        scopes=(),
        read_only=True,
        schema={"type": "object", "properties": {}, "additionalProperties": False},
        run=_whoami,
    ),
    Tool(
        name="list_step_types",
        description="The step types a workflow can be built from, each with its ref, title, description, kind, side "
        "effect and the connection types it uses. Use it to find the step type for a job, then read it with "
        "get_step_type.",
        scopes=(),
        read_only=True,
        schema=arguments_schema(
            query={
                "type": "string",
                "maxLength": 100,
                "description": "Words to look for in the ref, title or description, in any case.",
            },
            kind={"type": "string", "maxLength": 40, "description": "Only step types of this kind, such as `action`."},
        ),
        run=_list_step_types,
    ),
    Tool(
        name="get_step_type",
        description="One step type: its config and output schemas, ports, side effect, retry and timeout. Read it "
        "before adding a step of this type to a draft. A large schema comes with parts marked $cut: read one with "
        "`part` and `path`.",
        scopes=(),
        read_only=True,
        schema={
            **arguments_schema(
                "ref",
                ref=_REF,
                part={
                    "type": "string",
                    "enum": list(SCHEMAS),
                    "description": "Read only this schema, or a part of it.",
                },
                path={
                    "type": "string",
                    "maxLength": 2000,
                    "pattern": "^(/[^/]*)*$",
                    "description": "Where in the `part` schema to read, as a JSON Pointer: a $cut value.",
                },
            ),
            "dependentRequired": {"path": ["part"]},
        },
        run=_get_step_type,
    ),
    Tool(
        name="list_connections",
        description="The tenant's connections: their ids, names, types and status, never a secret. Use it to choose "
        "the connection a step uses.",
        scopes=("read",),
        read_only=True,
        schema=arguments_schema(),
        run=_list_connections,
    ),
    Tool(
        name="list_options",
        description="The values a step's picker offers, read through a connection: a Mist site, a Slack channel. Use "
        "it for a config field the step type lists under `options`.",
        scopes=("read", "draft"),
        read_only=True,
        schema=arguments_schema(
            "ref",
            "field",
            ref=_REF,
            field={"type": "string", "minLength": 1, "maxLength": 64, "description": "The config field to fill."},
            connection_id={
                "type": "string",
                "format": "uuid",
                "description": "The connection to read the values through, as list_connections gives its id.",
            },
            query={"type": "string", "maxLength": 200, "description": "Words to narrow the values by."},
        ),
        run=_list_options,
    ),
)
