# SPDX-License-Identifier: Apache-2.0
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

import structlog
from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dewpoint.core.auth.sessions import (
    SESSION_COOKIE,
    csrf_valid,
    load_session,
    reauth_fresh,
    touch_due,
    touch_session,
)
from dewpoint.core.authz.permissions import ROLE_PERMISSIONS, SCOPES, P, scope_permissions, scopes_for
from dewpoint.core.config import Settings
from dewpoint.core.db import agent_scope, tenant_scope, user_scope
from dewpoint.core.models.identity import AuthSession, User
from dewpoint.core.models.tenancy import Membership, Tenant

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
SEEN = "seen_session"  # in a database session's `info`: the id of the signed-in session to touch
log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Principal:
    """Who a request acts as, and how they proved it: a browser session, or an OAuth grant a person approved for one
    tenant, limited to its scopes (`grant_id`, `tenant_id`, `scopes` and `client`, the agent's name, describe it)."""

    user: User
    kind: Literal["session", "oauth"]
    session: AuthSession | None = None
    grant_id: uuid.UUID | None = None
    tenant_id: uuid.UUID | None = None
    scopes: tuple[str, ...] = ()
    client: str = ""


# Set around a request made in-process for an agent, never from anything the network sent.
agent_principal: ContextVar[Principal | None] = ContextVar("agent_principal", default=None)


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings  # type: ignore[no-any-return]


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """One transaction per request. Always declare it as Depends(get_db, scope="function"): the default
    "request" scope commits after the response is sent, so a client could read before its write commits and a
    failed commit would follow a success response. (Mixing scopes would also create two sessions.)

    Once it has ended, whether the handler returned or raised, the signed-in session is touched if that is due, in a
    transaction of its own; a failure there is only logged, and leaves the request's outcome as it was."""
    async with request.app.state.sessionmaker() as s:
        try:
            async with s.begin():
                yield s
        finally:
            if SEEN in s.info:
                try:
                    async with s.begin():
                        await touch_session(s, s.info[SEEN])
                except Exception as e:  # whatever it is: the request may already have committed
                    log.warning("session_touch_failed", exc_info=e)


async def current_session(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    settings: Settings = Depends(get_settings_dep),
) -> AuthSession:
    if agent_principal.get() is not None:  # an agent has no session, whatever cookie came: these routes refuse it
        raise HTTPException(401, detail={"error": "unauthenticated"})
    token = request.cookies.get(SESSION_COOKIE)
    sess = await load_session(db, token, settings) if token else None
    if sess is None:
        raise HTTPException(401, detail={"error": "unauthenticated"})
    if request.method not in SAFE_METHODS and not csrf_valid(sess, request.headers.get("X-CSRF-Token")):
        raise HTTPException(403, detail={"error": "csrf"})
    if touch_due(sess):
        db.info[SEEN] = sess.id
    return sess


async def active_session(sess: AuthSession = Depends(current_session)) -> AuthSession:
    if sess.state != "active":
        raise HTTPException(403, detail={"error": "mfa_required", "state": sess.state})
    return sess


async def current_user(
    sess: AuthSession = Depends(active_session), db: AsyncSession = Depends(get_db, scope="function")
) -> User:
    user = await db.get(User, sess.user_id)
    if user is None or not user.is_active:
        raise HTTPException(401, detail={"error": "unauthenticated"})
    return user


async def signed_in(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    settings: Settings = Depends(get_settings_dep),
) -> Principal:
    """An agent's principal, or an active session's."""
    agent = agent_principal.get()
    if agent is not None:
        if not agent.user.is_active:
            raise HTTPException(401, detail={"error": "unauthenticated"})
        return agent
    # Called, not declared as dependencies: FastAPI would resolve them, and refuse, for an agent too.
    sess = await active_session(await current_session(request, db, settings))
    return Principal(user=await current_user(sess, db), kind="session", session=sess)


async def session_principal(principal: Principal = Depends(signed_in)) -> Principal:
    """For a tenant's route that only a person in a browser may call: an agent is answered as if not signed in."""
    if principal.kind != "session":
        raise HTTPException(401, detail={"error": "unauthenticated"})
    return principal


@dataclass(frozen=True)
class TenantContext:
    tenant_id: uuid.UUID
    user: User
    role: str
    principal: Principal
    permissions: frozenset[P]  # the role's, and for an agent only those its scopes carry too

    def refusal(self, *needed: P) -> HTTPException:
        """The 403 for a caller without every one of `needed`. An agent whose person's role has them is told which
        scopes would add all that's missing, or that none can, so its client never asks for a scope that can't help."""
        detail: dict[str, object] = {"error": "forbidden"}
        if self.principal.kind == "oauth" and ROLE_PERMISSIONS[self.role].issuperset(needed):
            helping = [scopes_for(p) for p in needed if p not in self.permissions]
            if helping and all(helping):
                detail |= {"reason": "scope", "scopes": [scope for scope in SCOPES if any(scope in h for h in helping)]}
            else:
                detail["reason"] = "not_for_agents"
        return HTTPException(403, detail=detail)


def require(*permissions: P) -> Callable[..., Awaitable[TenantContext]]:
    """The caller's role in the tenant, and an agent's scopes, checked for every one of `permissions`."""

    async def _dep(
        tenant_id: uuid.UUID,
        principal: Principal = Depends(signed_in),
        db: AsyncSession = Depends(get_db, scope="function"),
    ) -> TenantContext:
        user, agent = principal.user, principal.kind == "oauth"
        if agent and (principal.grant_id is None or principal.tenant_id != tenant_id):
            raise HTTPException(404, detail={"error": "not_found"})
        await user_scope(db, user.id)  # authoritative lookup of the caller's own membership
        row = (
            await db.execute(
                select(Membership.role, Tenant.require_passkey)
                .join(Tenant, Tenant.id == Membership.tenant_id)
                .where(Membership.tenant_id == tenant_id, Membership.user_id == user.id)
            )
        ).first()
        if row is None:
            raise HTTPException(404, detail={"error": "not_found"})
        role, require_passkey = row
        if require_passkey and not agent:  # an agent's person proved theirs when approving the grant
            if principal.session is None or "passkey" not in principal.session.auth_methods:
                raise HTTPException(403, detail={"error": "step_up_required"})
        allowed = ROLE_PERMISSIONS[role]
        if agent:
            allowed &= scope_permissions(principal.scopes)
        ctx = TenantContext(tenant_id=tenant_id, user=user, role=role, principal=principal, permissions=allowed)
        if not allowed.issuperset(permissions):
            raise ctx.refusal(*permissions)
        await tenant_scope(db, tenant_id)  # clears user scope: no widening to the caller's other tenants
        if agent and principal.grant_id is not None:
            await agent_scope(db, principal.grant_id, principal.client)
        return ctx

    return _dep


async def require_platform_admin(user: User = Depends(current_user)) -> User:
    if not user.is_platform_admin:
        raise HTTPException(403, detail={"error": "forbidden"})
    return user


def ensure_fresh_reauth(sess: AuthSession, settings: Settings) -> None:
    """Adding or replacing a factor from an active session needs a recently proven second factor.
    A session still enrolling its first factor (enroll_required) has none to prove and is exempt."""
    if sess.state == "active" and not reauth_fresh(sess, settings):
        raise HTTPException(403, detail={"error": "reauth_required"})
