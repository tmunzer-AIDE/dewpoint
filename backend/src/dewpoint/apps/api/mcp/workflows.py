# SPDX-License-Identifier: Apache-2.0
"""The tools that list, read, create, save and validate workflows."""

import uuid
from typing import Any

from pydantic import ValidationError

from dewpoint.apps.api.mcp.inprocess import Api, Segment
from dewpoint.apps.api.mcp.tool import (
    WORKFLOW_ID,
    Tool,
    ToolError,
    answer,
    arguments_schema,
    cut,
    revision_schema,
    tenant,
)
from dewpoint.apps.api.responses import SensitiveValuesOut

MAX_WORKFLOWS = 100
MAX_READS = 3  # of a draft that changes while it is checked
MAX_PLACES = 50  # listed, of those where a value was typed into a sensitive field

_SENSITIVE_DRAFT = (
    "This draft holds a value typed into a field marked sensitive. A person must remove it, or replace it with a "
    "reference, in Dewpoint before an agent can read the draft."
)
_SENSITIVE_VERSION = (
    "This version holds a value typed into a field marked sensitive, so an agent can't read it. A version never "
    "changes: a person must correct the draft in Dewpoint and publish it as a new version."
)


async def _list_workflows(api: Api, arguments: dict[str, Any]) -> object:
    params = {"archived": arguments.get("archived", False)}
    query = arguments.get("query", "").casefold()
    found = answer(await api.get("api", "v1", "t", tenant(), "workflows", params=params))
    named = [workflow for workflow in found if query in workflow["name"].casefold()]
    return cut(named, MAX_WORKFLOWS, "Narrow it with `query`.")


async def _get_workflow(api: Api, arguments: dict[str, Any]) -> object:
    path = ("api", "v1", "t", tenant(), "workflows", arguments["workflow_id"])
    if "version_id" in arguments:
        return await _checked_version(api, path, arguments["version_id"])
    return await _checked_draft(api, path)


def _listed(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """The first of `fields`, and how many more there are, if any."""
    more = len(fields) - MAX_PLACES
    return {"fields": fields[:MAX_PLACES], **({"more": more} if more > 0 else {})}


async def _checked_version(api: Api, path: tuple[Segment, ...], version_id: uuid.UUID) -> object:
    """The version, once it has been checked: it never changes, so what was checked is what is returned."""
    _, fields = await _sensitive_values(api, path, version_id)
    if fields:
        raise ToolError("sensitive_value", _SENSITIVE_VERSION, _listed(fields))
    return answer(await api.get(*path, "versions", version_id))


async def _checked_draft(api: Api, path: tuple[Segment, ...]) -> dict[str, Any]:
    """The workflow, once the very draft it holds has been checked: the check says which revision it was of, and a
    draft saved since is checked again."""
    for _ in range(MAX_READS):
        revision, fields = await _sensitive_values(api, path)
        if fields:
            raise ToolError("sensitive_value", _SENSITIVE_DRAFT, {"draft_revision": revision, **_listed(fields)})
        workflow: dict[str, Any] = answer(await api.get(*path))
        if workflow["draft_revision"] == revision:
            return workflow
    raise ToolError("draft_changing", "The draft kept changing while it was read. Try again.")


async def _sensitive_values(
    api: Api, path: tuple[Segment, ...], version_id: uuid.UUID | None = None
) -> tuple[int | None, list[dict[str, Any]]]:
    """The draft's revision (None for a version), and where it holds a value typed into a field marked sensitive: the
    step is None for the workflow's settings. Raises when the route answers anything but that check: an empty list
    always means it was made."""
    params = {} if version_id is None else {"version_id": str(version_id)}
    response = await api.get(*path, "sensitive-values", params=params)
    body = answer(response)
    try:
        found = SensitiveValuesOut.model_validate(body)
    except ValidationError:
        raise RuntimeError("the check for sensitive values gave an unexpected answer") from None
    if response.status_code != 200 or (found.draft_revision is None) != (version_id is not None):
        raise RuntimeError("the check for sensitive values gave an unexpected answer")
    return found.draft_revision, [{"step": place.node, "field": place.field} for place in found.fields]


async def _create_workflow(api: Api, arguments: dict[str, Any]) -> object:
    return answer(await api.post("api", "v1", "t", tenant(), "workflows", json={"name": arguments["name"]}))


async def _save_draft(api: Api, arguments: dict[str, Any]) -> object:
    headers = {"If-Match": f'"{int(arguments["revision"])}"'}
    path = ("api", "v1", "t", tenant(), "workflows", arguments["workflow_id"], "draft")
    return answer(await api.put(*path, headers=headers, json=arguments["draft"]))


async def _validate_draft(api: Api, arguments: dict[str, Any]) -> object:
    path = ("api", "v1", "t", tenant(), "workflows", arguments["workflow_id"], "validate")
    return answer(await api.post(*path))


TOOLS: tuple[Tool, ...] = (
    Tool(
        name="list_workflows",
        description="The tenant's workflows, each with its id, name, draft revision, published version and last run. "
        "Use it to find a workflow's id, with `query` when there are many.",
        scopes=("read",),
        read_only=True,
        schema=arguments_schema(
            query={
                "type": "string",
                "maxLength": 100,
                "description": "Only workflows whose name contains this, in any case.",
            },
            archived={"type": "boolean", "description": "List the archived workflows instead of those in use."},
        ),
        run=_list_workflows,
    ),
    Tool(
        name="get_workflow",
        description="One workflow: its draft graph, `draft_revision` and `active_version_id`. With `version_id`, "
        "that published version and its graph instead. Read it before changing a draft. A draft or a version holding a "
        "value typed into a field marked sensitive is not shown. In a draft, a person must remove it, or replace it "
        "with a reference, first. A version never changes, so it stays refused: read the draft, or a version published "
        "once it was corrected. One too large to look through for such values is refused too (`too_costly`). Never "
        "repeat such a value, and never type a secret into a draft: use a connection.",
        scopes=("read",),
        read_only=True,
        schema=arguments_schema(
            "workflow_id",
            workflow_id=WORKFLOW_ID,
            version_id={
                "type": "string",
                "format": "uuid",
                "description": "A published version's id, such as `active_version_id`.",
            },
        ),
        run=_get_workflow,
    ),
    Tool(
        name="create_workflow",
        description="Creates a workflow with an empty draft, at revision 1. Fill the draft with save_draft.",
        scopes=("read", "draft"),
        read_only=False,
        schema=arguments_schema(
            "name",
            name={
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "The workflow's name, not already used in this tenant.",
            },
        ),
        run=_create_workflow,
    ),
    Tool(
        name="save_draft",
        description="Replaces a workflow's draft. Read the draft first with get_workflow, send the whole graph back "
        "with your changes, and pass the `draft_revision` it was read at. Check it afterwards with validate_draft.",
        scopes=("read", "draft"),
        read_only=False,
        schema=arguments_schema(
            "workflow_id",
            "revision",
            "draft",
            workflow_id=WORKFLOW_ID,
            revision=revision_schema("The `draft_revision` the draft was read at."),
            draft={"type": "object", "description": "The whole graph, not only what changed."},
        ),
        run=_save_draft,
    ),
    Tool(
        name="validate_draft",
        description="The problems in a workflow's saved draft, each with its step and field, and whether it is "
        "valid. It checks what is saved: save with save_draft first.",
        scopes=("read", "draft"),
        read_only=True,
        schema=arguments_schema("workflow_id", workflow_id=WORKFLOW_ID),
        run=_validate_draft,
    ),
)
