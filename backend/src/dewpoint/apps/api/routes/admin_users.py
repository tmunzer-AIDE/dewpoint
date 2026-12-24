# SPDX-License-Identifier: Apache-2.0
"""Local accounts, for platform admins: listed, created, and given a new password."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dewpoint.apps.api.responses import UserOut
from dewpoint.core.audit.service import record
from dewpoint.core.auth.users import (
    Email,
    EmailTakenError,
    PasswordPolicyError,
    create_user,
    set_password,
)
from dewpoint.core.config import Settings
from dewpoint.core.http import (
    active_session,
    ensure_fresh_reauth,
    get_db,
    get_settings_dep,
    require_platform_admin,
)
from dewpoint.core.models.identity import AuthSession, User

router = APIRouter(prefix="/api/v1/admin/users", tags=["admin"])


class UserIn(BaseModel):
    email: Email
    password: str = Field(min_length=1, max_length=1024)


class PasswordSetIn(BaseModel):
    password: str = Field(min_length=1, max_length=1024)


def _out(user: User) -> dict[str, object]:
    return {
        "id": str(user.id),
        "email": user.email,
        "is_platform_admin": user.is_platform_admin,
        "created_at": user.created_at.isoformat(),
    }


@router.get("", response_model=list[UserOut], dependencies=[Depends(require_platform_admin)])
async def list_users(db: AsyncSession = Depends(get_db, scope="function")) -> list[dict[str, object]]:
    rows = await db.execute(select(User).order_by(func.lower(User.email)))
    return [_out(u) for u in rows.scalars()]


@router.post("", status_code=201, response_model=UserOut)
async def create(
    body: UserIn, admin: User = Depends(require_platform_admin), db: AsyncSession = Depends(get_db, scope="function")
) -> dict[str, object]:
    """Create a local account. The new user must enroll MFA at first sign-in."""
    try:
        user = await create_user(db, email=body.email, password=body.password)
    except PasswordPolicyError as e:
        raise HTTPException(422, detail={"error": "password_policy", "violations": e.violations}) from None
    except EmailTakenError:
        raise HTTPException(409, detail={"error": "email_taken"}) from None
    await record(
        db, tenant_id=None, actor_id=admin.id, action="user.create", target_type="user", target_id=str(user.id)
    )
    await db.refresh(user)  # its creation time, set by the database
    return _out(user)


@router.post("/{user_id}/password", status_code=204)
async def set_user_password(
    user_id: uuid.UUID,
    body: PasswordSetIn,
    admin: User = Depends(require_platform_admin),
    sess: AuthSession = Depends(active_session),
    db: AsyncSession = Depends(get_db, scope="function"),
    settings: Settings = Depends(get_settings_dep),
) -> Response:
    """A new password for a user who lost theirs, by an admin who proved a second factor just now. Every session of
    that user ends, and every agent they connected is disconnected. Their second factor is untouched, so the new
    password alone signs in no one who has enrolled one; a user who never enrolled is asked to at their next sign-in,
    as after their account was created. An admin's own password changes only where the current one is asked for
    (`POST /auth/password`)."""
    ensure_fresh_reauth(sess, settings)
    if user_id == admin.id:
        raise HTTPException(409, detail={"error": "own_password"})
    try:
        user = await set_password(db, user_id, body.password, by=admin.id)
    except PasswordPolicyError as e:
        raise HTTPException(422, detail={"error": "password_policy", "violations": e.violations}) from None
    if user is None:
        raise HTTPException(404, detail={"error": "not_found"})
    await record(
        db, tenant_id=None, actor_id=admin.id, action="user.password_set", target_type="user", target_id=str(user.id)
    )
    return Response(status_code=204)
