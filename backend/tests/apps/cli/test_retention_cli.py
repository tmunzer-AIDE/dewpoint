# SPDX-License-Identifier: Apache-2.0
"""`dewpoint retention`: one sweep by hand, as the dispatcher's login; the dispatcher runs the same sweep every
interval (`tests/apps/dispatcher/test_periodic.py`)."""

import base64
from typing import Any

import pytest
from typer.testing import CliRunner

from dewpoint.apps.cli.main import app
from dewpoint.core.config import get_settings
from dewpoint.core.retention import sweep
from tests.conftest import _url_for


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch, pg_url: str, _test_users: None) -> None:
    monkeypatch.setenv("DEWPOINT_DATABASE_URL", _url_for(pg_url, "dewpoint_engine"))
    monkeypatch.setenv("DEWPOINT_KEK_B64", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("DEWPOINT_PUBLIC_ORIGIN", "https://dewpoint.test")
    get_settings.cache_clear()


def test_the_command_sweeps_once_and_says_whether_it_succeeded() -> None:
    answer = CliRunner().invoke(app, ["retention"])
    assert answer.exit_code == 0, answer.output
    assert "retention sweep" in answer.output and "succeeded" in answer.output


def test_the_command_says_when_another_sweep_is_running(monkeypatch: pytest.MonkeyPatch) -> None:
    async def busy(sessionmaker: Any, *, batch: int) -> None:
        return None

    monkeypatch.setattr(sweep, "sweep", busy)
    answer = CliRunner().invoke(app, ["retention"])
    assert answer.exit_code == 1 and "another retention sweep is running" in answer.output, answer.output


def test_a_failed_sweep_says_so_by_its_type_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(sessionmaker: Any, *, batch: int) -> None:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(sweep, "sweep", failing)
    answer = CliRunner().invoke(app, ["retention"])
    assert (answer.exit_code, answer.output) == (1, "retention sweep failed: ConnectionError\n")
