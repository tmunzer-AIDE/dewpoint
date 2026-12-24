# SPDX-License-Identifier: Apache-2.0
"""The MCP endpoint (the MCP design §8): who is calling and whether the grant covers the tool are decided here, over
HTTP; the `mcp` package then speaks the protocol, one JSON answer to one POST, with no session and no stream."""

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import pydantic_core
import structlog
from fastapi import FastAPI
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import MCPError
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.api.mcp.tools import TOOLS, Tool, ToolError
from dewpoint.core.auth import oauth
from dewpoint.core.authz.permissions import SCOPES
from dewpoint.core.http import Principal, agent_principal

PATH = "/mcp"
INSTRUCTIONS = (
    "Dewpoint is a workflow automation tool for Juniper Mist, and you act in it as the person who approved this "
    "connection. Only `whoami` is available for now: tools to read, write, test and run workflows are coming."
)
log = structlog.get_logger(__name__)


def _content(value: object, *, failed: bool = False) -> types.CallToolResult:
    text = json.dumps(value, ensure_ascii=False)
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=failed)


def _server(api: Api) -> Server[Any]:
    async def list_tools(ctx: object, params: object) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=tool.name,
                    description=tool.description,
                    input_schema=tool.schema,
                    annotations=types.ToolAnnotations(read_only_hint=tool.read_only),
                )
                for tool in TOOLS.values()
            ]
        )

    async def call_tool(ctx: object, params: types.CallToolRequestParams) -> types.CallToolResult:
        tool = TOOLS.get(params.name)
        if tool is None:
            raise MCPError(types.INVALID_PARAMS, "Unknown tool")
        try:
            return _content(await tool.run(api, params.arguments or {}))
        except ToolError as e:
            return _content({"error": e.code, "message": e.message}, failed=True)
        except Exception as e:
            log.error("mcp_tool_failed", tool=tool.name, exc_info=e)
            return _content(
                {"error": "internal_error", "message": "Dewpoint failed to answer; its log says why."}, failed=True
            )

    return Server("dewpoint", instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)


def _bearer(headers: Headers) -> str | None:
    values = headers.getlist("Authorization")
    if len(values) != 1:
        return None
    scheme, _, token = values[0].partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


def _called_tool(body: bytes) -> Tool | None:
    """The tool a `tools/call` names, read from the body as the package reads it. None for any other request, and for
    one the package refuses: a batch, a malformed body, a tool that doesn't exist."""
    try:
        call = pydantic_core.from_json(body)
    except ValueError:
        return None
    if not isinstance(call, Mapping) or call.get("method") != "tools/call":
        return None
    params = call.get("params")
    name = params.get("name") if isinstance(params, Mapping) else None
    return TOOLS.get(name) if isinstance(name, str) else None


def _challenge(status: int, error: str, challenge: str) -> JSONResponse:
    return JSONResponse({"error": error}, status, {"WWW-Authenticate": challenge})


class McpEndpoint:
    """The ASGI app at `/mcp`. It answers a request it admits only inside `run()`, which the app's lifespan enters."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.server = _server(Api(app))
        self.manager: StreamableHTTPSessionManager | None = None
        origin = app.state.settings.public_origin
        self.origin: str = origin
        self.metadata = f'resource_metadata="{origin}/.well-known/oauth-protected-resource{PATH}"'

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        manager = StreamableHTTPSessionManager(self.server, json_response=True, stateless=True)
        async with manager.run():
            self.manager = manager
            try:
                yield
            finally:
                self.manager = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await WebSocketClose()(scope, receive, send)
            return
        request = Request(scope, receive)
        if scope["path"] not in (PATH, f"{PATH}/"):
            await JSONResponse({"error": "not_found"}, 404)(scope, receive, send)
            return
        if request.method != "POST":
            await JSONResponse({"error": "method_not_allowed"}, 405, {"Allow": "POST"})(scope, receive, send)
            return
        if any(origin != self.origin for origin in request.headers.getlist("Origin")):
            await JSONResponse({"error": "forbidden"}, 403)(scope, receive, send)
            return
        principal = await self._principal(request.headers)
        if principal is None:
            challenge = f'Bearer {self.metadata}, scope="{" ".join(SCOPES)}"'
            await _challenge(401, "unauthenticated", challenge)(scope, receive, send)
            return
        try:
            body = await request.body()
        except ClientDisconnect:  # nobody reads this; the middleware reports a missing answer as an error
            await JSONResponse({"error": "bad_request"}, 400)(scope, receive, send)
            return
        tool = _called_tool(body)
        if tool is not None and not set(tool.scopes) <= set(principal.scopes):
            challenge = f'Bearer error="insufficient_scope", scope="{" ".join(tool.scopes)}", {self.metadata}'
            await _challenge(403, "insufficient_scope", challenge)(scope, receive, send)
            return
        if self.manager is None:
            raise RuntimeError("the MCP endpoint isn't running: the app's lifespan was not entered")
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()  # after the body: the client's disconnection
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        mark = agent_principal.set(principal)
        try:
            await self.manager.handle_request(scope, replay, send)
        finally:
            agent_principal.reset(mark)

    async def _principal(self, headers: Headers) -> Principal | None:
        """Whom the request's one bearer token acts as, in a transaction that ends before any tool runs."""
        token = _bearer(headers)
        if token is None:
            return None
        async with self.app.state.sessionmaker() as s, s.begin():
            return await oauth.resolve(s, token)
