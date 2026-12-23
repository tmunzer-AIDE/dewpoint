# SPDX-License-Identifier: Apache-2.0
"""A tenant's audit log, newest first, read with `audit.view`: paged by `before_seq`, each entry with its actor's
email while that account exists."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dewpoint.apps.api.responses import AuditEntryOut
from dewpoint.core.authz.permissions import P
from dewpoint.core.http import TenantContext, get_db, require
from dewpoint.core.models.audit import AuditEntry
from dewpoint.core.models.identity import User

router = APIRouter(prefix="/api/v1/t/{tenant_id}/audit", tags=["audit"])


@router.get("", response_model=list[AuditEntryOut])
async def list_audit(
    before_seq: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    action: str | None = Query(None, min_length=1, max_length=64),
    ctx: TenantContext = Depends(require(P.AUDIT_VIEW)),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> list[dict[str, object]]:
    """`action` keeps the entries of exactly that action. An actor who was removed from the tenant is still named:
    the account exists. One whose account is gone has a null `actor_email`."""
    q = select(AuditEntry).where(AuditEntry.tenant_id == ctx.tenant_id).order_by(AuditEntry.seq.desc()).limit(limit)
    if before_seq:
        q = q.where(AuditEntry.seq < before_seq)
    if action is not None:
        q = q.where(AuditEntry.action == action)
    entries = (await db.execute(q)).scalars().all()
    actors = {e.actor_id for e in entries if e.actor_id is not None}
    emails: dict[object, str] = {}
    if actors:  # the page's actors, in one query
        found = await db.execute(select(User.id, User.email).where(User.id.in_(actors)))
        emails = {user_id: email for user_id, email in found.all()}
    return [
        {
            "seq": e.seq,
            "at": e.created_at.isoformat(),
            "actor_id": str(e.actor_id) if e.actor_id else None,
            "actor_email": emails.get(e.actor_id),
            "action": e.action,
            "target_type": e.target_type,
            "target_id": e.target_id,
            "details": e.details,
        }
        for e in entries
    ]
