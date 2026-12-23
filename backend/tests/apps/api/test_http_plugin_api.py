# SPDX-License-Identifier: Apache-2.0
"""The HTTP API plugin as the API shows it, from its synced manifest alone: its two node types in the palette, its
connection type's form, and a connection created with or without authentication; a header of the client's own is
refused by name of field."""

import pytest
from sqlalchemy import text

from dewpoint.apps.plugin_loader import sync_installed
from dewpoint.plugins.flow import PLUGIN as FLOW
from dewpoint.plugins.http import PLUGIN as HTTP
from tests.apps.api.helpers import session_client

BASE = "https://api.example.com/v1"


@pytest.fixture(autouse=True)
async def synced(admin_sessionmaker) -> None:  # type: ignore[no-untyped-def]
    async with admin_sessionmaker() as s, s.begin():
        await sync_installed(s, [FLOW, HTTP])


async def test_the_palette_lists_the_read_and_the_write(app, owner_sessionmaker, api_settings) -> None:
    c, _ = await session_client(app, owner_sessionmaker, api_settings, "viewer")
    async with c:
        by_ref = {t["ref"]: t for t in (await c.get("/api/v1/node-types")).json()}
    read, write = by_ref["http.get@1"], by_ref["http.request@1"]
    assert (read["title"], read["kind"], read["side_effect"], read["credentials"]) == ("HTTP GET", "action", "none",
                                                                                       ["http"])  # fmt: skip
    assert (write["title"], write["side_effect"], write["credentials"]) == ("HTTP request", "ambiguous", ["http"])
    assert set(read["config_schema"]["properties"]) == {"connection", "path", "query", "headers"}
    assert set(write["config_schema"]["properties"]) == {"connection", "method", "path", "query", "headers", "body"}
    assert set(read["output_schema"]["properties"]) == {"status", "content_type", "body"}


async def test_the_connection_type_asks_for_a_base_url_and_an_optional_header(
    app, owner_sessionmaker, api_settings
) -> None:
    c, _ = await session_client(app, owner_sessionmaker, api_settings, "admin")
    async with c:
        [kind] = [t for t in (await c.get("/api/v1/connection-types")).json() if t["key"] == "http"]
    assert kind["label"] == "HTTP API" and kind["secret_fields"] == ["auth_value"]
    assert kind["config_schema"]["required"] == ["base_url"] and "required" not in kind["secret_schema"]
    assert set(kind["config_schema"]["properties"]) == {"base_url", "auth_header"}


async def test_a_connection_is_created_with_a_header_or_with_none(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "admin")
    async with c:
        body = {"type": "http", "name": "Open API", "config": {"base_url": BASE}, "secret": {}}
        plain = await c.post(f"/api/v1/t/{tid}/connections", json=body)
        keyed = await c.post(
            f"/api/v1/t/{tid}/connections",
            json={"type": "http", "name": "Keyed API", "config": {"base_url": BASE, "auth_header": "Authorization"},
                  "secret": {"auth_value": "Bearer abc-123-secret"}},
        )  # fmt: skip
        listed = (await c.get(f"/api/v1/t/{tid}/connections")).text
    assert plain.status_code == 201 and keyed.status_code == 201, (plain.text, keyed.text)
    assert keyed.json()["config"] == {"base_url": BASE, "auth_header": "Authorization"}
    assert "abc-123-secret" not in keyed.text + listed
    async with owner_sessionmaker() as s:
        sealed = (await s.execute(text("select secret_ct from connections"))).scalars().all()
    assert len(sealed) == 2 and all(b"abc-123-secret" not in ct for ct in sealed)


@pytest.mark.parametrize(
    ("config", "secret", "fields"),
    [
        ({"base_url": BASE, "auth_header": "Host"}, {"auth_value": "x"}, ["auth_header"]),
        ({"base_url": BASE, "auth_header": "content-length"}, {"auth_value": "0"}, ["auth_header"]),
        ({"base_url": BASE, "auth_header": "X-HTTP-Method-Override"}, {"auth_value": "DELETE"}, ["auth_header"]),
        ({"base_url": BASE, "auth_header": "X Key"}, {"auth_value": "x"}, ["auth_header"]),
        ({"base_url": "https://user:pw@api.example.com"}, {}, ["base_url"]),
        ({"base_url": "https://api.example.com/a/../b"}, {}, ["base_url"]),
        ({"base_url": "ftp://api.example.com"}, {}, ["base_url"]),
        ({"base_url": BASE, "auth_header": "X-Key"}, {"auth_value": "line\nbreak-secret"}, ["auth_value"]),
    ],
)
async def test_what_the_type_refuses_is_named_by_field_never_by_value(
    app, owner_sessionmaker, api_settings, config, secret, fields
) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "admin")
    async with c:
        r = await c.post(f"/api/v1/t/{tid}/connections",
                         json={"type": "http", "name": "Bad", "config": config, "secret": secret})  # fmt: skip
    assert r.status_code == 422 and r.json() == {"error": "invalid", "fields": fields}, r.text
    assert "break-secret" not in r.text
