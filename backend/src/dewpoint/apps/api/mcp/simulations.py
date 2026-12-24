# SPDX-License-Identifier: Apache-2.0
"""The tools that try a draft: list what a step reads, simulate the draft or one step, run one reading step for real,
and read the result. Nothing here confirms a write, so a step that writes never runs for real."""

from typing import Any

from dewpoint.apps.api.mcp.inprocess import Api, Segment
from dewpoint.apps.api.mcp.tool import (
    REQUEST_KEY,
    WORKFLOW_ID,
    Tool,
    ToolError,
    answer,
    arguments_schema,
    retry_key,
    revision_schema,
    tenant,
    without_previews,
)

_TRY = ("read", "draft", "run")  # what the routes need: workflow.edit and run.start, run.view for a step's inputs

_NEVER_WRITES = "An agent can't run a step that writes for real: a person does that in Dewpoint. Simulate it instead."
_READ_RESULT = (
    "Read the result with get_simulation, and ask again while `simulation.request.status` is `queued` or `starting`, "
    "or `simulation.run.status` is `running`."
)
_LEFT_OUT = (
    "The answer was too large, so each step's `input`, `output` and `effect` were left out. Read one step's with "
    "get_step_attempts, giving the simulation's id as `run_id`."
)

_REVISION = revision_schema("The workflow's `draft_revision`, as get_workflow or save_draft gives it.")
_STEP_ID = {"type": "string", "format": "uuid", "description": "The step's `id` in the draft's graph."}
_VALUES = {
    "type": "object",
    "description": "The values the step reads, each under its pointer as get_step_inputs lists it.",
}
_ABSENT = {
    "type": "array",
    "items": {"type": "string"},
    "maxItems": 200,
    "description": "The pointers of the values to leave absent, where the step's inputs allow it.",
}


def _draft(arguments: dict[str, Any]) -> tuple[Segment, ...]:
    return ("api", "v1", "t", tenant(), "workflows", arguments["workflow_id"], "draft")


def _target(arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "step_id": str(arguments["step_id"]),
        "values": arguments.get("values", {}),
        "absent": arguments.get("absent", []),
    }


async def _start(api: Api, arguments: dict[str, Any], body: dict[str, Any]) -> Any:
    headers = {"If-Match": f'"{int(arguments["revision"])}"', **retry_key(arguments["request_key"])}
    return answer(await api.post(*_draft(arguments), "simulations", headers=headers, json=body))


async def _get_step_inputs(api: Api, arguments: dict[str, Any]) -> object:
    params = {"revision": int(arguments["revision"])}
    return answer(await api.get(*_draft(arguments), "steps", arguments["step_id"], "seeds", params=params))


async def _simulate(api: Api, arguments: dict[str, Any]) -> object:
    body: dict[str, Any] = {"mode": "simulate"}
    if "step_id" in arguments:
        body["target"] = _target(arguments)
    else:
        body["input"] = arguments.get("input", {})
    return await _start(api, arguments, body)


async def _run_step_live(api: Api, arguments: dict[str, Any]) -> object:
    try:
        return await _start(api, arguments, {"mode": "live", "target": _target(arguments)})
    except ToolError as e:
        if e.code != "not_for_agents":
            raise
        raise ToolError("not_for_agents", _NEVER_WRITES) from None


async def _get_simulation(api: Api, arguments: dict[str, Any]) -> object:
    path = (*_draft(arguments), "simulations", arguments["simulation_id"])
    state = answer(await api.get(*path))
    return without_previews({"simulation": state, "steps": answer(await api.get(*path, "steps"))}, _LEFT_OUT)


TOOLS: tuple[Tool, ...] = (
    Tool(
        name="get_step_inputs",
        description="What one step of the draft reads, by pointer, with each value's types and a suggested value "
        "where there is one. Use it before simulating or running that step alone.",
        scopes=_TRY,
        read_only=True,
        schema=arguments_schema(
            "workflow_id", "step_id", "revision", workflow_id=WORKFLOW_ID, step_id=_STEP_ID, revision=_REVISION
        ),
        run=_get_step_inputs,
    ),
    Tool(
        name="simulate",
        description="Simulates the saved draft, or one step of it: nothing is sent anywhere. Give `input` for the "
        f"whole draft, or `step_id` with `values` and `absent` for that step alone. {_READ_RESULT}",
        scopes=_TRY,
        read_only=False,
        schema={
            **arguments_schema(
                "workflow_id",
                "revision",
                "request_key",
                workflow_id=WORKFLOW_ID,
                revision=_REVISION,
                request_key=REQUEST_KEY,
                input={"type": "object", "description": "The workflow's input, to simulate the whole draft."},
                step_id=_STEP_ID,
                values=_VALUES,
                absent=_ABSENT,
            ),
            "not": {"required": ["input", "step_id"]},
            "dependentRequired": {"values": ["step_id"], "absent": ["step_id"]},
        },
        run=_simulate,
    ),
    Tool(
        name="run_step_live",
        description="Runs one step of the saved draft for real: it really calls the system its connection names. "
        f"Only a step that reads can be run. {_READ_RESULT}",
        scopes=_TRY,
        read_only=False,
        schema=arguments_schema(
            "workflow_id",
            "revision",
            "request_key",
            "step_id",
            workflow_id=WORKFLOW_ID,
            revision=_REVISION,
            request_key=REQUEST_KEY,
            step_id=_STEP_ID,
            values=_VALUES,
            absent=_ABSENT,
        ),
        run=_run_step_live,
    ),
    Tool(
        name="get_simulation",
        description="A simulation or a live step run, where it is: its request, its run and each of its steps. "
        "`simulation_id` is the `id` that simulate or run_step_live answered.",
        scopes=("read",),
        read_only=True,
        schema=arguments_schema(
            "workflow_id",
            "simulation_id",
            workflow_id=WORKFLOW_ID,
            simulation_id={
                "type": "string",
                "format": "uuid",
                "description": "The `id` that simulate or run_step_live answered.",
            },
        ),
        run=_get_simulation,
    ),
)
