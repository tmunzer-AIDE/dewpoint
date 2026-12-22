# SPDX-License-Identifier: Apache-2.0
"""Bounded retry: an item's consecutive unexpected failures for one kind of the dispatcher's work."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, PrimaryKeyConstraint, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from dewpoint.core.models.base import Base


class WorkFailure(Base):
    __tablename__ = "work_failures"
    __table_args__ = (PrimaryKeyConstraint("tenant_id", "item_id", "kind", name="work_failures_pkey"),)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32))
    item_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    errors: Mapped[int] = mapped_column(Integer)
    last_error: Mapped[str] = mapped_column(String(100))  # its type, never its text
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    held_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # held: no pass takes it again
