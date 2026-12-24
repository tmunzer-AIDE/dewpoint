# SPDX-License-Identifier: Apache-2.0
from collections.abc import Iterable
from enum import StrEnum


class P(StrEnum):
    TENANT_VIEW = "tenant.view"
    TENANT_MANAGE = "tenant.manage"
    MEMBER_VIEW = "member.view"
    MEMBER_MANAGE = "member.manage"
    CONNECTION_VIEW = "connection.view"
    CONNECTION_USE = "connection.use"
    CONNECTION_MANAGE = "connection.manage"
    AUDIT_VIEW = "audit.view"
    WORKFLOW_VIEW = "workflow.view"
    WORKFLOW_EDIT = "workflow.edit"
    WORKFLOW_PUBLISH = "workflow.publish"
    RUN_START = "run.start"
    RUN_VIEW = "run.view"
    RUN_CANCEL = "run.cancel"  # a queued request at once, a running run through the dispatcher (2b §7.7)
    TRIGGER_MANAGE = "trigger.manage"  # schedules, a CSV's saved default mapping (2b §8, §14)
    APPROVAL_DECIDE = "approval.decide"
    AGENT_GRANT = "agent.grant"


_VIEWER = frozenset({P.TENANT_VIEW, P.WORKFLOW_VIEW, P.RUN_VIEW, P.CONNECTION_VIEW, P.MEMBER_VIEW})
_OPERATOR = _VIEWER | {P.RUN_START, P.RUN_CANCEL, P.APPROVAL_DECIDE}
_EDITOR = _OPERATOR | {P.WORKFLOW_EDIT, P.WORKFLOW_PUBLISH, P.CONNECTION_USE, P.TRIGGER_MANAGE}
_ADMIN = _EDITOR | {
    P.TENANT_MANAGE,
    P.MEMBER_MANAGE,
    P.CONNECTION_MANAGE,
    P.AUDIT_VIEW,
    P.AGENT_GRANT,
}

ROLE_PERMISSIONS: dict[str, frozenset[P]] = {
    "viewer": _VIEWER,
    "operator": _OPERATOR,
    "editor": _EDITOR,
    "admin": _ADMIN,
    "owner": _ADMIN,
}

# What a person may let an agent do, by OAuth scope, in the order they are shown. No scope carries any other permission:
# an agent never publishes, nor manages connections, triggers, members or the tenant, whatever the person's role.
SCOPES: dict[str, frozenset[P]] = {
    "read": frozenset({P.TENANT_VIEW, P.WORKFLOW_VIEW, P.RUN_VIEW, P.CONNECTION_VIEW, P.MEMBER_VIEW}),
    "draft": frozenset({P.WORKFLOW_EDIT, P.CONNECTION_USE}),
    "run": frozenset({P.RUN_START, P.RUN_CANCEL}),
}


def scope_permissions(scopes: Iterable[str]) -> frozenset[P]:
    """What `scopes` carry together; one that isn't in SCOPES carries nothing."""
    return frozenset(p for scope in scopes for p in SCOPES.get(scope, ()))


def scopes_for(permission: P) -> list[str]:
    """The scopes that carry `permission`: none for what no agent may do."""
    return [scope for scope, carried in SCOPES.items() if permission in carried]
