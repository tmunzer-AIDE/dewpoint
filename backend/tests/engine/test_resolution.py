# SPDX-License-Identifier: Apache-2.0
"""Resolving a handle: what its pointer addresses, through nested claims, with every handle inside the result
resolved too."""

import uuid
from typing import Any

import pytest

from dewpoint.engine.handles import MISSING, ClaimRef, NestingError, StoredClaim, part, resolve

A, B, C = (str(uuid.UUID(int=i)) for i in (1, 2, 3))


def store(**claims: Any) -> Any:
    """An in-memory claim store: `fetch(id)` as an activity's would, and the ids it read."""
    read: list[str] = []

    async def fetch(claim_id: str) -> StoredClaim:
        read.append(claim_id)
        return StoredClaim(claims[claim_id])

    fetch.read = read  # type: ignore[attr-defined]
    return fetch


async def test_a_pointer_reads_its_part() -> None:
    fetch = store(**{A: {"user": {"name": "ann", "password": "s3cret"}, "n": 3}})
    assert await resolve(ClaimRef(A, "/n"), fetch) == 3
    assert await resolve(ClaimRef(A, "/user/name"), fetch) == "ann"
    assert await resolve(ClaimRef(A, "/user"), fetch) == {"name": "ann", "password": "s3cret"}
    assert await resolve(ClaimRef(A), fetch) == {"user": {"name": "ann", "password": "s3cret"}, "n": 3}


async def test_a_pointer_that_addresses_nothing_is_missing() -> None:
    fetch = store(**{A: {"rows": [1, 2]}})
    for pointer in ("/absent", "/rows/2", "/rows/x", "/rows/01", "/rows/-"):
        assert await resolve(ClaimRef(A, pointer), fetch) is MISSING, pointer


async def test_a_pointer_continues_through_a_nested_claim() -> None:
    fetch = store(**{
        A: {"page": ClaimRef(B).to_json(), "title": "t"},
        B: {"rows": [{"token": "s3cret"}, {"token": "other"}]},
    })  # fmt: skip
    assert await resolve(ClaimRef(A, "/page/rows/0/token"), fetch) == "s3cret"
    assert await resolve(ClaimRef(A, "/page/rows/1"), fetch) == {"token": "other"}


async def test_every_handle_inside_what_is_read_is_resolved() -> None:
    fetch = store(**{
        A: {"a": ClaimRef(B).to_json(), "b": [ClaimRef(C, "/k").to_json()]},
        B: "plain",
        C: {"k": "s3cret"},
    })  # fmt: skip
    assert await resolve(ClaimRef(A), fetch) == {"a": "plain", "b": ["s3cret"]}
    fetch.read.clear()
    assert await resolve(ClaimRef(A, "/a"), fetch) == "plain"
    assert C not in fetch.read  # reading /a never touched C


async def test_claims_nested_without_end_are_refused() -> None:
    fetch = store(**{A: {"next": ClaimRef(A).to_json()}})
    with pytest.raises(NestingError):
        await resolve(ClaimRef(A), fetch)


async def test_a_part_is_copied_as_it_is_stored() -> None:
    """What deriving a claim copies: the part a long pointer addresses, its nested handles kept."""
    fetch = store(**{
        A: {"login": {"user": "u", "pw": "p"}, "n": ClaimRef(B).to_json(), "secret": {"k": 1}},
        B: {"x": 1, "y": 2},
    })  # fmt: skip
    assert await part(ClaimRef(A, "/login"), fetch) == StoredClaim({"user": "u", "pw": "p"})
    assert await part(ClaimRef(A, "/login/user"), fetch) == StoredClaim("u")
    assert await part(ClaimRef(A, "/secret/k"), fetch) == StoredClaim(1)
    assert await part(ClaimRef(A, "/n"), fetch) == StoredClaim(ClaimRef(B).to_json())  # the handle, not its value
    assert await part(ClaimRef(A, "/n/x"), fetch) == StoredClaim(1)  # through the nested claim
    assert await part(ClaimRef(A, "/n/y"), fetch) == StoredClaim(2)
    assert await part(ClaimRef(A, "/absent"), fetch) is None
