# SPDX-License-Identifier: Apache-2.0
"""OAuth grants (the MCP design §7.4, §7.5): one person's consent for one agent in one tenant, under row-level security;
and its authorization codes and tokens, stored as digests only. Those two have no row-level security, as sessions have
none: a request presents one before its tenant is known."""

import uuid
from datetime import datetime

from sqlalchemy import ARRAY, DateTime, ForeignKey, ForeignKeyConstraint, LargeBinary, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from dewpoint.core.models.base import Base, UUIDPk


class OAuthGrant(UUIDPk, Base):
    __tablename__ = "oauth_grants"
    __table_args__ = (UniqueConstraint("id", "tenant_id", name="oauth_grants_id_tenant"),)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"))
    client_id: Mapped[str] = mapped_column(Text)  # the URL of the client's metadata document
    client_name: Mapped[str] = mapped_column(Text)
    client_host: Mapped[str] = mapped_column(Text)  # the host that published the document
    redirect_host: Mapped[str] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # null: the server ended it
    end_reason: Mapped[str | None] = mapped_column(Text)


class OAuthCode(UUIDPk, Base):
    """An authorization code and what it is bound to. Kept once used, until it expires: presented again, it ends its
    grant."""

    __tablename__ = "oauth_codes"
    __table_args__ = (  # a grant of its own tenant
        ForeignKeyConstraint(
            ["grant_id", "tenant_id"],
            ["oauth_grants.id", "oauth_grants.tenant_id"],
            name="oauth_codes_grant",
            ondelete="CASCADE",
        ),
    )
    digest: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    grant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    client_id: Mapped[str] = mapped_column(Text)
    redirect_uri: Mapped[str] = mapped_column(Text)
    challenge: Mapped[str] = mapped_column(Text)  # PKCE's, S256
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OAuthToken(UUIDPk, Base):
    """An access or a refresh token. A refresh token is kept as long as its grant, spent or not: presented again,
    it ends it."""

    __tablename__ = "oauth_tokens"
    __table_args__ = (  # a grant of its own tenant
        ForeignKeyConstraint(
            ["grant_id", "tenant_id"],
            ["oauth_grants.id", "oauth_grants.tenant_id"],
            name="oauth_tokens_grant",
            ondelete="CASCADE",
        ),
    )
    kind: Mapped[str] = mapped_column(Text)  # access | refresh
    digest: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    grant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # a refresh token's one use
