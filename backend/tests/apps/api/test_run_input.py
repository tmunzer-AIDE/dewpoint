# SPDX-License-Identifier: Apache-2.0
"""What a run was admitted with, read back (editor 4e-1; the runs design §4.3), `run.view`: from its request's own
envelope, redacted where its schema marked it sensitive when it was admitted, never recomputed; a step test's seeds;
a CSV start's input without its rows; `absent` when the request kept none; `unreadable` when it doesn't open, its key
gone or its marks record missing included, never an error."""

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from tests.apps.api.test_run_requests_api import as_role, keyed_app
from tests.apps.test_admission import NESTED_GRAPH, NESTED_INPUT, NESTED_SECRETS, TOKEN, admit, current, published
from tests.apps.test_admission_csv import GRAPH, staged, start
from tests.apps.test_admission_drafts import SENSITIVE_READ, STEPS_GRAPH, drafted, simulate
from tests.apps.test_workflow_ops import create
from tests.support.graphs import nid
from tests.support.keys import FixtureKeys

pytestmark = pytest.mark.usefixtures("development_deployment")
__all__ = ["keyed_app"]  # the run start tests' fixture: the API with fixture keys


@pytest.fixture
async def ready(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings) -> Any:
    ctx, wf = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings)
    await current(dispatch_sessionmaker)
    return ctx, wf


async def read(app: Any, owner: Any, settings: Any, ctx: Any, run_id: uuid.UUID) -> Any:
    viewer = await as_role(app, owner, settings, ctx, "viewer")
    answer = await viewer.get(f"/api/v1/t/{ctx.tenant_id}/runs/{run_id}/input")
    assert answer.status_code == 200, answer.text
    return answer.json()


async def test_the_input_is_read_back_redacted(keyed_app, ready, owner_sessionmaker, api_sessionmaker,
                                               api_settings) -> None:  # fmt: skip
    ctx, wf = ready
    request = (await admit(api_sessionmaker, ctx, wf)).request
    assert await read(keyed_app, owner_sessionmaker, api_settings, ctx, request.id) == {
        "read_back": "kept", "input": {"token": "[redacted]", "site": "a"}, "seeds": None, "names": {},
    }  # fmt: skip


async def test_every_sensitive_part_of_the_input_is_redacted_wherever_it_nests_and_nothing_else(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """A field the schema marks sensitive reads back `[redacted]` at the top, inside an object and inside each item of
    a list; a list marked whole reads back as one `[redacted]`. The fields beside them, and those the schema doesn't
    declare, read back as given."""
    ctx, wf = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings, NESTED_GRAPH)
    await current(dispatch_sessionmaker)
    request = (await admit(api_sessionmaker, ctx, wf, input=NESTED_INPUT)).request
    viewer = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "viewer")
    answer = await viewer.get(f"/api/v1/t/{ctx.tenant_id}/runs/{request.id}/input")
    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "read_back": "kept",
        "input": {
            "token": "[redacted]",
            "site": "paris-site",
            "wifi": {"psk": "[redacted]", "ssid": "guest-ssid", "band": "band-undeclared"},
            "users": [{"name": "annabel", "password": "[redacted]"}, {"name": "bertrand", "password": "[redacted]"}],
            "codes": "[redacted]",
            "note": "note-undeclared",
        },
        "seeds": None,
        "names": {},
    }
    assert not [secret for secret in NESTED_SECRETS if secret in answer.text]


async def test_a_value_kept_as_a_claim_for_its_size_reads_back_redacted(
    keyed_app, ready, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    """A value too large for the envelope is a claim: the read-back never opens it, whatever its schema says."""
    ctx, wf = ready
    request = (await admit(api_sessionmaker, ctx, wf, input={"token": TOKEN, "site": "s" * 70_000})).request
    assert await read(keyed_app, owner_sessionmaker, api_settings, ctx, request.id) == {
        "read_back": "kept", "input": {"token": "[redacted]", "site": "[redacted]"}, "seeds": None, "names": {},
    }  # fmt: skip


async def test_a_step_tests_seeds_are_read_back_a_sensitive_one_redacted(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """A seed its contract marks sensitive (the workflow's sensitive input) reads back `[redacted]`; one it doesn't
    (an echo's output, which declares nothing) reads back as given."""
    await current(dispatch_sessionmaker)
    ctx, wf = await drafted(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, STEPS_GRAPH)
    request = (await simulate(api_sessionmaker, ctx, wf, api_settings, target=nid("b"),
                              values={"/steps/a/output/value": 3})).request  # fmt: skip
    found = await read(keyed_app, owner_sessionmaker, api_settings, ctx, request.id)
    assert (found["read_back"], found["input"]) == ("kept", None)
    assert found["seeds"] == {"values": {"/steps/a/output/value": 3}, "absent": []}
    reads = await create(api_sessionmaker, ctx, SENSITIVE_READ, name="reads")
    request = (await simulate(api_sessionmaker, ctx, reads, api_settings, key="s2", target=nid("t"),
                              values={"/trigger/token": TOKEN})).request  # fmt: skip
    viewer = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "viewer")
    answer = await viewer.get(f"/api/v1/t/{ctx.tenant_id}/runs/{request.id}/input")
    assert (answer.json()["read_back"], answer.json()["input"]) == ("kept", None)
    assert answer.json()["seeds"] == {"values": {"/trigger/token": "[redacted]"}, "absent": []}
    assert TOKEN not in answer.text


async def test_a_csv_starts_input_leaves_its_rows_to_its_csv_record(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    ctx, wf = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings, GRAPH)
    await current(dispatch_sessionmaker)
    upload = await staged(api_sessionmaker, ctx, wf)
    request = (await admit(api_sessionmaker, ctx, wf, csv=start(upload))).request
    found = await read(keyed_app, owner_sessionmaker, api_settings, ctx, request.id)
    assert found == {"read_back": "kept", "input": {"token": "[redacted]", "site": "a"}, "seeds": None, "names": {}}


async def test_a_rerun_of_a_csv_start_leaves_its_rows_out_too(
    keyed_app, owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    """The final review's I1: a re-run with no new input is admitted on its original's input rebuilt, a CSV start's
    rows with it, and writes no CSV record of its own; its rows are still never read back here."""
    ctx, wf = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings, GRAPH)
    await current(dispatch_sessionmaker)
    upload = await staged(api_sessionmaker, ctx, wf)
    first = (await admit(api_sessionmaker, ctx, wf, csv=start(upload))).request
    operator = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "operator")
    again = await operator.post(f"/api/v1/t/{ctx.tenant_id}/runs/{first.id}/rerun", headers={"Idempotency-Key": "r1"})
    assert again.status_code == 202, again.text
    found = await read(keyed_app, owner_sessionmaker, api_settings, ctx, uuid.UUID(again.json()["id"]))
    assert found == {"read_back": "kept", "input": {"token": "[redacted]", "site": "a"}, "seeds": None, "names": {}}


async def test_a_refusal_that_froze_nothing_kept_no_input(keyed_app, ready, owner_sessionmaker, api_sessionmaker,
                                                          api_settings) -> None:  # fmt: skip
    ctx, wf = ready
    refused = (await admit(api_sessionmaker, ctx, wf, source="schedule", input={"token": 7})).request
    assert refused.status == "refused"
    assert await read(keyed_app, owner_sessionmaker, api_settings, ctx, refused.id) == {
        "read_back": "absent", "input": None, "seeds": None, "names": {},
    }  # fmt: skip


async def test_an_input_that_doesnt_open_is_unreadable_its_key_gone_included(
    keyed_app, ready, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    ctx, wf = ready
    broken = (await admit(api_sessionmaker, ctx, wf, key="broken")).request
    kept = (await admit(api_sessionmaker, ctx, wf, key="kept")).request
    async with owner_sessionmaker() as s, s.begin():
        await s.execute(text("update run_inputs set ciphertext = :junk "
                             "where id = (select envelope_id from run_requests where id = :r)"),
                        {"junk": b"\x00" * 48, "r": broken.id})  # fmt: skip
    unreadable = {"read_back": "unreadable", "input": None, "seeds": None, "names": {}}
    assert await read(keyed_app, owner_sessionmaker, api_settings, ctx, broken.id) == unreadable
    keyed_app.state.keys = FixtureKeys(missing={str(ctx.tenant_id)})  # the tenant's key is gone
    assert await read(keyed_app, owner_sessionmaker, api_settings, ctx, kept.id) == unreadable


async def test_an_input_whose_marks_record_is_missing_is_unreadable_never_shown_unredacted(
    keyed_app, ready, owner_sessionmaker, api_sessionmaker, api_settings
) -> None:
    """The envelope is there and opens, but nothing says where it is sensitive: nothing of it is shown."""
    ctx, wf = ready
    request = (await admit(api_sessionmaker, ctx, wf)).request
    async with owner_sessionmaker() as s, s.begin():
        gone = await s.execute(text("delete from run_inputs where owner_run_id = :r and role = 'marks'"),
                               {"r": request.id})  # fmt: skip
    assert gone.rowcount == 1
    viewer = await as_role(keyed_app, owner_sessionmaker, api_settings, ctx, "viewer")
    answer = await viewer.get(f"/api/v1/t/{ctx.tenant_id}/runs/{request.id}/input")
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"read_back": "unreadable", "input": None, "seeds": None, "names": {}}
    assert TOKEN not in answer.text


async def test_another_tenants_runs_input_isnt_found(keyed_app, ready, owner_sessionmaker, api_sessionmaker,
                                                     admin_sessionmaker, api_settings) -> None:  # fmt: skip
    ctx, wf = ready
    request = (await admit(api_sessionmaker, ctx, wf)).request
    other, _ = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings)
    viewer = await as_role(keyed_app, owner_sessionmaker, api_settings, other, "viewer")
    assert (await viewer.get(f"/api/v1/t/{other.tenant_id}/runs/{request.id}/input")).status_code == 404
