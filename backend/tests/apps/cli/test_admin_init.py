# SPDX-License-Identifier: Apache-2.0
import base64
import os

from sqlalchemy import select, text
from typer.testing import CliRunner

from dewpoint.apps.cli.main import app
from dewpoint.core.config import get_settings
from dewpoint.core.models.identity import User
from tests.conftest import _url_for
from tests.core.auth.test_oauth import connected, new_person, rows


def _env(pg_url: str) -> dict[str, str]:
    return {
        "DEWPOINT_DATABASE_URL": pg_url,
        "DEWPOINT_KEK_B64": base64.b64encode(os.urandom(32)).decode(),
        "DEWPOINT_PUBLIC_ORIGIN": "https://dewpoint.test",
        "DEWPOINT_INIT_PASSWORD": "violet-otter-canyon-42",
    }


def test_admin_init_creates_platform_admin_once(pg_url, monkeypatch) -> None:
    for k, v in _env(pg_url).items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    runner = CliRunner()
    first = runner.invoke(app, ["admin", "init", "--email", "root@corp.test"])
    assert first.exit_code == 0, first.output
    second = runner.invoke(app, ["admin", "init", "--email", "other@corp.test"])
    assert second.exit_code == 1
    assert "already initialized" in second.output


async def test_admin_row(owner_sessionmaker, pg_url, monkeypatch) -> None:
    for k, v in _env(pg_url).items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    import asyncio

    await asyncio.to_thread(CliRunner().invoke, app, ["admin", "init", "--email", "root@corp.test"])
    async with owner_sessionmaker() as s:
        u = (await s.execute(select(User))).scalar_one()
    assert u.is_platform_admin and u.email == "root@corp.test"


async def test_a_user_is_created_and_given_a_new_password_from_the_cli(owner_sessionmaker, pg_url, monkeypatch) -> None:
    """For an admin who can't reach the web app: an account made, then its password replaced, its sessions ended.
    Each refusal has its own exit code, and nothing is written by one."""
    import asyncio

    from dewpoint.core.auth.passwords import verify_password

    for k, v in _env(pg_url).items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    run = lambda *args: asyncio.to_thread(CliRunner().invoke, app, ["admin", *args])  # noqa: E731

    made = await run("create-user", "--email", "ops@corp.test")
    assert made.exit_code == 0 and "ops@corp.test created" in made.output
    again = await run("create-user", "--email", "OPS@corp.test")
    assert again.exit_code == 1 and "exists" in again.output
    missing = await run("reset-password", "--email", "nobody@corp.test")
    assert missing.exit_code == 1 and "no account" in missing.output

    monkeypatch.setenv("DEWPOINT_INIT_PASSWORD", "short")
    weak = await run("reset-password", "--email", "ops@corp.test")
    assert weak.exit_code == 2 and "min_length" in weak.output and "short" not in weak.output.replace("min_length", "")
    monkeypatch.setenv("DEWPOINT_INIT_PASSWORD", "copper-lantern-meadow-77")
    async with owner_sessionmaker() as s, s.begin():
        user = (await s.execute(select(User).where(User.email == "ops@corp.test"))).scalar_one()
        assert not user.is_platform_admin and verify_password(user.password_hash, "violet-otter-canyon-42")
        await s.execute(text("insert into sessions (id, user_id, token_hash, csrf_token, state, auth_methods, "
                             "created_at, last_seen_at, expires_at) values (gen_random_uuid(), :u, :t, 'c', "
                             "'active', '{password}', now(), now(), now() + interval '1 hour')"),
                        {"u": user.id, "t": os.urandom(32)})  # fmt: skip
    done = await run("reset-password", "--email", "ops@corp.test")
    assert done.exit_code == 0, done.output
    async with owner_sessionmaker() as s:
        user = (await s.execute(select(User).where(User.email == "ops@corp.test"))).scalar_one()
        assert verify_password(user.password_hash, "copper-lantern-meadow-77")
        assert (await s.execute(text("select count(*) from sessions where revoked_at is null"))).scalar_one() == 0
        actions = (await s.execute(text("select action from audit_log order by seq"))).scalars().all()
    assert actions == ["user.create", "user.password_set"]


async def test_a_password_set_from_the_cli_ends_the_persons_grants(
    owner_sessionmaker, api_sessionmaker, api_settings, pg_url, monkeypatch
) -> None:
    """As the API's login, which Compose's `exec api` runs it with."""
    import asyncio

    for k, v in _env(_url_for(pg_url, "dewpoint_api")).items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    person = await new_person(owner_sessionmaker, api_settings)
    await connected(api_sessionmaker, person, api_settings)
    reset = ["admin", "reset-password", "--email", person.user.email]
    done = await asyncio.to_thread(CliRunner().invoke, app, reset)
    assert done.exit_code == 0, done.output
    (grant,) = await rows(owner_sessionmaker, "select end_reason, ended_by from oauth_grants")
    assert tuple(grant) == ("password_set", None)
    entries = await rows(owner_sessionmaker, "select scope, action from audit_log order by seq")
    assert [tuple(e) for e in entries[-2:]] == [
        (str(person.tenant), "oauth.grant.revoke"), ("platform", "user.password_set")
    ]  # fmt: skip
