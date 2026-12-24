# SPDX-License-Identifier: Apache-2.0
from itertools import pairwise

from dewpoint.core.authz.permissions import ROLE_PERMISSIONS, SCOPES, P, scope_permissions, scopes_for


def test_role_hierarchy_is_monotonic() -> None:
    order = ["viewer", "operator", "editor", "admin", "owner"]
    for lower, higher in pairwise(order):
        assert ROLE_PERMISSIONS[lower] <= ROLE_PERMISSIONS[higher], (lower, higher)


def test_key_grants() -> None:
    assert P.CONNECTION_USE in ROLE_PERMISSIONS["editor"]
    assert P.CONNECTION_MANAGE not in ROLE_PERMISSIONS["editor"]
    assert P.MEMBER_MANAGE in ROLE_PERMISSIONS["admin"]
    assert P.AGENT_GRANT in ROLE_PERMISSIONS["admin"]
    assert P.RUN_START in ROLE_PERMISSIONS["operator"] and P.WORKFLOW_EDIT not in ROLE_PERMISSIONS["operator"]
    assert ROLE_PERMISSIONS["viewer"] == {P.TENANT_VIEW, P.WORKFLOW_VIEW, P.RUN_VIEW, P.CONNECTION_VIEW, P.MEMBER_VIEW}


def test_managing_triggers_is_an_editors() -> None:
    """Schedules and a CSV's saved default mapping (engine 2b spec §8, §14): editors and above."""
    assert P.TRIGGER_MANAGE in ROLE_PERMISSIONS["editor"] and P.TRIGGER_MANAGE not in ROLE_PERMISSIONS["operator"]


def test_the_scopes_are_these_three_in_this_order() -> None:
    assert list(SCOPES) == ["read", "draft", "run"]
    assert SCOPES == {
        "read": {P.TENANT_VIEW, P.WORKFLOW_VIEW, P.RUN_VIEW, P.CONNECTION_VIEW, P.MEMBER_VIEW},
        "draft": {P.WORKFLOW_EDIT, P.CONNECTION_USE},
        "run": {P.RUN_START, P.RUN_CANCEL},
    }


def test_a_grants_permissions_are_its_scopes_and_an_unknown_scope_adds_none() -> None:
    assert scope_permissions(["draft", "run"]) == SCOPES["draft"] | SCOPES["run"]
    assert scope_permissions([]) == scope_permissions(["publish"]) == frozenset()


def test_the_scopes_that_carry_a_permission() -> None:
    assert scopes_for(P.RUN_START) == ["run"]
    assert scopes_for(P.WORKFLOW_PUBLISH) == []
