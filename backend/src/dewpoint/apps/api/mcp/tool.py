# SPDX-License-Identifier: Apache-2.0
"""What a tool is, and what every tool needs: its arguments checked, the calling grant's tenant and retry keys, a
route's answer read, and what is too long to return made shorter."""

import json
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from jsonschema import Draft202012Validator

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.core.http import Principal, agent_principal

MAX_RESULT = 200_000  # characters of a result's JSON; the endpoint refuses more
PREVIEWS = ("input", "output", "effect")  # what a step's last attempt shows of its data, up to 8 KB each
MAX_PROBLEM = 500  # characters of one argument problem's message, which quotes the refused value
MAX_MESSAGES = 20  # of a gateway refusal's `messages`, each cut as a problem's is

_REQUEST_KEY = r"[\x21-\x7E]+"  # printable ASCII without spaces: it goes in a header
REQUEST_KEY = {
    "type": "string",
    "minLength": 1,
    "maxLength": 128,
    "pattern": f"^{_REQUEST_KEY}$",
    "description": "A string you make up for this one action; repeat it to retry after a lost answer. Printable "
    "ASCII, without spaces.",
}
WORKFLOW_ID = {
    "type": "string",
    "format": "uuid",
    "description": "The workflow's id, as list_workflows gives it.",
}

_UNAUTHENTICATED = "This connection has ended. Connect again."
_NOT_FOUND = "Not found in this tenant."
_REFUSED = "Dewpoint refused this."
_UNAVAILABLE = "Dewpoint failed to answer; try again later."
_UNANSWERED = (
    "Dewpoint, or the system behind a connection, failed to answer. Trying again may work; if it keeps failing, "
    "tell the person."
)
_GATEWAY = (502, 503, 504)
_CODE = re.compile(r"[a-z0-9_]{1,64}")


def arguments_schema(*required: str, **properties: dict[str, Any]) -> dict[str, Any]:
    """The JSON Schema of a tool's arguments: these properties and no other."""
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def revision_schema(description: str) -> dict[str, Any]:
    """The JSON Schema of a draft's revision, as the database can hold one."""
    return {"type": "integer", "minimum": 1, "maximum": 2147483647, "description": description}


class ToolError(Exception):
    """A refusal the agent is told: its code, a sentence it can act on, and what else there is to know."""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code, self.message, self.details = code, message, dict(details or {})


@dataclass(frozen=True)
class Tool:
    """`scopes` are those a grant must have for the tool to run, `schema` its arguments' JSON Schema. `run` answers
    what the agent reads as JSON, or raises ToolError."""

    name: str
    description: str
    scopes: tuple[str, ...]
    read_only: bool
    schema: dict[str, Any]
    run: Callable[[Api, dict[str, Any]], Awaitable[object]]


def _short(message: str) -> str:
    return message if len(message) <= MAX_PROBLEM else message[: MAX_PROBLEM - 1] + "…"


def _non_finite(value: Any, path: str = "") -> Iterator[str]:
    """The path of each NaN or infinity in an argument tree, however deep: JSON has no such number, and a schema
    doesn't refuse one."""
    if isinstance(value, float) and not math.isfinite(value):
        yield path
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _non_finite(item, f"{path}/{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _non_finite(item, f"{path}/{index}")


def _invalid(problems: list[dict[str, str]]) -> ToolError:
    return ToolError("invalid_arguments", "The arguments don't match the tool's schema.", {"problems": problems})


def checked(tool: Tool, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments, once every number in them is finite and the tool's schema accepts them, with each top-level
    `format: uuid` one as a UUID. Raises ToolError `invalid_arguments`, naming every problem by its path."""
    given = dict(arguments)
    if unbounded := [{"path": path, "message": "A number must be finite."} for path in _non_finite(given)]:
        raise _invalid(unbounded)
    validator = Draft202012Validator(tool.schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    errors = sorted(validator.iter_errors(given), key=lambda e: [str(part) for part in e.absolute_path])
    if errors:
        problems = [
            {"path": "".join(f"/{part}" for part in e.absolute_path), "message": _short(e.message)} for e in errors
        ]
        raise _invalid(problems)
    for name, declared in tool.schema.get("properties", {}).items():
        if declared.get("format") == "uuid" and isinstance(given.get(name), str):
            given[name] = uuid.UUID(given[name])
    return given


def _caller() -> Principal:
    principal = agent_principal.get()
    if principal is None:
        raise RuntimeError("a tool runs only as an agent")
    return principal


def tenant() -> uuid.UUID:
    """The tenant the calling grant is for."""
    tenant_id = _caller().tenant_id
    if tenant_id is None:
        raise RuntimeError("an agent's grant is for a tenant")
    return tenant_id


def retry_key(request_key: str) -> dict[str, str]:
    """The header that makes a retried request the same one. The key is the grant's own: another grant, or a browser,
    using the same `request_key` never meets it. Raises ToolError `invalid_arguments` for a key that REQUEST_KEY's
    pattern lets through but a header can't hold: its `$` accepts a last newline."""
    if not re.fullmatch(_REQUEST_KEY, request_key):
        raise _invalid([{"path": "/request_key", "message": "Use printable ASCII without spaces."}])
    return {"Idempotency-Key": f"mcp:{_caller().grant_id}:{request_key}"}


def _failure(response: httpx.Response) -> ToolError:
    """A server failure: a gateway status that names its own code is told by it, with its `messages` when they are a
    list of strings, and nothing else of any body is."""
    if response.status_code in _GATEWAY:
        try:
            body = response.json()
        except ValueError:
            body = None
        code = body.get("error") if isinstance(body, dict) else None
        if isinstance(code, str) and _CODE.fullmatch(code):
            messages = body.get("messages")
            details = {}
            if isinstance(messages, list) and all(isinstance(message, str) for message in messages):
                details["messages"] = [_short(message) for message in messages[:MAX_MESSAGES]]
            return ToolError(code, _UNANSWERED, details)
    return ToolError("unavailable", _UNAVAILABLE)


def refusal(response: httpx.Response) -> dict[str, Any]:
    """The body of a route's refusal, `{}` when it isn't an object that names its code under `error`."""
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) and isinstance(body.get("error"), str) else {}


def answer(response: httpx.Response) -> Any:
    """A route's success as its JSON, `{}` when it has no body. Anything else raises ToolError, with whatever else the
    route's body says as its details, its own `message` as `detail`; a refusal that names no code is told as `refused`,
    and of a server failure's body only a gateway's code and messages are read."""
    status = response.status_code
    if response.is_success:
        return response.json() if response.content else {}
    if not response.is_client_error:
        raise _failure(response)
    details = refusal(response)
    if not details:
        raise ToolError("refused", _REFUSED)
    code = details.pop("error")
    if "message" in details:
        details["detail"] = details.pop("message")
    message = _REFUSED
    if status == 401:
        code, message = "unauthenticated", _UNAUTHENTICATED
    elif status == 403 and details.get("reason") == "not_for_agents":
        code, message = "not_for_agents", "An agent can't do this: a person does it in Dewpoint."
    elif status == 403 and details.get("reason") == "scope":
        scopes = ", ".join(details["scopes"])
        code, message = "scope", f"This connection wasn't given the scope this needs: {scopes}"
    elif status == 403:
        code, message = "forbidden", "The person who approved this connection isn't allowed to do this."
    elif status == 404:
        message = _NOT_FOUND
    elif code == "draft_conflict":
        revision = details["draft_revision"]
        message = f"The draft changed since it was read. Read it again, then save over revision {revision}"
    elif code == "idempotency_conflict":
        message = "This request_key was already used for a different request. Use a new one."
    raise ToolError(code, message, details)


def cut(items: list[Any], limit: int, more: str) -> Any:
    """`items` as they are up to `limit`; past it, the first `limit` with `more`, which says how to get the rest."""
    if len(items) <= limit:
        return items
    return {"items": items[:limit], "more": more}


def as_json(value: object) -> str:
    """A result as the agent reads it, whose length MAX_RESULT limits."""
    return json.dumps(value, ensure_ascii=False)


def without_previews(found: dict[str, Any], more: str) -> dict[str, Any]:
    """`found`, whose `steps` is what a steps route answered, as it is when it fits in a result. Otherwise without each
    step's PREVIEWS, and with `more`, which says how to read one step's."""
    if len(as_json(found)) <= MAX_RESULT:
        return found
    steps = [
        {**step, "final": step["final"] and {k: v for k, v in step["final"].items() if k not in PREVIEWS}}
        for step in found["steps"]["steps"]
    ]
    return {**found, "steps": {**found["steps"], "steps": steps}, "more": more}
