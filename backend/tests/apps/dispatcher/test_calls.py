# SPDX-License-Identifier: Apache-2.0
"""The most Temporal calls one item of each pass makes (`calls.CALLS`), derived from the passes' own numbers, never
written beside them: a change to `schedule_sync.EARLIER` changes the table, and each pass's test pins its items to
it."""

from dewpoint.apps.dispatcher import calls, schedule_sync


def test_the_table_follows_the_passes_own_numbers(monkeypatch) -> None:
    live, tombstone = 7 + schedule_sync.EARLIER + 1, 2 + 2 * (1 + schedule_sync.EARLIER)
    assert calls.CALLS["sync"] == max(live, tombstone)
    monkeypatch.setattr(schedule_sync, "EARLIER", 6)
    assert calls.calls()["sync"] == max(7 + 6 + 1, 2 + 2 * 7)
