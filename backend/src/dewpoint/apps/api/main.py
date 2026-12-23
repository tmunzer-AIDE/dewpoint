# SPDX-License-Identifier: Apache-2.0
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial

import structlog
from fastapi import FastAPI

from dewpoint.apps.api.errors import install_error_handlers
from dewpoint.apps.api.mcp.endpoint import PATH as MCP_PATH
from dewpoint.apps.api.mcp.endpoint import McpEndpoint
from dewpoint.apps.api.middleware import BodyLimitMiddleware, ClientHeaderMiddleware, SecurityHeadersMiddleware
from dewpoint.apps.api.openapi import OPENAPI_URL, ROUTERS, TITLE, serve_refined
from dewpoint.apps.api.routes import csv_uploads, oauth
from dewpoint.apps.csv_slots import CsvSlots
from dewpoint.core import logs
from dewpoint.core.auth.oauth import Client
from dewpoint.core.auth.oauth_clients import api_guard, load_client
from dewpoint.core.config import Settings, get_settings
from dewpoint.core.crypto.ingress import IngressKey
from dewpoint.core.crypto.kek import KekSet
from dewpoint.core.crypto.keyring import Keyring
from dewpoint.core.crypto.keys import KeyringKeys
from dewpoint.core.db import make_engine, make_sessionmaker
from dewpoint.engine.graph.csv import MAX_BYTES as CSV_MAX_BYTES

log = structlog.get_logger("dewpoint.api")


def create_app(settings: Settings | None = None) -> FastAPI:
    logs.configure()  # uvicorn's factory: the API's process starts here
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with mcp.run():
            yield
        await app.state.engine.dispose()
        log.info("api_stopped")  # its shutdown ran to its end: Compose's stop proof reads it (ci.yml)

    app = FastAPI(title=TITLE, docs_url=None, redoc_url=None, openapi_url=OPENAPI_URL, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = make_engine(settings.database_url)
    app.state.sessionmaker = make_sessionmaker(app.state.engine)
    app.state.keyring = Keyring(KekSet.from_settings(settings))
    app.state.keys = KeyringKeys(app.state.sessionmaker, app.state.keyring)  # admission's: claims, envelopes, digests
    app.state.csv_slots = CsvSlots(settings.csv_concurrency)  # the process's CSV work at once (2b-4b M3)
    # Webhook endpoints' secrets (engine 2b spec §8.3): without the ingress key, nothing that seals one is written.
    app.state.ingress_key = IngressKey.from_settings(settings) if settings.ingress_key_b64 else None
    # An OAuth client, by its id: its metadata document's URL.
    load: Callable[[str], Awaitable[Client]] = partial(load_client, api_guard())
    app.state.oauth_clients = load
    # Created eagerly (not in the lifespan) so ASGI test transports, which skip lifespan, get it too.
    app.add_middleware(
        BodyLimitMiddleware,
        max_bytes=settings.max_request_body_bytes,
        streamed=csv_uploads.STREAMED,  # a CSV upload reads its own body, to its declaration's cap
        streamed_max=CSV_MAX_BYTES,
    )  # innermost: its 413 gets security headers
    app.add_middleware(ClientHeaderMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(logs.LifespanFailures)  # a startup or shutdown failure, by its type: never its traceback
    install_error_handlers(app)
    for router in ROUTERS:
        app.include_router(router)
    app.include_router(oauth.public)  # called by agents, not by the web client: not in the schema
    mcp = McpEndpoint(app)
    app.add_route(MCP_PATH, mcp, include_in_schema=False)  # type: ignore[arg-type]  # the mount alone redirects this path
    app.mount(MCP_PATH, mcp)
    serve_refined(app)
    return app
