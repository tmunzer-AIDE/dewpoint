# SPDX-License-Identifier: Apache-2.0
"""The tools an agent can call (the MCP design §8.1), by name."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.core.db import user_scope
from dewpoint.core.http import agent_principal
from dewpoint.core.models.tenancy import Membership


class ToolError(Exception):
    """A refusal the agent is told: its code, and a sentence it can act on."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code, self.message = code, message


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


TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in (
        Tool(
            name="whoami",
            description="Who you act as in Dewpoint: the person who approved this connection, the tenant it is for, "
            "their role in it, and the scopes they granted.",
            scopes=(),
            read_only=True,
            schema={"type": "object", "properties": {}, "additionalProperties": False},
            run=_whoami,
        ),
    )
}
