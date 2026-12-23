# SPDX-License-Identifier: Apache-2.0
import uuid

from sqlalchemy import select, text

from dewpoint.core.audit.service import record
from dewpoint.core.auth.users import create_user
from dewpoint.core.db import tenant_scope
from dewpoint.core.models.audit import AuditEntry
from tests.apps.api.helpers import PW, member_client, session_client


async def test_member_add_is_audited_and_audit_needs_permission(app, owner_sessionmaker, api_settings) -> None:
    async with owner_sessionmaker() as s, s.begin():
        await create_user(s, email="joiner@corp.test", password=PW)
    admin, tid = await session_client(app, owner_sessionmaker, api_settings, "admin")
    async with admin:
        r = await admin.post(f"/api/v1/t/{tid}/members", json={"email": "joiner@corp.test", "role": "viewer"})
        assert r.status_code == 201
        entries = (await admin.get(f"/api/v1/t/{tid}/audit")).json()
    assert entries[0]["action"] == "member.add" and entries[0]["details"] == {"role": "viewer"}
    viewer, vtid = await session_client(app, owner_sessionmaker, api_settings, "viewer")
    async with viewer:
        assert (await viewer.get(f"/api/v1/t/{vtid}/audit")).status_code == 403


async def test_sign_in_events_are_audited_without_secrets(client, owner_sessionmaker) -> None:
    async with owner_sessionmaker() as s, s.begin():
        await create_user(s, email="gil@corp.test", password=PW)
    await client.post("/api/v1/auth/login", json={"email": "gil@corp.test", "password": "wrong-password-123"})
    await client.post("/api/v1/auth/login", json={"email": "gil@corp.test", "password": PW})
    async with owner_sessionmaker() as s:
        rows = (
            (await s.execute(select(AuditEntry).where(AuditEntry.scope == "platform").order_by(AuditEntry.seq)))
            .scalars()
            .all()
        )
    assert [r.action for r in rows] == ["auth.login_failed", "auth.login"]
    dumped = str([(r.details, r.target_id) for r in rows])
    assert "wrong-password-123" not in dumped and PW not in dumped


async def test_an_entry_names_its_actor_by_email_while_the_account_exists(
    app, owner_sessionmaker, api_settings
) -> None:
    """Who did it, by email: a member, someone since removed from the tenant (their account still exists), nobody (the
    system), and an actor whose account is gone (null: the id is all that is left)."""
    async with owner_sessionmaker() as s, s.begin():
        await create_user(s, email="joiner@corp.test", password=PW)
    admin, tid = await session_client(app, owner_sessionmaker, api_settings, "admin")
    leaver, leaver_id = await member_client(app, owner_sessionmaker, api_settings, tid, "admin")
    gone = uuid.uuid4()
    async with admin, leaver:
        added = await leaver.post(f"/api/v1/t/{tid}/members", json={"email": "joiner@corp.test", "role": "viewer"})
        assert added.status_code == 201, added.text
        assert (await admin.delete(f"/api/v1/t/{tid}/members/{leaver_id}")).status_code == 204
        async with owner_sessionmaker() as s, s.begin():
            await tenant_scope(s, tid)
            await record(s, tenant_id=tid, actor_id=None, action="retention.sweep", details={"runs": 0})
            await record(s, tenant_id=tid, actor_id=gone, action="workflow.create")
            leaver_email = (await s.execute(text("select email from users where id = :u"), {"u": leaver_id})).scalar()
        answer = await admin.get(f"/api/v1/t/{tid}/audit")
    assert answer.status_code == 200, answer.text
    entries = answer.json()
    assert set(entries[0]) == {"seq", "at", "actor_id", "actor_email", "action", "target_type", "target_id", "details"}
    by_action = {e["action"]: e for e in entries}
    assert (by_action["member.add"]["actor_id"], by_action["member.add"]["actor_email"]) == (
        str(leaver_id),
        leaver_email,
    )
    assert by_action["member.remove"]["actor_email"].endswith("@corp.test")
    assert (by_action["retention.sweep"]["actor_id"], by_action["retention.sweep"]["actor_email"]) == (None, None)
    assert (by_action["workflow.create"]["actor_id"], by_action["workflow.create"]["actor_email"]) == (str(gone), None)
    assert [e["seq"] for e in entries] == sorted((e["seq"] for e in entries), reverse=True)


async def test_the_log_is_filtered_by_an_exact_action_and_paged_under_it(app, owner_sessionmaker, api_settings) -> None:
    admin, tid = await session_client(app, owner_sessionmaker, api_settings, "admin")
    other, other_tid = await session_client(app, owner_sessionmaker, api_settings, "admin")
    async with owner_sessionmaker() as s, s.begin():
        await tenant_scope(s, tid)
        for action in ("workflow.create", "workflow.update", "workflow.create", "workflow.create"):
            await record(s, tenant_id=tid, actor_id=None, action=action)
        await tenant_scope(s, other_tid)
        await record(s, tenant_id=other_tid, actor_id=None, action="workflow.create")
    async with admin, other:
        url = f"/api/v1/t/{tid}/audit"
        every = (await admin.get(url)).json()
        created = (await admin.get(url, params={"action": "workflow.create"})).json()
        assert [e["action"] for e in every] == [
            "workflow.create",
            "workflow.create",
            "workflow.update",
            "workflow.create",
        ]
        assert [e["seq"] for e in created] == [e["seq"] for e in every if e["action"] == "workflow.create"]
        first = (await admin.get(url, params={"action": "workflow.create", "limit": 2})).json()
        older = await admin.get(url, params={"action": "workflow.create", "limit": 2, "before_seq": first[-1]["seq"]})
        assert [e["seq"] for e in first + older.json()] == [e["seq"] for e in created]
        assert (await admin.get(url, params={"action": "workflow"})).json() == []  # exact, never a prefix
        for refused in ("", "x" * 65):
            assert (await admin.get(url, params={"action": refused})).status_code == 422, refused
        assert len((await other.get(f"/api/v1/t/{other_tid}/audit", params={"action": "workflow.create"})).json()) == 1
