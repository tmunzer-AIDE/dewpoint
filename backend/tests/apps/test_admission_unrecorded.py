# SPDX-License-Identifier: Apache-2.0
"""Every start path comes through `start_run`, the dev CLI included: before the deployment is recorded it admits
nothing."""

from typing import Any

import pytest
from sqlalchemy import func, select

from dewpoint.apps.runs import NotAdmissibleError, start_run
from dewpoint.core.models.runs import Run
from dewpoint.core.platform.service import NOT_RECORDED
from dewpoint.engine.runtime.activities import SIMULATE
from tests.apps.test_runs import FakeClient, published


async def refused(dispatch: Any, api_settings: Any, ctx: Any, version: Any) -> tuple[list[str], FakeClient]:
    client = FakeClient()
    with pytest.raises(NotAdmissibleError) as e:
        await start_run(
            dispatch, client, api_settings,  # type: ignore[arg-type]
            tenant_id=ctx.tenant_id, version_id=version, trigger={}, mode=SIMULATE,
        )  # fmt: skip
    return e.value.reasons, client


async def run_count(owner: Any) -> int:
    async with owner() as s:
        return int((await s.execute(select(func.count()).select_from(Run))).scalar_one())


async def test_a_deployment_that_never_recorded_its_environment_admits_nothing(
    owner_sessionmaker, api_sessionmaker, admin_sessionmaker, dispatch_sessionmaker, api_settings
) -> None:
    ctx, _, version = await published(owner_sessionmaker, api_sessionmaker, admin_sessionmaker, api_settings)
    reasons, client = await refused(dispatch_sessionmaker, api_settings, ctx, version)
    assert reasons == [NOT_RECORDED]
    assert (client.calls, await run_count(owner_sessionmaker)) == ([], 0)
