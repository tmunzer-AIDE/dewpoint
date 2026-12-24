# SPDX-License-Identifier: Apache-2.0
"""What the MCP tests share: how a request is built and sent, and how a tool's answer is read."""

import json
from typing import Any

import httpx
import pytest

from dewpoint.apps.api.mcp.inprocess import Api
from dewpoint.apps.api.mcp.tools import TOOLS, Tool
from tests.apps.api.test_agent_principal import bare

ORIGIN = "https://testserver"
MODERN, LEGACY = "2026-07-28", "2025-06-18"
ALL = ("read", "draft", "run")
ENVELOPE = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
}


def modern(method: str, **params: Any) -> tuple[dict[str, str], dict[str, Any]]:
    headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    if "name" in params:
        headers["Mcp-Name"] = params["name"]
    return headers, {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": ENVELOPE}}


def legacy(method: str, **params: Any) -> tuple[dict[str, str], dict[str, Any]]:
    headers = {} if method == "initialize" else {"MCP-Protocol-Version": LEGACY}
    return headers, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


async def post(app: Any, token: str | None, call: tuple[dict[str, str], Any], path: str = "/mcp",
               **other: str) -> httpx.Response:  # fmt: skip
    headers = {"Accept": "application/json, text/event-stream", **call[0], **other}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with bare(app) as c:
        return await c.post(path, json=call[1], headers=headers)


def told(answer: httpx.Response) -> tuple[bool, Any]:
    """Whether a tool answered an error, and its JSON."""
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"].startswith("application/json")
    result = answer.json()["result"]
    [content] = result["content"]
    assert content["type"] == "text"
    return bool(result.get("isError")), json.loads(content["text"])


async def call(app: Any, token: str, name: str, /, **arguments: Any) -> tuple[bool, Any]:
    """What the tool `name` answers these arguments."""
    return told(await post(app, token, modern("tools/call", name=name, arguments=arguments)))


def a_tool(monkeypatch: pytest.MonkeyPatch, run_: Any, *scopes: str, schema: dict[str, Any] | None = None) -> None:
    """Registers `probe`, a tool of the test's own."""
    probe = Tool("probe", "A test's.", scopes, read_only=False, schema=schema or {"type": "object"}, run=run_)
    monkeypatch.setitem(TOOLS, "probe", probe)


def final(size: int, error: str = "Not reachable") -> dict[str, Any]:
    """A step's last attempt as a steps route answers it, its previews of `size` characters."""
    return {
        "step_id": "a", "key": "greet", "iteration_key": "", "attempt": 1, "status": "failed",
        "started_at": "2026-01-01T00:00:00+00:00", "ended_at": "2026-01-01T00:00:01+00:00",
        "input": {"text": "i" * size}, "output": {"text": "o" * size}, "error": {"code": "x", "message": error},
        "outcome": None, "cel_mode": None, "effect": {"text": "f" * size}, "child_run_id": None,
    }  # fmt: skip


_get = Api.get


def previewed(monkeypatch: pytest.MonkeyPatch, size: int, error: str = "Not reachable") -> None:
    """Makes each step a steps route answers end as `final(size, error)`."""

    async def get(self: Api, *path: Any, **kw: Any) -> httpx.Response:
        response = await _get(self, *path, **kw)
        if path[-1] != "steps":
            return response
        body = response.json()
        body["steps"] = [{**step, "final": final(size, error)} for step in body["steps"]]
        return httpx.Response(response.status_code, json=body)

    monkeypatch.setattr(Api, "get", get)
