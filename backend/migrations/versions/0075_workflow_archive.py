# SPDX-License-Identifier: Apache-2.0
"""Simplification 1.5: a workflow can be archived. `workflows.archived_at` is when; null on every workflow before
this one and on any that isn't archived. An archived workflow is disabled and left out of the list until restored.

Nullable, with no default (a catalog change only). No grant changes: the API holds SELECT and UPDATE on the table.
Online, one step. The downgrade drops the column: archived workflows show in the list again, still disabled."""

from alembic import op

from migrations.online import exists, online, step

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with online() as conn:
        step(conn, "0075 workflows.archived_at", "ALTER TABLE workflows ADD COLUMN archived_at timestamptz",
             done=exists("column", "archived_at", "workflows"))  # fmt: skip


def downgrade() -> None:
    op.execute("ALTER TABLE workflows DROP COLUMN archived_at")
