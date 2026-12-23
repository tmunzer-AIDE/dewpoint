# SPDX-License-Identifier: Apache-2.0
"""Admission's queue (engine 2b spec §7): one row per run request, the intent itself, under row-level security; the
slots a tenant's running root runs hold; its limits row; and the current build as the dispatcher last read it."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from dewpoint.core.models.base import Base

SOURCES = ("manual", "rerun", "schedule", "webhook", "dev")
STATUSES = ("queued", "starting", "started", "cancelled", "refused", "dead")
TERMINAL = ("cancelled", "refused", "dead")  # a started request's run carries on: its own status says when it ends


class RunRequest(Base):
    """A request to run a workflow, frozen on its version (§7.1). Its id is the run's once it starts. The trigger isn't
    here: it's an envelope in `run_inputs`, encrypted, beside the claims it holds handles to (revision 7)."""

    __tablename__ = "run_requests"
    __table_args__ = (  # a workflow and a version of the request's own tenant (#35); an envelope it owns (revision 7)
        UniqueConstraint("tenant_id", "idempotency_key", name="run_requests_idempotency"),
        ForeignKeyConstraint(
            ["workflow_id", "tenant_id"], ["workflows.id", "workflows.tenant_id"], name="run_requests_workflow"
        ),
        ForeignKeyConstraint(
            ["workflow_version_id", "workflow_id", "tenant_id"],
            ["workflow_versions.id", "workflow_versions.workflow_id", "workflow_versions.tenant_id"],
            name="run_requests_version",
        ),
        ForeignKeyConstraint(  # or a draft snapshot of it (B8): exactly one of the two, but a refusal may have neither
            ["draft_snapshot_id", "workflow_id", "tenant_id"],
            ["draft_snapshots.id", "draft_snapshots.workflow_id", "draft_snapshots.tenant_id"],
            name="run_requests_draft",
        ),
        ForeignKeyConstraint(
            ["envelope_id", "tenant_id", "id", "envelope_role"],
            ["run_inputs.id", "run_inputs.tenant_id", "run_inputs.owner_run_id", "run_inputs.role"],
            name="run_requests_envelope",
            ondelete="RESTRICT",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"))
    workflow_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    workflow_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    source: Mapped[str] = mapped_column(String(16))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    mode: Mapped[str] = mapped_column(String(16))
    idempotency_key: Mapped[str] = mapped_column(String(255))
    digest: Mapped[bytes] = mapped_column(LargeBinary)
    digest_key_version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_tried_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # its last try
    starting_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # when it last became starting
    start_request_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # every start of it carries it
    sends: Mapped[int] = mapped_column(Integer, server_default=text("0"))  # its start sends, counted before each
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # the reconciler's last look
    envelope_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    envelope_role: Mapped[str] = mapped_column(String(16), server_default="envelope")  # its envelope key's constant
    # A draft simulation's (B8; the simulation design §6.1): the snapshot it runs, the step it runs alone (S2), the
    # draft revision it was admitted at, and the checks admission reported without refusing.
    draft_snapshot_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    target_step_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    draft_revision: Mapped[int | None] = mapped_column(Integer)
    admission_checks: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    # Whether whoever asked confirmed that the targeted step writes for real: true only for a draft's live step.
    write_confirmed: Mapped[bool] = mapped_column(Boolean, server_default=false())
    # Where it came from, in plain ids (editor 4e-1; the runs design §4.3): the run a re-run repeats, and the schedule
    # or webhook endpoint it came from. Null on every request before migration 0073.
    rerun_of: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # The OAuth grant an agent asked through for `actor_id`, and the agent's name: the grant's row may go first.
    oauth_grant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    oauth_client: Mapped[str | None] = mapped_column(Text)


class TenantRunLimits(Base):
    """A tenant's limits row: its lock serializes the tenant's slot reservations (§7.5)."""

    __tablename__ = "tenant_run_limits"
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True)
    max_concurrent: Mapped[int | None] = mapped_column(SmallInteger)  # none: the platform's default


class RunSlot(Base):
    """One running root run's slot (§7.5): reserved at dispatch, released by the run's end write."""

    __tablename__ = "run_slots"
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"))
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CurrentBuild(Base):
    """The deployment's current build as the dispatcher last read it from Temporal, and when (the owner's ruling):
    admission's ABI check, which fails closed when it's missing or stale."""

    __tablename__ = "current_build"
    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    build_id: Mapped[str] = mapped_column(Text)
    engine_abi: Mapped[int] = mapped_column(Integer)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
