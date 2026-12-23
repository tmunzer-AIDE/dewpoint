# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import UTC, datetime
from typing import Annotated

from pydantic import StringConstraints
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dewpoint.core.auth.oauth import end_grants_of, person_lock
from dewpoint.core.auth.passwords import hash_password, policy_violations
from dewpoint.core.auth.sessions import revoke_all
from dewpoint.core.db import tenant_scope, user_scope
from dewpoint.core.models.identity import User
from dewpoint.core.models.tenancy import Membership

# Deliberately lenient: self-hosted customers use internal/special-use domains (.local, .internal, .test)
# that RFC-strict validators reject. Uniqueness is case-insensitive (see ix_users_email_lower).
Email = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
]


class PasswordPolicyError(ValueError):
    def __init__(self, violations: list[str]) -> None:
        super().__init__("password policy")
        self.violations = violations


class EmailTakenError(ValueError):
    pass


async def get_user_by_email(s: AsyncSession, email: str) -> User | None:
    return (await s.execute(select(User).where(func.lower(User.email) == email.lower()))).scalar_one_or_none()


async def locked_user(s: AsyncSession, user_id: uuid.UUID, *, shared: bool = False) -> User | None:
    """The account as it is now, its row locked to this transaction's end. A password change takes the lock whole; a
    sign-in takes it shared (`shared`), so sign-ins don't wait for each other. Either way a sign-in and a password
    change never overlap: the sign-in sees the new password and is refused, or its session exists when the change
    ends the account's sessions."""
    query = select(User).where(User.id == user_id).with_for_update(read=shared)
    return (await s.execute(query.execution_options(populate_existing=True))).scalar_one_or_none()


async def create_user(s: AsyncSession, *, email: str, password: str, platform_admin: bool = False) -> User:
    if v := policy_violations(password, email):
        raise PasswordPolicyError(v)
    if await get_user_by_email(s, email):
        raise EmailTakenError(email)
    user = User(
        email=email.strip(),
        password_hash=hash_password(password),
        is_platform_admin=platform_admin,
        password_changed_at=datetime.now(UTC),
    )
    s.add(user)
    await s.flush()
    return user


async def set_password(s: AsyncSession, user_id: uuid.UUID, password: str, *, by: uuid.UUID | None) -> User | None:
    """A new password set for the user by someone else (`by`, an administrator; None, the CLI): every session of theirs
    ends, and every OAuth grant, in every tenant. Their second factor stays as it is, so the password alone signs no
    one in. The account, locked to the transaction's end, or None when there is none. Call it before auditing anything;
    it leaves the transaction in no tenant's scope."""
    await person_lock(s, user_id)  # before the account's row, which a consent holding this lock takes a share of
    user = await locked_user(s, user_id)
    if user is None:
        return None
    if v := policy_violations(password, user.email):
        raise PasswordPolicyError(v)
    user.password_hash, user.password_changed_at = hash_password(password), datetime.now(UTC)
    await revoke_all(s, user.id)
    await s.flush()
    await user_scope(s, user.id)
    theirs = select(Membership.tenant_id).where(Membership.user_id == user.id)
    for tenant_id in sorted((await s.execute(theirs)).scalars()):  # in id order, as the audit logs' locks are taken
        await tenant_scope(s, tenant_id)
        await end_grants_of(s, tenant_id=tenant_id, user_id=user.id, by=by, reason="password_set")
    await tenant_scope(s, None)
    return user
