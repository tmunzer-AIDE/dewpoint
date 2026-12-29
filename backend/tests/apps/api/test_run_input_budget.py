# SPDX-License-Identifier: Apache-2.0
"""An input whose check takes too much work, or that holds a whole number past 64 bits, is refused at the routes that
take one, as any refused input: 422, a fixed reason, nothing recorded."""

from typing import Any

import pytest

from dewpoint.apps.inputs import NOT_INT64, SCHEMA_NOT_READ, TOO_COSTLY_TO_CHECK
from tests.apps.api.test_run_requests_api import as_role, keyed_app, permissive, rerun_url, runs_url, started_request
from tests.apps.api.test_schedules_api import BODY as SCHEDULE
from tests.apps.api.test_schedules_api import row, schedule_url, schedules_url
from tests.apps.test_admission import TOKEN, count, current, published
from tests.apps.test_inputs import COSTLY, STORED, WHY, hard_to_look_through, looked_through, picky
from tests.support.graphs import G
from tests.support.workflows import seed_workflow

__all__ = ["keyed_app", "permissive"]  # fixtures
pytestmark = pytest.mark.usefixtures("development_deployment")


def refused(message: str) -> tuple[int, dict[str, Any]]:
    return 422, {"error": "input_invalid", "messages": [message]}


async def test_an_input_too_costly_to_look_through_is_refused_for_a_run_and_a_schedule(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """It fits its schema: what costs is finding its sensitive values. A schedule holding it would be refused at every
    firing."""
    graph = G().node("a", "testkit.echo@1", {"value": 1}).data() | {
        "settings": {"input_schema": hard_to_look_through()}
    }
    ctx, wf = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings, graph)
    await current(dispatch_sessionmaker)
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    body = {"input": looked_through(), "mode": "live"}
    answer = await client.post(runs_url(ctx, wf), json=body, headers={"Idempotency-Key": "k"})
    assert (answer.status_code, answer.json()) == refused(TOO_COSTLY_TO_CHECK)
    answer = await client.post(schedules_url(ctx, wf), json=SCHEDULE | {"input": looked_through()})
    assert (answer.status_code, answer.json()) == refused(TOO_COSTLY_TO_CHECK)
    for table in ("run_requests", "run_inputs", "schedules"):
        assert await count(owner_sessionmaker, table) == 0


async def test_a_costly_input_is_refused_and_nothing_is_recorded(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    graph = G().node("a", "testkit.echo@1", {"value": 1}).data() | {"settings": {"input_schema": picky(60)}}
    ctx, wf = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings, graph)
    await current(dispatch_sessionmaker)
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx)
    body = {"input": COSTLY, "mode": "live"}
    answer = await client.post(runs_url(ctx, wf), json=body, headers={"Idempotency-Key": "k"})
    assert (answer.status_code, answer.json()) == refused(TOO_COSTLY_TO_CHECK)
    assert await count(owner_sessionmaker, "run_requests") == await count(owner_sessionmaker, "run_inputs") == 0
    body = {"input": {"list": COSTLY["list"][:10]}, "mode": "live"}
    answer = await client.post(runs_url(ctx, wf), json=body, headers={"Idempotency-Key": "k"})
    assert answer.status_code == 202, answer.text


async def test_a_whole_number_past_64_bits_is_refused_and_nothing_is_recorded(
    keyed_app, permissive, owner_sessionmaker, api_settings
) -> None:
    ctx, wf = permissive
    client = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx)
    old = await started_request(client, ctx, wf)
    kept = await count(owner_sessionmaker, "run_inputs")
    assert kept > 0  # its envelope, at least
    body = {"input": {"token": TOKEN, "n": [{"x": 2**63}]}}
    answer = await client.post(runs_url(ctx, wf), json=body | {"mode": "live"}, headers={"Idempotency-Key": "k"})
    assert (answer.status_code, answer.json()) == refused(NOT_INT64)
    answer = await client.post(rerun_url(ctx, old["id"]), json=body, headers={"Idempotency-Key": "r"})
    assert (answer.status_code, answer.json()) == refused(NOT_INT64)
    assert await count(owner_sessionmaker, "run_requests") == 1
    assert await count(owner_sessionmaker, "run_inputs") == kept
    body = {"input": {"token": TOKEN, "n": 2**63 - 1}, "mode": "live"}
    answer = await client.post(runs_url(ctx, wf), json=body, headers={"Idempotency-Key": "k"})
    assert answer.status_code == 202, answer.text


async def test_a_schedules_input_holding_one_is_refused_on_create_and_replace(
    keyed_app, permissive, owner_sessionmaker, api_settings
) -> None:
    ctx, wf = permissive
    editor = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    wide = {"token": TOKEN, "n": 2**63}
    answer = await editor.post(schedules_url(ctx, wf), json=SCHEDULE | {"input": wide})
    assert (answer.status_code, answer.json()) == refused(NOT_INT64)
    created = (await editor.post(schedules_url(ctx, wf), json=SCHEDULE)).json()
    before = await row(owner_sessionmaker, created["id"])
    answer = await editor.patch(schedule_url(ctx, created["id"]), json={"input": wide})
    assert (answer.status_code, answer.json()) == refused(NOT_INT64)
    assert await row(owner_sessionmaker, created["id"]) == before


async def test_a_stored_schema_naming_its_dialect_inside_takes_and_refuses_an_input_on_its_merits(
    keyed_app, permissive, owner_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """A version as an older Dewpoint stored it: publishing refuses such a schema now."""
    ctx, _ = permissive
    graph = G().node("a", "testkit.echo@1", {"value": 1}).data() | {"settings": {"input_schema": STORED}}
    _, wf, _ = await seed_workflow(owner_sessionmaker, tenant_id=ctx.tenant_id, name="stored", graph=graph)
    await current(dispatch_sessionmaker, abi=1)  # the seeded version's
    editor = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    fits, breaks, unread = {"site": {"id": 1}}, {"site": {"id": "x"}}, {"extra": {}}
    for key, value, message in (("b", breaks, WHY.format("site.id", "type")), ("u", unread, SCHEMA_NOT_READ)):
        body = {"input": value, "mode": "live"}
        answer = await editor.post(runs_url(ctx, wf), json=body, headers={"Idempotency-Key": key})
        assert (answer.status_code, answer.json()) == refused(message)
        answer = await editor.post(schedules_url(ctx, wf), json=SCHEDULE | {"input": value})
        assert (answer.status_code, answer.json()) == refused(message)
    assert await count(owner_sessionmaker, "run_requests") == await count(owner_sessionmaker, "run_inputs") == 0
    body = {"input": fits, "mode": "live"}
    answer = await editor.post(runs_url(ctx, wf), json=body, headers={"Idempotency-Key": "f"})
    assert answer.status_code == 202, answer.text
    answer = await editor.post(schedules_url(ctx, wf), json=SCHEDULE | {"input": fits})
    assert answer.status_code == 201, answer.text


async def test_a_schedules_input_with_too_many_sensitive_places_is_refused_when_it_is_stored(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """A run's start refuses it, so a schedule holding it would be refused at every firing."""
    listed = {"type": "array", "items": {"type": "string", "x-sensitive": True}}
    schema = {"type": "object", "properties": {"tokens": listed}}
    graph = G().node("a", "testkit.echo@1", {"value": 1}).data() | {"settings": {"input_schema": schema}}
    ctx, wf = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings, graph)
    await current(dispatch_sessionmaker)
    editor = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "editor")
    many = {"tokens": ["t"] * 100_000}  # 1.29 MB of places
    answer = await editor.post(schedules_url(ctx, wf), json=SCHEDULE | {"input": many})
    assert (answer.status_code, answer.json()) == refused(TOO_COSTLY_TO_CHECK)
    assert await count(owner_sessionmaker, "schedules") == 0
    made = await editor.post(schedules_url(ctx, wf), json=SCHEDULE | {"input": {"tokens": ["t"] * 10_000}})
    assert made.status_code == 201, made.text
    answer = await editor.patch(schedule_url(ctx, made.json()["id"]), json={"input": many})
    assert (answer.status_code, answer.json()) == refused(TOO_COSTLY_TO_CHECK)
    assert await count(owner_sessionmaker, "schedules") == 1
