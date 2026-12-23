# SPDX-License-Identifier: Apache-2.0
import uuid
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI

type Segment = str | uuid.UUID


def _url(path: tuple[Segment, ...]) -> str:
    """The path with each segment quoted. Routes match it unquoted, so a segment holding `/` would be two to them, and
    httpx resolves `.` and `..`: those are refused, for either could reach a route the caller didn't name."""
    segments = [str(segment) for segment in path]
    if any(segment in ("", ".", "..") or "/" in segment for segment in segments):
        raise ValueError("a path segment is empty, `.` or `..`, or holds a `/`")
    return "/" + "/".join(quote(segment, safe="") for segment in segments)


class Api:
    """The API as a tool calls it: a request through the whole app without the network, which acts as the
    `agent_principal` set around the call. It carries no credential, and keeps no cookie between requests. A route
    that fails answers its 500, as it would a browser.

    A path is given as its segments, `get("api", "v1", "t", tenant_id, "workflows")`, and a query only as `params`:
    a value an agent supplied stays the one segment, or the one parameter, it is given as."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app

    async def get(self, *path: Segment, **kw: Any) -> httpx.Response:
        return await self._request("GET", _url(path), **kw)

    async def post(self, *path: Segment, **kw: Any) -> httpx.Response:
        return await self._request("POST", _url(path), **kw)

    async def put(self, *path: Segment, **kw: Any) -> httpx.Response:
        return await self._request("PUT", _url(path), **kw)

    async def delete(self, *path: Segment, **kw: Any) -> httpx.Response:
        return await self._request("DELETE", _url(path), **kw)

    async def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
            base_url=self.app.state.settings.public_origin,
            trust_env=False,
        ) as client:
            return await client.request(method, url, **kw)
