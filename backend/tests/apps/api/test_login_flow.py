# SPDX-License-Identifier: Apache-2.0
from urllib.parse import parse_qs, urlparse

import pyotp
from sqlalchemy import text

from dewpoint.core.auth.users import create_user

PW = "violet-otter-canyon-42"


async def _seed(owner_sessionmaker) -> None:
    async with owner_sessionmaker() as s, s.begin():
        await create_user(s, email="dana@corp.test", password=PW)


async def test_enroll_then_login_with_totp(client, owner_sessionmaker) -> None:
    await _seed(owner_sessionmaker)
    r = await client.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": PW})
    assert r.status_code == 200 and r.json()["state"] == "enroll_required"
    csrf = r.json()["csrf_token"]
    uri = (await client.post("/api/v1/auth/mfa/totp/enroll", headers={"X-CSRF-Token": csrf})).json()["otpauth_uri"]
    secret = parse_qs(urlparse(uri).query)["secret"][0]
    confirm_code = pyotp.TOTP(secret).now()
    r = await client.post("/api/v1/auth/mfa/totp/confirm", json={"code": confirm_code}, headers={"X-CSRF-Token": csrf})
    body = r.json()
    assert r.status_code == 200 and body["state"] == "active" and len(body["recovery_codes"]) == 10
    csrf = body["csrf_token"]
    assert (await client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})).status_code == 204

    r = await client.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": PW})
    assert r.json()["state"] == "mfa_pending"
    csrf = r.json()["csrf_token"]
    # replay the exact code already consumed by /confirm: rejected whether or not a 30 s step has passed since
    r = await client.post("/api/v1/auth/mfa/totp", json={"code": confirm_code}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 401
    r = await client.post(
        "/api/v1/auth/mfa/recovery", json={"code": body["recovery_codes"][0]}, headers={"X-CSRF-Token": csrf}
    )
    assert r.status_code == 200 and r.json()["state"] == "active"
    me = (await client.get("/api/v1/auth/session")).json()
    assert me["user"]["email"] == "dana@corp.test" and me["auth_methods"] == ["password", "recovery"]


async def test_bad_password_is_generic_and_locks(client, owner_sessionmaker, api_settings) -> None:
    await _seed(owner_sessionmaker)
    for _ in range(api_settings.login_max_failures):
        r = await client.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": "nope-nope-nope"})
        assert r.status_code == 401 and r.json() == {"error": "invalid_credentials"}
    r = await client.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": PW})
    assert r.status_code == 429 and r.json() == {"error": "locked"}
    # an unknown account gets the same generic answer; the shared client IP is still under its own higher limit
    r = await client.post("/api/v1/auth/login", json={"email": "ghost@corp.test", "password": PW})
    assert r.status_code == 401 and r.json() == {"error": "invalid_credentials"}


async def test_enrollment_confirm_is_throttled(client, owner_sessionmaker, api_settings) -> None:
    await _seed(owner_sessionmaker)
    csrf = (await client.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": PW})).json()[
        "csrf_token"
    ]
    await client.post("/api/v1/auth/mfa/totp/enroll", headers={"X-CSRF-Token": csrf})
    for _ in range(api_settings.login_max_failures):
        r = await client.post("/api/v1/auth/mfa/totp/confirm", json={"code": "000000"}, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 401
    r = await client.post("/api/v1/auth/mfa/totp/confirm", json={"code": "000000"}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 429 and r.json() == {"error": "locked"}


async def test_password_change_revokes_other_sessions(app, owner_sessionmaker) -> None:
    import httpx

    await _seed(owner_sessionmaker)
    t = httpx.ASGITransport(app=app)
    h = {"X-Dewpoint-Client": "web"}
    async with (
        httpx.AsyncClient(transport=t, base_url="https://testserver", headers=h) as a,
        httpx.AsyncClient(transport=t, base_url="https://testserver", headers=h) as b,
    ):
        for c in (a, b):
            r = await c.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": PW})
            c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        async with owner_sessionmaker() as s, s.begin():  # both sessions completed MFA (not under test here)
            await s.execute(text("update sessions set state = 'active'"))
        r = await a.post(
            "/api/v1/auth/password", json={"current_password": PW, "new_password": "amber-heron-valley-77"}
        )
        assert r.status_code == 200 and "csrf_token" in r.json()
        assert (await b.get("/api/v1/auth/session")).status_code == 401
        assert (await a.get("/api/v1/auth/session")).status_code == 200


async def _reset_meanwhile(owner_sessionmaker, request, new: str) -> object:
    """An administrator's reset that has locked the account and written, but not committed, when `request` starts:
    the request waits on the account's lock (it is still unanswered after a moment), then the reset commits. What
    the request then answered."""
    import asyncio

    from dewpoint.core.auth.users import get_user_by_email, locked_user, set_password

    async with owner_sessionmaker() as s:
        async with s.begin():
            user = await locked_user(s, (await get_user_by_email(s, "dana@corp.test")).id)
            await set_password(s, user, new)
            waiting = asyncio.create_task(request())
            await asyncio.sleep(0.5)
            assert not waiting.done()  # held by the account's lock, not answered from what it read before
    return await asyncio.wait_for(waiting, 10)


async def test_a_sign_in_that_overlaps_a_password_reset_is_refused(app, owner_sessionmaker) -> None:
    """The old password is right when the sign-in reads it and replaced before the sign-in ends: no session is made
    from it, and the new password signs in."""
    import httpx

    await _seed(owner_sessionmaker)
    new = "copper-lantern-meadow-77"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver",
                                 headers={"X-Dewpoint-Client": "web"}) as c:  # fmt: skip
        old = lambda: c.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": PW})  # noqa: E731
        r = await _reset_meanwhile(owner_sessionmaker, old, new)
        assert r.status_code == 401 and r.json() == {"error": "invalid_credentials"}
        async with owner_sessionmaker() as s:
            assert (await s.execute(text("select count(*) from sessions where revoked_at is null"))).scalar_one() == 0
        assert (
            await c.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": new})
        ).status_code == 200


async def test_an_own_password_change_that_overlaps_a_reset_doesnt_write_over_it(app, owner_sessionmaker) -> None:
    """A session the reset ended, still holding the old password, changes nothing: the reset's password stands."""
    import httpx

    from dewpoint.core.auth.passwords import verify_password
    from dewpoint.core.models.identity import User

    await _seed(owner_sessionmaker)
    new = "copper-lantern-meadow-77"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver",
                                 headers={"X-Dewpoint-Client": "web"}) as c:  # fmt: skip
        r = await c.post("/api/v1/auth/login", json={"email": "dana@corp.test", "password": PW})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        async with owner_sessionmaker() as s, s.begin():
            await s.execute(text("update sessions set state = 'active'"))
        theirs = lambda: c.post(  # noqa: E731
            "/api/v1/auth/password", json={"current_password": PW, "new_password": "amber-heron-valley-77"}
        )
        r = await _reset_meanwhile(owner_sessionmaker, theirs, new)
        assert r.status_code == 401
    async with owner_sessionmaker() as s:
        user = (await s.execute(text("select id from users where email = 'dana@corp.test'"))).scalar_one()
        assert verify_password((await s.get(User, user)).password_hash, new)
