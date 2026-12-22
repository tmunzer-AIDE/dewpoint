# SPDX-License-Identifier: Apache-2.0
"""A request made `starting` by a test, as the dispatcher makes it: its send counted, its start request id recorded."""

import uuid
from typing import Any

from sqlalchemy import text


async def mark_starting(s: Any, request_id: uuid.UUID, **columns: Any) -> int:
    """In `s`'s transaction: the request `starting`, one more send counted, with any other columns set as given
    (`sends` among them sets the count itself). Its attempt number."""
    row = (await s.execute(text("select sends, start_request_id from run_requests where id = :i"),
                           {"i": request_id})).one()  # fmt: skip
    sends = columns.pop("sends", row.sends + 1)
    start_request_id = columns.pop("start_request_id", row.start_request_id) or uuid.uuid4()
    assigned = "".join(f", {name} = :{name}" for name in columns)
    since = "" if "starting_at" in columns else ", starting_at = now()"
    await s.execute(
        text(f"update run_requests set status = 'starting', sends = :sends, "  # noqa: S608
             f"start_request_id = :start_request_id{since}{assigned} where id = :i"),
        {"i": request_id, "sends": sends, "start_request_id": start_request_id, **columns},
    )  # fmt: skip
    return int(sends)
