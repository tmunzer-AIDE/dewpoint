# SPDX-License-Identifier: Apache-2.0
"""The recording function records nothing until the deployment is recorded, whatever the process checked."""

from tests.core.ingress.support import digest, endpoint, events_of, key, record


async def test_without_a_recorded_deployment_nothing_is_recorded(owner_sessionmaker, ingress_sessionmaker) -> None:
    _, endpoint_id = await endpoint(owner_sessionmaker)
    assert await record(ingress_sessionmaker, endpoint_id, [(key(1), digest(1), b"one")]) == {"outcome": "not_recorded"}
    assert await events_of(owner_sessionmaker, endpoint_id) == []
