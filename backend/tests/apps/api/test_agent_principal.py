# SPDX-License-Identifier: Apache-2.0
"""A request that acts through an OAuth grant: as the person who approved it, in the grant's tenant, limited to the
grant's scopes. It reaches the tenant's routes and the three catalogues, never a route that needs a session; a refusal
says whether another scope would help. An agent's token itself is refused everywhere under /api/."""

import uuid
from typing import Any

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import text

from dewpoint.apps.api.openapi import schema
from dewpoint.core.auth.users import create_user
from dewpoint.core.authz.permissions import P
from dewpoint.core.http import TenantContext, active_session, agent_principal, get_db, require
from dewpoint.core.models.identity import User
from tests.apps.api.helpers import PW, as_agent, session_client
from tests.apps.api.test_run_requests_api import as_role, keyed_app
from tests.apps.api.test_simulations_api import headers, live, reading, ready, writing
from tests.apps.api.test_simulations_api import url as simulations_url
from tests.apps.api.test_webhooks_api import KEY, _events, made, tenant
from tests.apps.api.test_webhooks_api import url as tenant_url

pytestmark = pytest.mark.usefixtures("development_deployment")
__all__ = ["keyed_app", "reading", "ready", "tenant", "writing"]  # other tests' fixtures

READ, DRAFT, RUN = "read", "draft", "run"
ALL = (READ, DRAFT, RUN)
NOT_FOR_AGENTS = None
SESSION = ("session",)  # not reachable by an agent: answered as if not signed in
T = "/api/v1/t/{tenant_id}"
WF = T + "/workflows/{workflow_id}"
CATALOGUES = ("/api/v1/node-types", "/api/v1/trigger-types", "/api/v1/connection-types")

SESSION_ONLY = {
    ("GET", "/health/live"),
    ("GET", "/health/ready"),
    ("POST", "/api/v1/auth/login"),
    ("GET", "/api/v1/auth/session"),
    ("POST", "/api/v1/auth/logout"),
    ("POST", "/api/v1/auth/password"),
    ("POST", "/api/v1/auth/mfa/totp"),
    ("POST", "/api/v1/auth/mfa/recovery"),
    ("POST", "/api/v1/auth/mfa/totp/enroll"),
    ("POST", "/api/v1/auth/mfa/totp/reauth"),
    ("POST", "/api/v1/auth/mfa/totp/confirm"),
    ("GET", "/api/v1/auth/passkeys"),
    ("POST", "/api/v1/auth/passkeys/register/options"),
    ("POST", "/api/v1/auth/passkeys/register/verify"),
    ("POST", "/api/v1/auth/passkeys/login/options"),
    ("POST", "/api/v1/auth/passkeys/login/verify"),
    ("POST", "/api/v1/auth/passkeys/mfa/options"),
    ("POST", "/api/v1/auth/passkeys/mfa/verify"),
    ("POST", "/api/v1/auth/passkeys/stepup/options"),
    ("POST", "/api/v1/auth/passkeys/stepup/verify"),
    ("GET", "/api/v1/tenants"),
    ("POST", "/api/v1/tenants"),
    ("GET", "/api/v1/admin/users"),
    ("POST", "/api/v1/admin/users"),
    ("POST", "/api/v1/admin/users/{user_id}/password"),
    ("POST", "/api/v1/oauth/authorize/check"),
    ("POST", "/api/v1/oauth/authorize"),
}

# The scopes each tenant route needs, that no agent may call it, or that it takes a session.
SCOPE_TABLE: dict[tuple[str, str], tuple[str, ...] | None] = {
    ("GET", T): (READ,),
    ("PATCH", T): NOT_FOR_AGENTS,
    ("GET", T + "/members"): (READ,),
    ("POST", T + "/members"): NOT_FOR_AGENTS,
    ("PATCH", T + "/members/{user_id}"): NOT_FOR_AGENTS,
    ("DELETE", T + "/members/{user_id}"): NOT_FOR_AGENTS,
    ("GET", T + "/audit"): NOT_FOR_AGENTS,
    ("GET", T + "/connections"): (READ,),
    ("POST", T + "/connections"): NOT_FOR_AGENTS,
    ("GET", T + "/connections/{connection_id}"): (READ,),
    ("PATCH", T + "/connections/{connection_id}"): NOT_FOR_AGENTS,
    ("DELETE", T + "/connections/{connection_id}"): NOT_FOR_AGENTS,
    ("POST", T + "/connections/{connection_id}/verify"): NOT_FOR_AGENTS,
    ("POST", T + "/node-types/{ref}/options"): (DRAFT,),
    ("GET", T + "/workflows"): (READ,),
    ("POST", T + "/workflows"): (DRAFT,),
    ("POST", T + "/workflows/import"): (DRAFT,),
    ("GET", WF): (READ,),
    ("PATCH", WF): NOT_FOR_AGENTS,
    ("PUT", WF + "/draft"): (DRAFT,),
    ("POST", WF + "/archive"): NOT_FOR_AGENTS,
    ("POST", WF + "/restore"): NOT_FOR_AGENTS,
    ("POST", WF + "/validate"): (DRAFT,),
    ("GET", WF + "/draft/scope"): (READ,),
    ("GET", WF + "/draft/samples"): (READ,),
    ("POST", WF + "/publish"): NOT_FOR_AGENTS,
    ("GET", WF + "/versions"): (READ,),
    ("GET", WF + "/versions/{version_id}"): (READ,),
    ("POST", WF + "/activate"): NOT_FOR_AGENTS,
    ("GET", WF + "/export"): (READ,),
    ("GET", WF + "/sensitive-values"): (READ,),
    ("POST", WF + "/input-options"): (RUN,),
    ("POST", WF + "/runs"): (RUN,),
    ("GET", WF + "/start-form"): (RUN,),
    ("POST", WF + "/csv-uploads"): (RUN,),
    ("POST", WF + "/csv-uploads/{upload_id}/preview"): (RUN,),
    ("PUT", WF + "/csv-mapping"): NOT_FOR_AGENTS,
    ("POST", T + "/runs/{request_id}/cancel"): (RUN,),
    ("POST", T + "/runs/{request_id}/rerun"): (RUN,),
    ("GET", T + "/runs"): (READ,),
    ("GET", T + "/runs/{run_id}"): (READ,),
    ("GET", T + "/runs/{run_id}/steps"): (READ,),
    ("GET", T + "/runs/{run_id}/steps/{step_id}/instances"): (READ,),
    ("GET", T + "/runs/{run_id}/steps/{step_id}/attempts"): (READ,),
    ("GET", T + "/runs/{run_id}/input"): (READ,),
    ("GET", T + "/retention"): (READ,),
    ("PUT", T + "/retention"): NOT_FOR_AGENTS,
    ("POST", WF + "/schedules"): NOT_FOR_AGENTS,
    ("GET", WF + "/schedules"): (READ,),
    ("GET", T + "/schedules/{schedule_id}"): (READ,),
    ("PATCH", T + "/schedules/{schedule_id}"): NOT_FOR_AGENTS,
    ("DELETE", T + "/schedules/{schedule_id}"): NOT_FOR_AGENTS,
    ("POST", T + "/webhook-endpoints"): NOT_FOR_AGENTS,
    ("GET", T + "/webhook-endpoints"): (READ,),
    ("GET", T + "/webhook-endpoints/{endpoint_id}"): (READ,),
    ("PATCH", T + "/webhook-endpoints/{endpoint_id}"): NOT_FOR_AGENTS,
    ("POST", T + "/webhook-endpoints/{endpoint_id}/secret"): NOT_FOR_AGENTS,
    ("POST", T + "/webhook-endpoints/{endpoint_id}/bindings"): NOT_FOR_AGENTS,
    ("GET", T + "/webhook-endpoints/{endpoint_id}/bindings"): (READ,),
    ("GET", WF + "/webhook-bindings"): (READ,),
    ("PATCH", T + "/webhook-bindings/{binding_id}"): NOT_FOR_AGENTS,
    ("DELETE", T + "/webhook-bindings/{binding_id}"): NOT_FOR_AGENTS,
    ("GET", T + "/webhook-endpoints/{endpoint_id}/events"): (READ,),
    ("GET", T + "/inbound-events/dead"): NOT_FOR_AGENTS,
    ("POST", T + "/inbound-events/{event_id}/cancel"): NOT_FOR_AGENTS,
    ("POST", T + "/webhook-endpoints/{endpoint_id}/cancel-pending"): NOT_FOR_AGENTS,
    ("GET", T + "/inbound-usage"): (READ,),
    ("POST", WF + "/draft/simulations"): (DRAFT, RUN),
    ("GET", WF + "/draft/snapshots/{snapshot_id}"): (READ,),
    ("GET", WF + "/draft/simulations"): (READ,),
    ("GET", WF + "/draft/simulations/{request_id}"): (READ,),
    ("GET", WF + "/draft/simulations/{request_id}/steps"): (READ,),
    ("GET", WF + "/draft/simulations/{request_id}/steps/{step_id}/instances"): (READ,),
    ("GET", WF + "/draft/start-form"): (DRAFT, RUN),
    ("GET", WF + "/draft/steps/{step_id}/seeds"): (READ, DRAFT, RUN),
    ("GET", T + "/oauth-grants"): SESSION,
    ("DELETE", T + "/oauth-grants/{grant_id}"): SESSION,
}


def routes() -> set[tuple[str, str]]:
    return {(method.upper(), path) for path, item in schema()["paths"].items() for method in item}


def filled(path: str, tenant_id: uuid.UUID) -> str:
    """The path with the tenant's id, and an id nothing has for every other parameter."""
    parts = path.replace("{tenant_id}", str(tenant_id)).split("/")
    return "/".join(str(uuid.uuid4()) if p.startswith("{") else p for p in parts)


def bare(app: Any) -> httpx.AsyncClient:
    """A client as the in-process caller is: no cookie, no CSRF token, no client header."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")


async def person(owner: Any, tenant_id: uuid.UUID, role: str | None) -> User:
    async with owner() as s, s.begin():
        user = await create_user(s, email=f"{uuid.uuid4().hex[:8]}@corp.test", password=PW)
        if role is not None:
            await s.execute(
                text("insert into memberships(tenant_id,user_id,role) values (:t,:u,:r)"),
                {"t": tenant_id, "u": user.id, "r": role},
            )
    return user


async def new_tenant(owner: Any, *, require_passkey: bool = False) -> uuid.UUID:
    tid = uuid.uuid4()
    async with owner() as s, s.begin():
        await s.execute(
            text("insert into tenants(id,name,slug,require_passkey) values (:t,'T',:s,:p)"),
            {"t": tid, "s": tid.hex[:12], "p": require_passkey},
        )
    return tid


def scope_refusal(*scopes: str) -> dict[str, Any]:
    return {"error": "forbidden", "reason": "scope", "scopes": list(scopes)}


REFUSED = {"error": "forbidden", "reason": "not_for_agents"}


async def test_a_reading_agent_lists_its_tenants_workflows_and_finds_no_other_tenant(app, owner_sessionmaker) -> None:
    tid, other = await new_tenant(owner_sessionmaker), await new_tenant(owner_sessionmaker)
    user = await person(owner_sessionmaker, tid, "editor")
    async with owner_sessionmaker() as s, s.begin():  # a member there too: the grant is for one tenant
        await s.execute(
            text("insert into memberships(tenant_id,user_id,role) values (:t,:u,'owner')"), {"t": other, "u": user.id}
        )
    async with bare(app) as c:
        with as_agent(user, tid, [READ]):
            assert (await c.get(f"/api/v1/t/{tid}/workflows")).status_code == 200
            elsewhere = await c.get(f"/api/v1/t/{other}/workflows")
        assert (elsewhere.status_code, elsewhere.json()) == (404, {"error": "not_found"})
        assert (await c.get(f"/api/v1/t/{tid}/workflows")).status_code == 401  # nothing outlives the agent's request


async def test_a_refusal_names_the_scopes_that_would_help_or_says_none_would(app, owner_sessionmaker) -> None:
    tid = await new_tenant(owner_sessionmaker)
    user = await person(owner_sessionmaker, tid, "owner")
    wf = f"/api/v1/t/{tid}/workflows/{uuid.uuid4()}"
    async with bare(app) as c:
        with as_agent(user, tid, [READ]):
            draft = await c.put(f"{wf}/draft", json={})
        assert (draft.status_code, draft.json()) == (403, scope_refusal(DRAFT))
        with as_agent(user, tid, ALL):
            for method, path in (
                ("POST", f"{wf}/publish"),
                ("POST", f"/api/v1/t/{tid}/connections"),
                ("PATCH", f"/api/v1/t/{tid}/schedules/{uuid.uuid4()}"),
            ):
                answer = await c.request(method, path, json={})
                assert (answer.status_code, answer.json()) == (403, REFUSED), path


async def test_the_persons_role_refuses_without_a_reason(app, owner_sessionmaker) -> None:
    tid = await new_tenant(owner_sessionmaker)
    user = await person(owner_sessionmaker, tid, "viewer")
    async with bare(app) as c:
        with as_agent(user, tid, [READ, DRAFT]):
            answer = await c.post(f"/api/v1/t/{tid}/workflows", json={"name": "W"})
    assert (answer.status_code, answer.json()) == (403, {"error": "forbidden"})


async def test_a_change_of_role_or_a_removal_applies_on_the_next_request(app, owner_sessionmaker) -> None:
    tid = await new_tenant(owner_sessionmaker)
    user = await person(owner_sessionmaker, tid, "editor")
    path = f"/api/v1/t/{tid}/workflows"
    async with bare(app) as c:
        with as_agent(user, tid, ALL):
            assert (await c.post(path, json={"name": "W"})).status_code == 201
            async with owner_sessionmaker() as s, s.begin():
                await s.execute(text("update memberships set role = 'viewer' where user_id = :u"), {"u": user.id})
            assert (await c.post(path, json={"name": "X"})).json() == {"error": "forbidden"}
            async with owner_sessionmaker() as s, s.begin():
                await s.execute(text("delete from memberships where user_id = :u"), {"u": user.id})
            gone = await c.get(path)
    assert (gone.status_code, gone.json()) == (404, {"error": "not_found"})


async def test_an_agent_whose_person_is_inactive_is_refused(app, owner_sessionmaker) -> None:
    tid = await new_tenant(owner_sessionmaker)
    user = await person(owner_sessionmaker, tid, "editor")
    user.is_active = False
    async with bare(app) as c:
        with as_agent(user, tid, ALL):
            assert (await c.get(f"/api/v1/t/{tid}")).status_code == 401
            assert (await c.get(CATALOGUES[0])).status_code == 401


async def test_a_tenant_that_requires_passkeys_doesnt_ask_an_agent_for_one(app, owner_sessionmaker) -> None:
    tid = await new_tenant(owner_sessionmaker, require_passkey=True)
    user = await person(owner_sessionmaker, tid, "editor")
    async with bare(app) as c:
        with as_agent(user, tid, [READ]):
            assert (await c.get(f"/api/v1/t/{tid}")).status_code == 200


async def test_the_catalogues_answer_an_agent_and_no_one_unknown(app, owner_sessionmaker) -> None:
    tid = await new_tenant(owner_sessionmaker)
    user = await person(owner_sessionmaker, tid, "viewer")
    async with bare(app) as c:
        for path in CATALOGUES:
            assert (await c.get(path)).status_code == 401, path
            with as_agent(user, tid, [READ]):
                assert (await c.get(path)).status_code == 200, path


async def test_an_agent_runs_a_reading_step_live_but_never_a_writing_one(
    keyed_app, writing, reading, owner_sessionmaker
) -> None:
    ctx, wf, _ = writing
    user = await person(owner_sessionmaker, ctx.tenant_id, "editor")
    async with bare(keyed_app) as c:
        with as_agent(user, ctx.tenant_id, [DRAFT, RUN]):
            body = {**live(), "confirm": "lab"}
            refused = await c.post(simulations_url(ctx, wf), json=body, headers=headers("k1"))
            read = await c.post(simulations_url(ctx, reading[1]), json=live(), headers=headers("k2"))
    assert (refused.status_code, refused.json()) == (403, REFUSED)
    assert read.status_code == 202, read.text


async def test_an_agent_never_sees_dead_events_even_an_admins(
    keyed_app, tenant, owner_sessionmaker, ingress_sessionmaker, api_settings
) -> None:
    keyed_app.state.ingress_key = KEY
    ctx, _ = tenant
    endpoint = await made(keyed_app, owner_sessionmaker, api_settings, ctx)
    dead, alive = await _events(ingress_sessionmaker, ctx, endpoint["id"], 2)
    async with owner_sessionmaker() as s, s.begin():
        await s.execute(text("update inbound_events set status = 'dead', reason = 'event_unreadable', ended_at = now() "
                             "where id = :e"), {"e": dead})  # fmt: skip
    user = await person(owner_sessionmaker, ctx.tenant_id, "admin")
    path = tenant_url(ctx, f"/webhook-endpoints/{endpoint['id']}/events")
    async with bare(keyed_app) as c:
        with as_agent(user, ctx.tenant_id, [READ]):
            listed = (await c.get(path)).json()["events"]
            assert (await c.get(f"{path}?status=dead")).json()["events"] == []
    assert [e["id"] for e in listed] == [str(alive)]
    admin = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "admin")
    assert {e["id"] for e in (await admin.get(path)).json()["events"]} == {str(dead), str(alive)}


async def test_every_route_outside_a_tenant_but_the_catalogues_refuses_an_agent(app, owner_sessionmaker) -> None:
    outside = {(m, p) for m, p in routes() if not (p + "/").startswith(T + "/")}
    assert outside == SESSION_ONLY | {("GET", p) for p in CATALOGUES}
    tid = await new_tenant(owner_sessionmaker)
    user = await person(owner_sessionmaker, tid, "owner")
    async with bare(app) as c:
        with as_agent(user, tid, ALL):
            for method, path in sorted(SESSION_ONLY):
                answer = await c.request(method, filled(path, tid), json={})
                assert (answer.status_code, answer.json()) == (401, {"error": "unauthenticated"}), (method, path)


async def test_a_route_that_takes_a_session_refuses_an_agent_even_with_a_valid_cookie(
    app, owner_sessionmaker, api_settings
) -> None:
    """Under the tenant's paths too, where only the route's own dependency can tell."""

    async def probe() -> dict[str, bool]:
        return {"ok": True}

    app.get("/api/v1/t/{tenant_id}/_probe", dependencies=[Depends(active_session)])(probe)
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    user = await person(owner_sessionmaker, tid, "owner")
    async with c:
        assert (await c.get(f"/api/v1/t/{tid}/_probe")).status_code == 200
        with as_agent(user, tid, ALL):
            assert (await c.get(f"/api/v1/t/{tid}/_probe")).status_code == 401


async def test_every_tenant_route_needs_the_scopes_the_table_says(app, owner_sessionmaker) -> None:
    assert {(m, p) for m, p in routes() if (p + "/").startswith(T + "/")} == set(SCOPE_TABLE)
    tid = await new_tenant(owner_sessionmaker)
    user = await person(owner_sessionmaker, tid, "owner")
    sent = {"Idempotency-Key": "k", "If-Match": '"1"'}
    async with bare(app) as c:
        for granted in ((), (READ,), (READ, DRAFT), (READ, RUN), ALL):
            for (method, path), needed in SCOPE_TABLE.items():
                with as_agent(user, tid, granted):
                    answer = await c.request(method, filled(path, tid), json={}, headers=sent)
                where = (granted, method, path, answer.status_code, answer.text[:200])
                missing = [s for s in needed or () if s not in granted]
                if needed is SESSION:
                    assert (answer.status_code, answer.json()) == (401, {"error": "unauthenticated"}), where
                elif needed is NOT_FOR_AGENTS:
                    assert (answer.status_code, answer.json()) == (403, REFUSED), where
                elif missing:
                    assert (answer.status_code, answer.json()) == (403, scope_refusal(*missing)), where
                else:
                    assert answer.status_code not in (401, 403) and answer.status_code < 500, where


async def test_an_agents_transaction_names_its_grant_and_client_and_a_sessions_doesnt(
    app, owner_sessionmaker, api_settings
) -> None:
    seen: list[tuple[TenantContext, Any]] = []

    async def probe(ctx: Any = Depends(require(P.TENANT_VIEW)), db: Any = Depends(get_db, scope="function")) -> None:
        names = "select current_setting('app.oauth_grant_id', true), current_setting('app.oauth_client', true)"
        seen.append((ctx, tuple((await db.execute(text(names))).one())))

    app.get("/api/v1/t/{tenant_id}/_probe")(probe)
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    user = await person(owner_sessionmaker, tid, "owner")
    async with c:
        with as_agent(user, tid, [READ]) as agent:
            await c.get(f"/api/v1/t/{tid}/_probe")
        await c.get(f"/api/v1/t/{tid}/_probe")  # the same pooled connection
    (by_agent, named), (by_session, unnamed) = seen
    assert named == (str(agent.grant_id), agent.client) and agent.client
    assert by_agent.principal is agent and P.WORKFLOW_EDIT not in by_agent.permissions
    assert not any(unnamed)
    assert by_session.principal.kind == "session" and P.WORKFLOW_EDIT in by_session.permissions
    assert agent_principal.get() is None


@pytest.mark.parametrize("scheme", ["Bearer ", "bearer ", "BEARER   "])
async def test_an_agents_token_is_refused_on_every_api_path_with_or_without_a_session(
    app, owner_sessionmaker, api_settings, scheme
) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    token = {"Authorization": f"{scheme}dwpoa_x"}
    async with c, bare(app) as anonymous:
        for client in (c, anonymous):
            for method, path in (
                ("GET", f"/api/v1/t/{tid}"),
                ("GET", CATALOGUES[0]),
                ("GET", "/api/v1/tenants"),
                ("POST", "/api/v1/auth/login"),
                ("GET", "/api/v1/openapi.json"),
                ("GET", "/api/none"),
            ):
                answer = await client.request(method, path, headers=token)
                assert (answer.status_code, answer.json()) == (401, {"error": "unauthenticated"}), path


async def test_another_authorization_header_is_ignored(app, owner_sessionmaker, api_settings) -> None:
    c, tid = await session_client(app, owner_sessionmaker, api_settings, "owner")
    async with c:
        for value in ("Basic dXNlcjpw", "Bearer other"):
            assert (await c.get(f"/api/v1/t/{tid}", headers={"Authorization": value})).status_code == 200
