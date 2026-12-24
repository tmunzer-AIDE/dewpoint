# SPDX-License-Identifier: Apache-2.0
"""The tools that list, read, create, save and validate workflows."""

from typing import Any

from dewpoint.apps.api.mcp.inprocess import Api, Segment
from dewpoint.apps.api.mcp.tool import (
    WORKFLOW_ID,
    Tool,
    ToolError,
    answer,
    arguments_schema,
    cut,
    refusal,
    revision_schema,
    tenant,
)

MAX_WORKFLOWS = 100
MAX_READS = 3  # of a draft that changes while it is checked

_SENSITIVE_VALUE = (
    "This draft holds a value typed into a field marked sensitive. A person must remove it, or replace it with a "
    "reference, in Dewpoint before an agent can read the draft."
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
        return answer(await api.get(*path, "versions", arguments["version_id"]))
    return await _checked_draft(api, path)


async def _checked_draft(api: Api, path: tuple[Segment, ...]) -> dict[str, Any]:
    """The workflow, once the export has checked the very draft it holds. The export checks what is saved when it is
    asked, so the workflow is read on both sides of it: at one revision, what was checked is what is returned."""
    for _ in range(MAX_READS):
        revision = answer(await api.get(*path))["draft_revision"]
        fields = await _sensitive_fields(api, path)
        if fields:
            details = {"draft_revision": revision, "fields": fields}
            raise ToolError("sensitive_value", _SENSITIVE_VALUE, details)
        workflow: dict[str, Any] = answer(await api.get(*path))
        if workflow["draft_revision"] == revision:
            return workflow
    raise ToolError("draft_changing", "The draft kept changing while it was read. Try again.")


async def _sensitive_fields(api: Api, path: tuple[Segment, ...]) -> list[dict[str, Any]]:
    """Where the saved draft holds a value typed into a field marked sensitive, as its export says when refusing it.
    The step is None for a value in the workflow's settings. Any other answer means the check wasn't made: a ToolError,
    never an empty list."""
    response = await api.get(*path, "export")
    if response.status_code != 422 or refusal(response).get("error") != "not_portable":
        answer(response)  # raises unless the draft was exported
        return []
    problems = response.json()["problems"]
    return [{"step": p["node"], "field": p["field"]} for p in problems if p["reason"] == "sensitive_literal"]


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
        "that published version and its graph instead. Read it before changing a draft. A draft holding a value typed "
        "into a field marked sensitive is not shown: a person must remove it, or replace it with a reference, first. "
        "Dewpoint can fully check only a draft that has no other problem: when validate_draft reports any, such a "
        "value may still be shown. Never repeat one, and never type a secret into a draft: use a connection.",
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
