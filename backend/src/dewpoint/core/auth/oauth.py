# SPDX-License-Identifier: Apache-2.0
"""OAuth grants (the MCP design §7.4 to §7.6): a person's consent for an agent in one tenant, the code it answers with,
and the tokens the code is exchanged for. A code, an access token and a refresh token are stored as digests only and
appear in no error, log or audit entry.

Locks, in order: the tenant's row, the person's advisory lock (`person_lock`), the grant's row, then its codes and
tokens; the audit log's last. Whoever uses or ends a grant holds its row, so two uses of one value never both succeed.
Times are the database's."""

import base64
import hashlib
import hmac
import secrets
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NoReturn
from urllib.parse import urlsplit

from sqlalchemy import ColumnElement, and_, delete, exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from dewpoint.core.audit import service as audit
from dewpoint.core.authz.permissions import SCOPES
from dewpoint.core.config import Settings
from dewpoint.core.db import tenant_scope
from dewpoint.core.http import Principal
from dewpoint.core.models.identity import AuthSession, User
from dewpoint.core.models.oauth import OAuthCode, OAuthGrant, OAuthToken
from dewpoint.core.models.tenancy import Membership, Tenant

ACCESS_PREFIX, REFRESH_PREFIX = "dwpoa_", "dwpor_"  # tells a leaked value apart, for a person and a secret scanner
CODE_TTL = timedelta(seconds=60)
ACCESS_TTL = timedelta(hours=1)
REFRESH_IDLE = timedelta(days=30)
GRANT_TTL = timedelta(days=365)
TOUCH_EVERY = timedelta(minutes=1)
CLIENT_MAX = 100  # characters of a client's name, which is cut, and of its host, which is refused
PURGE_BATCH = 500
ENDED_PER_PURGE = 20  # each is audited, one at a time
REASONS = ("disconnected", "member_removed", "password_set", "passkey_required", "refresh_reuse", "code_reuse",
           "expired")  # fmt: skip


class NotAMemberError(Exception):
    """The person isn't an active member of the tenant."""


class SessionEndedError(Exception):
    """The session no longer stands for the person: revoked or expired since the request began, or never theirs."""


class StepUpRequiredError(Exception):
    """The tenant requires a passkey the session wasn't signed in with."""


class InvalidGrantError(Exception):
    """A code or a refresh token refused. It never says why."""


@dataclass(frozen=True)
class Client:
    """An agent, as the metadata document at its `id` (a URL) describes it; `host` published the document."""

    id: str
    name: str
    host: str
    redirect_uris: tuple[str, ...]


@dataclass(frozen=True, repr=False)  # no repr: it would print the tokens
class Tokens:
    access: str
    refresh: str
    expires_in: int
    scopes: tuple[str, ...]


def resource_url(settings: Settings) -> str:
    """The one resource a grant's tokens are for: the MCP endpoint."""
    return f"{settings.public_origin}/mcp"


def shown_host(url: str) -> str:
    """The host of a checked URL as a person is shown it: with its port, unless that is https's own, 443, or the URL is
    an http one, which is a loopback address whose port varies."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return host if parts.scheme == "http" or parts.port in (None, 443) else f"{host}:{parts.port}"


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _answers(verifier: str, challenge: str) -> bool:
    """PKCE, S256."""
    computed = base64.urlsafe_b64encode(_digest(verifier)).rstrip(b"=")
    return hmac.compare_digest(computed, challenge.encode())


def _live() -> ColumnElement[bool]:
    return and_(OAuthGrant.ended_at.is_(None), OAuthGrant.expires_at > func.statement_timestamp())


def _expired_code() -> ColumnElement[bool]:
    """A spent one. A code that expired unredeemed goes when its grant is ended (`purge_expired`)."""
    return and_(OAuthCode.expires_at <= func.statement_timestamp(), OAuthCode.used_at.is_not(None))


def _expired_token() -> ColumnElement[bool]:
    """An access token. A refresh token stays as long as its grant: presented at any time, a spent or an expired one
    must be known to end it."""
    return and_(OAuthToken.expires_at <= func.statement_timestamp(), OAuthToken.kind == "access")


async def _now(s: AsyncSession) -> datetime:
    now: datetime = (await s.execute(select(func.statement_timestamp()))).scalar_one()
    return now


async def person_lock(s: AsyncSession, user_id: uuid.UUID) -> None:
    """Held to the transaction's end by whoever makes a grant for the person, or ends theirs because of a change to
    their membership or sign-in: the change either finds the grant, or is seen by the consent, which refuses."""
    await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"dewpoint:oauth:{user_id}"})


async def create_grant(
    s: AsyncSession, *, tenant_id: uuid.UUID, user: User, session: AuthSession, client: Client, redirect_uri: str,
    scopes: Sequence[str], challenge: str, settings: Settings,
) -> str:  # fmt: skip
    """Records the consent `user` gave in `session` and returns its authorization code. The caller has checked the
    client, the redirect URI, and that a second factor was proven recently; the membership, the session and the
    tenant's passkey rule are read here, under the locks. `read` is part of every grant. Raises ValueError for a client
    whose name, host or id holds a control character, or whose host is too long: cut, it could read as another's."""
    if any(unicodedata.category(c) == "Cc" for c in client.name + client.host + client.id):
        raise ValueError("the client's name, host or id holds a control character")
    if len(client.host) > CLIENT_MAX:
        raise ValueError("the client's host is too long")
    await tenant_scope(s, tenant_id)
    require_passkey = (
        await s.execute(select(Tenant.require_passkey).where(Tenant.id == tenant_id).with_for_update(read=True))
    ).scalar_one_or_none()
    await person_lock(s, user.id)
    member = await s.execute(
        select(Membership.id)
        .join(User, User.id == Membership.user_id)
        .where(Membership.tenant_id == tenant_id, Membership.user_id == user.id, User.is_active)
    )
    if require_passkey is None or member.first() is None:
        raise NotAMemberError
    methods = (
        await s.execute(
            select(AuthSession.auth_methods).where(
                AuthSession.id == session.id,
                AuthSession.user_id == user.id,
                AuthSession.state == "active",
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > func.statement_timestamp(),
            )
        )
    ).scalar_one_or_none()
    if methods is None:
        raise SessionEndedError
    if require_passkey and "passkey" not in methods:
        raise StepUpRequiredError
    now = await _now(s)
    grant = OAuthGrant(
        tenant_id=tenant_id,
        user_id=user.id,
        client_id=client.id,
        client_name=client.name[:CLIENT_MAX],
        client_host=client.host,
        redirect_host=shown_host(redirect_uri),
        scopes=[scope for scope in SCOPES if scope == "read" or scope in scopes],
        created_at=now,
        expires_at=now + GRANT_TTL,
    )
    s.add(grant)
    await s.flush()
    code = secrets.token_urlsafe(32)
    s.add(OAuthCode(digest=_digest(code), grant_id=grant.id, tenant_id=tenant_id, user_id=user.id, client_id=client.id,
                    redirect_uri=redirect_uri, challenge=challenge, expires_at=now + CODE_TTL))  # fmt: skip
    await s.flush()
    await audit.record(s, tenant_id=tenant_id, actor_id=user.id, action="oauth.grant.create", target_type="oauth_grant",
                       target_id=str(grant.id), details=_facts(grant))  # fmt: skip
    return code


def _facts(grant: OAuthGrant) -> dict[str, object]:
    return {"client": grant.client_name, "client_id": grant.client_id, "scopes": list(grant.scopes)}


async def _locked(s: AsyncSession, grant_id: uuid.UUID, *, wait: bool = True) -> OAuthGrant | None:
    """The grant as it is now, its row held, unless it has ended; nor, without `wait`, when another transaction holds
    it. Under its tenant's scope."""
    query = select(OAuthGrant).where(OAuthGrant.id == grant_id, OAuthGrant.ended_at.is_(None))
    query = query.with_for_update(skip_locked=not wait)
    return (await s.execute(query.execution_options(populate_existing=True))).scalar_one_or_none()


async def _active(s: AsyncSession, user_id: uuid.UUID) -> User | None:
    """The person as the database has them now, unless deactivated."""
    query = select(User).where(User.id == user_id).execution_options(populate_existing=True)
    user = (await s.execute(query)).scalar_one_or_none()
    return user if user is not None and user.is_active else None


async def _end_and_refuse(s: AsyncSession, grant: OAuthGrant, reason: str) -> NoReturn:
    """Ends the grant and commits, so that the ending outlives the error the caller answers with."""
    await end_grant(s, grant.id, by=None, reason=reason)
    await s.commit()
    raise InvalidGrantError


async def _issue(s: AsyncSession, grant: OAuthGrant, now: datetime) -> Tokens:
    """A new pair, neither outliving the grant; the grant's expired values go."""
    await s.execute(delete(OAuthCode).where(OAuthCode.grant_id == grant.id, _expired_code()))
    await s.execute(delete(OAuthToken).where(OAuthToken.grant_id == grant.id, _expired_token()))
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    until = min(now + ACCESS_TTL, grant.expires_at)
    for kind, value, expires_at in (
        ("access", access, until),
        ("refresh", refresh, min(now + REFRESH_IDLE, grant.expires_at)),
    ):
        s.add(OAuthToken(kind=kind, digest=_digest(value), grant_id=grant.id, tenant_id=grant.tenant_id,
                         user_id=grant.user_id, expires_at=expires_at))  # fmt: skip
    await s.flush()
    return Tokens(access, refresh, int((until - now).total_seconds()), tuple(grant.scopes))


async def redeem_code(
    s: AsyncSession, *, code: str, verifier: str, client_id: str, redirect_uri: str, resource: str, settings: Settings
) -> Tokens:
    """Exchanges an authorization code, once, for a pair of tokens. Every refusal is InvalidGrantError; a code
    presented again ends its grant first, and that is committed here: the caller only answers."""
    digest = _digest(code)
    owner = (await s.execute(select(OAuthCode.tenant_id, OAuthCode.grant_id).where(OAuthCode.digest == digest))).first()
    if owner is None:
        raise InvalidGrantError
    await tenant_scope(s, owner.tenant_id)
    grant = await _locked(s, owner.grant_id)
    query = select(OAuthCode).where(OAuthCode.digest == digest).execution_options(populate_existing=True)
    row = (await s.execute(query)).scalar_one_or_none()  # read again, now that nobody else can be using it
    if grant is None or row is None:
        raise InvalidGrantError
    if row.used_at is not None:
        await _end_and_refuse(s, grant, "code_reuse")
    now = await _now(s)
    bound = (
        _answers(verifier, row.challenge)
        and (client_id, redirect_uri) == (row.client_id, row.redirect_uri)
        and resource == resource_url(settings)
    )
    if not bound or now >= min(row.expires_at, grant.expires_at) or await _active(s, grant.user_id) is None:
        raise InvalidGrantError
    row.used_at = now
    return await _issue(s, grant, now)


async def refresh(s: AsyncSession, *, refresh_token: str, client_id: str, settings: Settings) -> Tokens:
    """Exchanges a refresh token, once, for a new pair. Every refusal is InvalidGrantError; a token presented again, or
    one that expired, ends its grant first, and that is committed here: the caller only answers."""
    digest = _digest(refresh_token)
    mine = and_(OAuthToken.digest == digest, OAuthToken.kind == "refresh")
    owner = (await s.execute(select(OAuthToken.tenant_id, OAuthToken.grant_id).where(mine))).first()
    if owner is None:
        raise InvalidGrantError
    await tenant_scope(s, owner.tenant_id)
    grant = await _locked(s, owner.grant_id)
    query = select(OAuthToken).where(mine).execution_options(populate_existing=True)
    row = (await s.execute(query)).scalar_one_or_none()  # read again, now that nobody else can be using it
    if grant is None or row is None:
        raise InvalidGrantError
    if row.used_at is not None:
        await _end_and_refuse(s, grant, "refresh_reuse")
    now = await _now(s)
    if now >= min(row.expires_at, grant.expires_at):
        await _end_and_refuse(s, grant, "expired")
    if client_id != grant.client_id or await _active(s, grant.user_id) is None:
        raise InvalidGrantError
    row.used_at = now
    return await _issue(s, grant, now)


async def resolve(s: AsyncSession, access_token: str) -> Principal | None:
    """Whom an access token acts as, read from the database on every call; None for an unknown or expired one, one
    whose grant ended, or one whose person is inactive. Leaves the transaction in the grant's tenant."""
    if not access_token.startswith(ACCESS_PREFIX):
        return None
    now = func.statement_timestamp()
    owner = (
        await s.execute(
            select(OAuthToken.tenant_id, OAuthToken.grant_id).where(
                OAuthToken.digest == _digest(access_token), OAuthToken.kind == "access", OAuthToken.expires_at > now
            )
        )
    ).first()
    if owner is None:
        return None
    await tenant_scope(s, owner.tenant_id)
    stale = or_(OAuthGrant.last_used_at.is_(None), OAuthGrant.last_used_at <= now - TOUCH_EVERY)
    query = select(OAuthGrant, stale).where(OAuthGrant.id == owner.grant_id, _live())
    found = (await s.execute(query.execution_options(populate_existing=True))).one_or_none()
    if found is None:
        return None
    grant, touch = found
    user = await _active(s, grant.user_id)
    if user is None:
        return None
    if touch:  # which waits for whoever holds the grant, and finds it ended if they ended it
        touched = await s.execute(
            update(OAuthGrant)
            .where(OAuthGrant.id == grant.id, _live())
            .values(last_used_at=now)
            .returning(OAuthGrant.id)
            .execution_options(synchronize_session=False)
        )
        if touched.first() is None:
            return None
    return Principal(user=user, kind="oauth", grant_id=grant.id, tenant_id=grant.tenant_id, scopes=tuple(grant.scopes),
                     client=grant.client_name[:CLIENT_MAX])  # fmt: skip


async def end_grant(s: AsyncSession, grant_id: uuid.UUID, *, by: uuid.UUID | None, reason: str) -> bool:
    """Ends the grant, deletes its codes and tokens, and audits it, once: False when it had already ended. Under its
    tenant's scope. `by` is the person who ended it; None when the server did."""
    if reason not in REASONS:
        raise ValueError(f"no such reason: {reason}")
    grant = await _locked(s, grant_id)
    if grant is None:
        return False
    grant.ended_at, grant.ended_by, grant.end_reason = await _now(s), by, reason
    await s.flush()
    for table in (OAuthCode, OAuthToken):
        await s.execute(delete(table).where(table.grant_id == grant.id))
    await audit.record(s, tenant_id=grant.tenant_id, actor_id=by, action="oauth.grant.revoke",
                       target_type="oauth_grant", target_id=str(grant.id),
                       details=_facts(grant) | {"reason": reason})  # fmt: skip
    return True


async def end_grants_of(
    s: AsyncSession, *, tenant_id: uuid.UUID, user_id: uuid.UUID | None = None, by: uuid.UUID | None, reason: str
) -> int:
    """Ends every grant of the tenant, or of one person in it; how many. Under the tenant's scope, before anything of
    the tenant's is audited: every grant's row is held before the first ending takes the audit log's lock, which a
    grant ended elsewhere meanwhile takes after its row."""
    query = select(OAuthGrant.id).where(OAuthGrant.tenant_id == tenant_id, OAuthGrant.ended_at.is_(None))
    if user_id is not None:
        query = query.where(OAuthGrant.user_id == user_id)
    ids = list((await s.execute(query.order_by(OAuthGrant.id).with_for_update())).scalars())
    return sum([await end_grant(s, grant_id, by=by, reason=reason) for grant_id in ids])


async def grants(s: AsyncSession, tenant_id: uuid.UUID, *, user_id: uuid.UUID | None) -> list[OAuthGrant]:
    """The tenant's grants an agent can still use, or one person's, newest first: their code can be redeemed, or their
    refresh token used. Under the tenant's scope."""
    now = func.statement_timestamp()
    redeemable = exists().where(
        OAuthCode.grant_id == OAuthGrant.id, OAuthCode.used_at.is_(None), OAuthCode.expires_at > now
    )
    refreshable = exists().where(
        OAuthToken.grant_id == OAuthGrant.id,
        OAuthToken.kind == "refresh",
        OAuthToken.used_at.is_(None),
        OAuthToken.expires_at > now,
    )
    query = select(OAuthGrant).where(OAuthGrant.tenant_id == tenant_id, _live(), or_(redeemable, refreshable))
    if user_id is not None:
        query = query.where(OAuthGrant.user_id == user_id)
    return list((await s.execute(query.order_by(OAuthGrant.created_at.desc(), OAuthGrant.id.desc()))).scalars())


async def _end_unredeemed(s: AsyncSession, limit: int) -> int:
    """Ends up to `limit` grants whose code expired unredeemed: no token of theirs was ever made. Tenant by tenant in
    id order, as every transaction that takes several tenants' audit locks does; a grant another transaction holds is
    left for the next purge. Clears the transaction's scope."""
    unredeemed = and_(OAuthCode.used_at.is_(None), OAuthCode.expires_at <= func.statement_timestamp())
    oldest = select(OAuthCode.tenant_id, OAuthCode.grant_id).where(unredeemed).order_by(OAuthCode.expires_at)
    ended = 0
    for tenant_id, grant_id in sorted(tuple(r) for r in await s.execute(oldest.limit(limit))):
        await tenant_scope(s, tenant_id)
        if await _locked(s, grant_id, wait=False) is None:
            continue
        still = await s.execute(select(OAuthCode.id).where(OAuthCode.grant_id == grant_id, unredeemed))
        if still.first() is not None:  # not redeemed in its last moment, before the row was held
            ended += await end_grant(s, grant_id, by=None, reason="expired")
    await tenant_scope(s, None)
    return ended


async def purge_expired(s: AsyncSession, limit: int = PURGE_BATCH) -> int:
    """Ends grants whose code expired unredeemed, then deletes up to `limit` spent codes and as many access tokens that
    expired, of any grant; how many in all. In a transaction of its own: it changes tenant, and it holds audit locks
    that a caller already holding a grant could be waited on for."""
    done = await _end_unredeemed(s, min(limit, ENDED_PER_PURGE))
    for table, expired in ((OAuthCode, _expired_code()), (OAuthToken, _expired_token())):
        chosen = select(table.id).where(expired).order_by(table.expires_at).limit(limit)
        ids = list((await s.execute(chosen.with_for_update(skip_locked=True))).scalars())
        await s.execute(delete(table).where(table.id.in_(ids)))
        done += len(ids)
    return done
