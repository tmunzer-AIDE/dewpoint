# SPDX-License-Identifier: Apache-2.0
"""Shared API test helpers."""

import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from sqlalchemy import text

from dewpoint.core.auth.sessions import SESSION_COOKIE, create_session
from dewpoint.core.auth.users import create_user
from dewpoint.core.http import Principal, agent_principal
from dewpoint.core.models.identity import User

PW = "violet-otter-canyon-42"


async def session_client(
    app,
    owner_sessionmaker,
    api_settings,
    role: str | None,
    methods=("password", "totp"),
    require_passkey: bool = False,
    platform_admin: bool = False,
):
    tid = uuid.uuid4()
    async with owner_sessionmaker() as s, s.begin():
        u = await create_user(s, email=f"{uuid.uuid4().hex[:8]}@corp.test", password=PW, platform_admin=platform_admin)
        await s.execute(
            text("insert into tenants(id,name,slug,require_passkey) values (:t,'T',:slug,:rp)"),
            {"t": tid, "slug": tid.hex[:12], "rp": require_passkey},
        )
        if role:
            await s.execute(
                text("insert into memberships(tenant_id,user_id,role) values (:t,:u,:r)"),
                {"t": tid, "u": u.id, "r": role},
            )
        sess, token = await create_session(
            s, user_id=u.id, state="active", methods=list(methods), settings=api_settings, ip=None, user_agent=None
        )
    c = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://testserver",
        cookies={SESSION_COOKIE: token},
        headers={"X-Dewpoint-Client": "web", "X-CSRF-Token": sess.csrf_token},
    )
    return c, tid


async def member_client(app, owner_sessionmaker, api_settings, tenant_id: uuid.UUID, role: str):
    """Another signed-in member of an existing tenant. Returns (client, user_id)."""
    async with owner_sessionmaker() as s, s.begin():
        u = await create_user(s, email=f"{uuid.uuid4().hex[:8]}@corp.test", password=PW)
        await s.execute(
            text("insert into memberships(tenant_id,user_id,role) values (:t,:u,:r)"),
            {"t": tenant_id, "u": u.id, "r": role},
        )
        sess, token = await create_session(
            s,
            user_id=u.id,
            state="active",
            methods=["password", "totp"],
            settings=api_settings,
            ip=None,
            user_agent=None,
        )
    c = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://testserver",
        cookies={SESSION_COOKIE: token},
        headers={"X-Dewpoint-Client": "web", "X-CSRF-Token": sess.csrf_token},
    )
    return c, u.id


async def admin_of(app: Any, owner: Any, settings: Any, *, fresh: bool = True) -> tuple[Any, uuid.UUID]:
    """A platform admin's client (on a tenant of its own), its second factor proven now."""
    client, _ = await session_client(app, owner, settings, None, platform_admin=True)
    async with owner() as s, s.begin():
        user_id = (await s.execute(text("select user_id from sessions order by created_at desc limit 1"))).scalar_one()
        if fresh:
            await s.execute(text("update sessions set reauth_at = now() where user_id = :u"), {"u": user_id})
    return client, user_id


async def audited(owner: Any, action: str) -> list[tuple[Any, ...]]:
    async with owner() as s:
        found = await s.execute(text("select actor_id, target_id, details from audit_log where action = :a "
                                     "order by seq"), {"a": action})  # fmt: skip
        return [tuple(r) for r in found]


@contextmanager
def as_agent(user: User, tenant_id: uuid.UUID, scopes: Iterable[str]) -> Iterator[Principal]:
    """Requests made inside act through a grant `user` approved for `tenant_id`, limited to `scopes`."""
    principal = Principal(user=user, kind="oauth", grant_id=uuid.uuid4(), tenant_id=tenant_id, scopes=tuple(scopes),
                          client="Test agent")  # fmt: skip
    mark = agent_principal.set(principal)
    try:
        yield principal
    finally:
        agent_principal.reset(mark)
