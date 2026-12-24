# SPDX-License-Identifier: Apache-2.0
"""What a request may do is read from its context's `permissions`, which an agent's scopes limit: a role's own set is
looked up only where that context is built, and where a member's role is itself the subject. An agent's refusal names a
scope only when scopes would be enough."""

import uuid
from pathlib import Path

import pytest

import dewpoint
from dewpoint.core.authz.permissions import P, scope_permissions
from dewpoint.core.http import Principal, TenantContext
from dewpoint.core.models.identity import User

SRC = Path(dewpoint.__file__).parent
ALLOWED = {"core/http.py", "core/tenancy/service.py"}


def test_a_roles_permissions_are_looked_up_in_two_files_only() -> None:
    found = {
        path.relative_to(SRC).as_posix() for path in SRC.rglob("*.py") if "ROLE_PERMISSIONS[" in path.read_text("utf-8")
    }
    assert found == ALLOWED


@pytest.mark.parametrize(
    ("needed", "says"),
    [
        ((P.WORKFLOW_VIEW, P.WORKFLOW_EDIT, P.RUN_START), {"reason": "scope", "scopes": ["draft", "run"]}),
        ((P.MEMBER_MANAGE,), {"reason": "not_for_agents"}),
        ((P.WORKFLOW_EDIT, P.MEMBER_MANAGE), {"reason": "not_for_agents"}),
        ((P.MEMBER_MANAGE, P.WORKFLOW_EDIT), {"reason": "not_for_agents"}),
    ],
)
def test_an_agent_is_told_of_a_scope_only_when_scopes_would_be_enough(needed, says) -> None:
    user, tenant = User(id=uuid.uuid4()), uuid.uuid4()
    agent = Principal(user=user, kind="oauth", grant_id=uuid.uuid4(), tenant_id=tenant, scopes=("read",))
    ctx = TenantContext(tenant, user, "owner", agent, scope_permissions(agent.scopes))
    assert ctx.refusal(*needed).detail == {"error": "forbidden"} | says
