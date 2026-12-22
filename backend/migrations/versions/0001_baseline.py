# SPDX-License-Identifier: Apache-2.0
"""The whole schema, in one revision: the group roles, then `migrations/baseline.sql`.

Until the first release there is this revision alone: a schema change edits `baseline.sql`, and a development database
is recreated. The roles are the cluster's, so they are made here, where a dump of one database can't carry them; a
deployment's logins are made in each role by its own setup (`deploy/compose/initdb`)."""

from pathlib import Path

from alembic import op
from sqlalchemy.util import await_only

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

ROLES = (
    "dewpoint_admin",
    "dewpoint_api",
    "dewpoint_auditor",
    "dewpoint_dispatch",
    "dewpoint_ingress",
    "dewpoint_recovery",
    "dewpoint_retention",
    "dewpoint_start_check",
    "dewpoint_worker",
)
BASELINE = Path(__file__).parents[1] / "baseline.sql"


def upgrade() -> None:
    for role in ROLES:
        op.execute(
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
            f"THEN CREATE ROLE {role} NOLOGIN; END IF; END $$"
        )
    # The file is many statements: sent as one simple query on the driver's own connection, inside this migration's
    # transaction, where a prepared statement would take only the first.
    raw = op.get_bind().connection.driver_connection
    await_only(raw.execute(BASELINE.read_text()))  # type: ignore[union-attr]


def downgrade() -> None:
    raise NotImplementedError("the baseline has no downgrade: recreate the database")
