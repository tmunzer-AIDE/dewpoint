# SPDX-License-Identifier: Apache-2.0
"""The authorization server over HTTP (the MCP design §7.1, §7.3 to §7.5). `public` is what an agent calls: the two
discovery documents and the token endpoint, which read no cookie and are no part of the API's schema. `router` is what
the web app calls for the signed-in person: the consent screen's two routes, and a tenant's connected apps.

An error goes back to the client's redirect URI only once the client and that URI are known to be good; before that it
is answered to the page, which shows it."""

import ipaddress
import re
import uuid
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.background import BackgroundTask

from dewpoint.apps.api.responses import AuthorizeCheckOut, AuthorizeRedirectOut, OAuthGrantOut
from dewpoint.apps.api.routes.auth import has_second_factor
from dewpoint.core.auth import oauth, throttle
from dewpoint.core.auth.oauth_clients import InvalidClientError, redirect_allowed
from dewpoint.core.authz.permissions import SCOPES, P
from dewpoint.core.config import Settings
from dewpoint.core.http import (
    TenantContext,
    active_session,
    current_user,
    ensure_fresh_reauth,
    get_db,
    get_settings_dep,
    require,
    session_principal,
)
from dewpoint.core.models.identity import AuthSession, User
from dewpoint.core.models.oauth import OAuthGrant
from dewpoint.core.tenancy.service import list_user_tenants, usable_scopes

public = APIRouter(include_in_schema=False)
router = APIRouter(prefix="/api/v1", tags=["oauth"])
log = structlog.get_logger(__name__)

CHECKS_PER_WINDOW = 30  # a person's checks and decisions, in the throttle's window: each may fetch a document
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")  # a SHA-256 digest in base64url
FORM = "application/x-www-form-urlencoded"
FORM_FIELDS_MAX = 50


@public.get("/.well-known/oauth-protected-resource/mcp")
@public.get("/.well-known/oauth-protected-resource")
async def protected_resource(settings: Settings = Depends(get_settings_dep)) -> dict[str, Any]:
    """RFC 9728."""
    return {
        "resource": oauth.resource_url(settings),
        "authorization_servers": [settings.public_origin],
        "scopes_supported": list(SCOPES),
        "bearer_methods_supported": ["header"],
    }


@public.get("/.well-known/oauth-authorization-server")
async def authorization_server(settings: Settings = Depends(get_settings_dep)) -> dict[str, Any]:
    """RFC 8414."""
    return {
        "issuer": settings.public_origin,
        "authorization_endpoint": f"{settings.public_origin}/oauth/authorize",
        "token_endpoint": f"{settings.public_origin}/oauth/token",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "client_id_metadata_document_supported": True,
        "scopes_supported": list(SCOPES),
        "authorization_response_iss_parameter_supported": True,
    }


class _TokenRequestError(Exception):
    """A token request refused before any value in it was looked up, by its OAuth error."""

    def __init__(self, error: Literal["invalid_request", "unsupported_grant_type"]) -> None:
        super().__init__(error)
        self.error = error


async def _form(request: Request) -> dict[str, str]:
    """The request's form. A field without a value counts as absent; one sent twice is refused (RFC 6749 §3.2)."""
    if request.headers.get("Content-Type", "").split(";")[0].strip().lower() != FORM:
        raise _TokenRequestError("invalid_request")
    try:
        fields = parse_qs((await request.body()).decode(), errors="strict", max_num_fields=FORM_FIELDS_MAX)
    except ValueError:  # not UTF-8, or too many fields
        raise _TokenRequestError("invalid_request") from None
    if any(len(values) > 1 for values in fields.values()):
        raise _TokenRequestError("invalid_request")
    return {name: values[0] for name, values in fields.items()}


def _needed(form: dict[str, str], *names: str) -> list[str]:
    if any(name not in form for name in names):
        raise _TokenRequestError("invalid_request")
    return [form[name] for name in names]


async def _exchange(s: AsyncSession, form: dict[str, str], settings: Settings) -> oauth.Tokens:
    (grant_type,) = _needed(form, "grant_type")
    if grant_type == "authorization_code":
        code, verifier, client_id, redirect_uri, resource = _needed(
            form, "code", "code_verifier", "client_id", "redirect_uri", "resource"
        )
        return await oauth.redeem_code(s, code=code, verifier=verifier, client_id=client_id, redirect_uri=redirect_uri,
                                       resource=resource, settings=settings)  # fmt: skip
    if grant_type == "refresh_token":
        value, client_id = _needed(form, "refresh_token", "client_id")
        if form.get("resource") not in (None, oauth.resource_url(settings)):
            raise oauth.InvalidGrantError
        return await oauth.refresh(s, refresh_token=value, client_id=client_id, settings=settings)
    raise _TokenRequestError("unsupported_grant_type")


async def _purge(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    try:
        async with sessionmaker() as s, s.begin():
            await oauth.purge_expired(s)
    except Exception as e:  # the next exchange purges again
        log.warning("oauth_purge_failed", exc_info=e)


@public.post("/oauth/token")
async def token(request: Request, settings: Settings = Depends(get_settings_dep)) -> JSONResponse:
    """Exchanges a code or a refresh token. What expired, of any grant, is purged once the answer is sent."""
    sessionmaker = request.app.state.sessionmaker
    try:
        form = await _form(request)
        async with sessionmaker() as s, s.begin():
            tokens = await _exchange(s, form, settings)
    except _TokenRequestError as e:
        return JSONResponse({"error": e.error}, status_code=400)
    except oauth.InvalidGrantError:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    body = {
        "access_token": tokens.access,
        "token_type": "Bearer",
        "expires_in": tokens.expires_in,
        "refresh_token": tokens.refresh,
        "scope": " ".join(tokens.scopes),
    }
    return JSONResponse(body, background=BackgroundTask(_purge, sessionmaker))


def _encodable(value: str) -> str:
    """Half a character, which JSON can carry, can't go in an address: its error is a ValueError, so a refusal."""
    value.encode()
    return value


class AuthorizeIn(BaseModel):
    """An authorization request, as the agent put it in the page's address. Only what an answer can't be sent without
    is required here: anything else missing is answered to the client."""

    client_id: str
    redirect_uri: str
    response_type: str | None = None
    code_challenge: str | None = None
    code_challenge_method: str | None = None
    resource: str | None = None
    scope: str | None = None
    state: Annotated[str, AfterValidator(_encodable)] | None = None


class DecisionIn(AuthorizeIn):
    decision: Literal["allow", "deny"]
    tenant_id: uuid.UUID | None = None  # needed to allow
    scopes: list[str] = []


async def _client(request: Request, body: AuthorizeIn, db: AsyncSession, user: User) -> oauth.Client:
    """The client, once its document and the redirect URI are good: from here on, an answer may go to that URI. Counts
    against the person's budget and commits `db`, which the caller doesn't use again."""
    within = await throttle.consume(db, "oauth_check", str(user.id), CHECKS_PER_WINDOW)
    await db.commit()  # counted whatever the answer; and no connection is held while the document is fetched
    if not within:
        raise HTTPException(429, detail={"error": "rate_limited"})
    try:
        client: oauth.Client = await request.app.state.oauth_clients(body.client_id)
    except InvalidClientError as e:
        raise HTTPException(400, detail={"error": "invalid_client", "reason": e.reason}) from None
    if not redirect_allowed(client, body.redirect_uri):
        raise HTTPException(400, detail={"error": "invalid_redirect_uri"})
    return client


def _error(body: AuthorizeIn, settings: Settings) -> str | None:
    """The OAuth error the client is answered with, if its request has one."""
    if body.response_type != "code":
        return "unsupported_response_type" if body.response_type else "invalid_request"
    if body.code_challenge_method != "S256" or not CHALLENGE.fullmatch(body.code_challenge or ""):
        return "invalid_request"
    if body.resource != oauth.resource_url(settings):
        return "invalid_target"
    if not SCOPES.keys() >= set((body.scope or "").split()):
        return "invalid_scope"
    return None


def _asked(body: AuthorizeIn) -> list[str]:
    """The scopes asked for, `read` always among them; all when none is named."""
    named = (body.scope or "").split() or list(SCOPES)
    return [scope for scope in SCOPES if scope == "read" or scope in named]


def answer_to(redirect_uri: str, state: str | None, issuer: str, **params: str) -> str:
    """The address that takes `params` back to the client, after any query its redirect URI has."""
    if state is not None:
        params["state"] = state
    separator = "?" if "?" not in redirect_uri else "" if redirect_uri[-1] in "?&" else "&"
    return redirect_uri + separator + urlencode(params | {"iss": issuer}, quote_via=quote, safe="")


def _redirect(body: AuthorizeIn, settings: Settings, **params: str) -> AuthorizeRedirectOut:
    return AuthorizeRedirectOut(redirect=answer_to(body.redirect_uri, body.state, settings.public_origin, **params))


def is_loopback(redirect_uri: str) -> bool:
    """Whether the answer goes to the person's own computer."""
    host = urlsplit(redirect_uri).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


@router.post("/oauth/authorize/check", response_model=AuthorizeRedirectOut | AuthorizeCheckOut)
async def check(
    body: AuthorizeIn,
    request: Request,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
    settings: Settings = Depends(get_settings_dep),
) -> AuthorizeRedirectOut | dict[str, Any]:
    """What the consent screen shows, or the address that takes the request's error back to the client."""
    client = await _client(request, body, db, user)
    error = _error(body, settings)
    if error is not None:
        return _redirect(body, settings, error=error)
    async with request.app.state.sessionmaker() as s, s.begin():
        second_factor = await has_second_factor(s, user.id)
        tenants = [
            {"id": str(tenant.id), "name": tenant.name, "role": role, "scopes": usable_scopes(role)}
            for tenant, role in await list_user_tenants(s, user.id)
        ]
    return {
        "client": {"name": client.name, "host": client.host},
        "redirect_host": oauth.shown_host(body.redirect_uri),
        "loopback": is_loopback(body.redirect_uri),
        "scopes": _asked(body),
        "tenants": tenants,
        "second_factor": second_factor,
    }


@router.post("/oauth/authorize", response_model=AuthorizeRedirectOut)
async def authorize(
    body: DecisionIn,
    request: Request,
    user: User = Depends(current_user),
    sess: AuthSession = Depends(active_session),
    db: AsyncSession = Depends(get_db, scope="function"),
    settings: Settings = Depends(get_settings_dep),
) -> AuthorizeRedirectOut:
    """Records the person's decision and returns the address that takes it to the client. Nothing the page was told by
    `check` is trusted: every check runs again."""
    client = await _client(request, body, db, user)
    error = _error(body, settings) or ("access_denied" if body.decision == "deny" else None)
    if error is not None:
        return _redirect(body, settings, error=error)
    async with request.app.state.sessionmaker() as s, s.begin():
        # Before the recent proof: a person with no second factor has none to prove.
        if not await has_second_factor(s, user.id):
            raise HTTPException(403, detail={"error": "second_factor_required"})
        ensure_fresh_reauth(sess, settings)
        roles = {tenant.id: role for tenant, role in await list_user_tenants(s, user.id)}
        if body.tenant_id is None or body.tenant_id not in roles:
            raise HTTPException(404, detail={"error": "not_found"})
        usable = usable_scopes(roles[body.tenant_id])
        try:
            code = await oauth.create_grant(
                s, tenant_id=body.tenant_id, user=user, session=sess, client=client, redirect_uri=body.redirect_uri,
                scopes=[scope for scope in _asked(body) if scope in body.scopes and scope in usable],
                challenge=body.code_challenge or "", settings=settings,
            )  # fmt: skip
        except oauth.NotAMemberError:
            raise HTTPException(404, detail={"error": "not_found"}) from None
        except oauth.SessionEndedError:  # while the consent was decided: the page goes back to sign-in
            raise HTTPException(401, detail={"error": "unauthenticated"}) from None
        except oauth.StepUpRequiredError:
            raise HTTPException(403, detail={"error": "step_up_required"}) from None
        except ValueError:  # a name, host or id that can't be shown as it is
            raise HTTPException(400, detail={"error": "invalid_client", "reason": "no_name"}) from None
    return _redirect(body, settings, code=code)


@router.get(
    "/t/{tenant_id}/oauth-grants",
    response_model=list[OAuthGrantOut],
    response_model_exclude_unset=True,
    dependencies=[Depends(session_principal)],
)
async def list_grants(
    everyone: bool = Query(default=False, alias="all"),
    ctx: TenantContext = Depends(require(P.TENANT_VIEW)),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> list[dict[str, Any]]:
    """The caller's connected apps in the tenant; with `all`, everyone's, each with its person."""
    if everyone and P.MEMBER_MANAGE not in ctx.permissions:
        raise ctx.refusal(P.MEMBER_MANAGE)
    grants = await oauth.grants(db, ctx.tenant_id, user_id=None if everyone else ctx.user.id)
    emails: dict[uuid.UUID, str] = {}
    if everyone:
        people = await db.execute(select(User.id, User.email).where(User.id.in_({g.user_id for g in grants})))
        emails = {user_id: email for user_id, email in people}
    return [
        {
            "id": str(g.id),
            "client": g.client_name,
            "client_host": g.client_host,
            "scopes": g.scopes,
            "created_at": g.created_at.isoformat(),
            "last_used_at": g.last_used_at.isoformat() if g.last_used_at else None,
            "expires_at": g.expires_at.isoformat(),
            "mine": g.user_id == ctx.user.id,
        }
        | ({"user_email": emails.get(g.user_id)} if everyone else {})
        for g in grants
    ]


@router.delete("/t/{tenant_id}/oauth-grants/{grant_id}", status_code=204, dependencies=[Depends(session_principal)])
async def disconnect(
    grant_id: uuid.UUID,
    ctx: TenantContext = Depends(require(P.TENANT_VIEW)),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Response:
    """Ends one of the caller's grants, or anyone's with `member.manage`."""
    owner = (
        await db.execute(
            select(OAuthGrant.user_id).where(OAuthGrant.id == grant_id, OAuthGrant.tenant_id == ctx.tenant_id)
        )
    ).scalar_one_or_none()
    permitted = owner == ctx.user.id or P.MEMBER_MANAGE in ctx.permissions
    if owner is None or not permitted or not await oauth.end_grant(db, grant_id, by=ctx.user.id, reason="disconnected"):
        raise HTTPException(404, detail={"error": "not_found"})
    return Response(status_code=204)
