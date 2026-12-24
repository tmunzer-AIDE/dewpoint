# SPDX-License-Identifier: Apache-2.0
"""The tools that list and read runs, start a published workflow and cancel a run. A start carries the grant's retry
key, so asking again starts nothing twice."""

from typing import Any

from dewpoint.apps.api.mcp.inprocess import Api, Segment
from dewpoint.apps.api.mcp.tool import (
    REQUEST_KEY,
    WORKFLOW_ID,
    Tool,
    answer,
    arguments_schema,
    retry_key,
    tenant,
    without_previews,
)

LISTED = 20  # runs a list answers unless the agent asks for another number
_MORE = (
    "Ask again with `before` and `before_id` set to the last run's `queued_at` and `id`, and the same filters as now."
)
_LEFT_OUT = (
    "The answer was too large, so each step's `input`, `output` and `effect` were left out. Read one step's with "
    "get_step_attempts."
)
_ONE_ID = "`run_id` is the `id` that start_run and list_runs return."

# The statuses the runs route filters by
_STATUSES = ["waiting", "running", "succeeded", "failed", "deadline_exceeded", "cancelled", "didnt_start"]

_RUN_ID = {"type": "string", "format": "uuid", "description": "The run's `id`, as start_run or list_runs gives it."}


def _runs() -> tuple[Segment, ...]:
    return ("api", "v1", "t", tenant(), "runs")


async def _list_runs(api: Api, arguments: dict[str, Any]) -> object:
    limit = int(arguments.get("limit", LISTED))
    params: dict[str, str | int] = {"limit": limit}
    for name in ("workflow_id", "status", "before", "before_id"):
        if name in arguments:
            params[name] = str(arguments[name])
    found = answer(await api.get(*_runs(), params=params))
    return {"items": found, "more": _MORE} if len(found) == limit else found


async def _get_run(api: Api, arguments: dict[str, Any]) -> object:
    path = (*_runs(), arguments["run_id"])
    run = answer(await api.get(*path))
    return without_previews({"run": run, "steps": answer(await api.get(*path, "steps"))}, _LEFT_OUT)


async def _get_step_attempts(api: Api, arguments: dict[str, Any]) -> object:
    params = {"iteration": arguments.get("iteration", "")}
    path = (*_runs(), arguments["run_id"], "steps", arguments["step_id"], "attempts")
    return answer(await api.get(*path, params=params))


async def _start_run(api: Api, arguments: dict[str, Any]) -> object:
    expected = arguments.get("expected_version_id")
    body = {
        "mode": "live",
        "input": arguments.get("input", {}),
        "expected_version_id": None if expected is None else str(expected),
    }
    path = ("api", "v1", "t", tenant(), "workflows", arguments["workflow_id"], "runs")
    return answer(await api.post(*path, headers=retry_key(arguments["request_key"]), json=body))


async def _cancel_run(api: Api, arguments: dict[str, Any]) -> object:
    return answer(await api.post(*_runs(), arguments["run_id"], "cancel"))


TOOLS: tuple[Tool, ...] = (
    Tool(
        name="list_runs",
        description="Runs, newest first, with those still waiting to start. Draft simulations are left out: read one "
        "with get_simulation.",
        scopes=("read",),
        read_only=True,
        schema=arguments_schema(
            workflow_id=WORKFLOW_ID,
            status={
                "type": "string",
                "enum": _STATUSES,
                "description": "Only runs with this status. `waiting` is queued or starting; `didnt_start` is refused "
                "or dead.",
            },
            limit={
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "description": f"How many runs to answer at most: {LISTED} unless given.",
            },
            before={
                "type": "string",
                "maxLength": 40,
                "description": "For the next page: the last run's `queued_at`. Give it with `before_id`.",
            },
            before_id={
                "type": "string",
                "format": "uuid",
                "description": "For the next page: the last run's `id`. Give it with `before`.",
            },
        ),
        run=_list_runs,
    ),
    Tool(
        name="get_run",
        description=f"One run, or a start still waiting, and each of its steps. {_ONE_ID}",
        scopes=("read",),
        read_only=True,
        schema=arguments_schema("run_id", run_id=_RUN_ID),
        run=_get_run,
    ),
    Tool(
        name="get_step_attempts",
        description="The attempts of one step in a run or a simulation, first to last, with what each read and "
        "answered. For a step in a loop, give the `iteration` to read.",
        scopes=("read",),
        read_only=True,
        schema=arguments_schema(
            "run_id",
            "step_id",
            run_id={
                "type": "string",
                "format": "uuid",
                "description": "The run's `id`, as start_run or list_runs gives it, or a simulation's, as "
                "simulate or run_step_live answered it.",
            },
            step_id={
                "type": "string",
                "format": "uuid",
                "description": "The step's `step_id`, as get_run or get_simulation gives it.",
            },
            iteration={
                "type": "string",
                "maxLength": 200,
                "description": "For a step inside a loop, which item's: the loop step's key and the item's index from "
                "0, such as `each:0`, or `each:0/inner:2` for a loop inside a loop. Leave it out otherwise.",
            },
        ),
        run=_get_step_attempts,
    ),
    Tool(
        name="start_run",
        description="Starts the workflow's published version for real: what it starts can write to the systems its "
        "connections name. It is queued; read it with get_run.",
        scopes=("read", "run"),
        read_only=False,
        schema=arguments_schema(
            "workflow_id",
            "request_key",
            workflow_id=WORKFLOW_ID,
            request_key=REQUEST_KEY,
            input={"type": "object", "description": "The workflow's input."},
            expected_version_id={
                "type": "string",
                "format": "uuid",
                "description": "The published version you read, so nothing starts if another was published since.",
            },
        ),
        run=_start_run,
    ),
    Tool(
        name="cancel_run",
        description="Cancels a run: a queued one at once, a running one as soon as it can be stopped. What a step has "
        f"already done stays done. {_ONE_ID}",
        scopes=("read", "run"),
        read_only=False,
        schema=arguments_schema("run_id", run_id=_RUN_ID),
        run=_cancel_run,
    ),
)
