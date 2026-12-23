# SPDX-License-Identifier: Apache-2.0
import base64
import os

import pytest
from typer.testing import CliRunner

from dewpoint.apps.cli.main import app
from dewpoint.apps.plugin_loader import installed_plugins
from dewpoint.core.config import get_settings


@pytest.fixture
def cli_env(pg_url, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("DEWPOINT_DATABASE_URL", pg_url)
    monkeypatch.setenv("DEWPOINT_KEK_B64", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("DEWPOINT_PUBLIC_ORIGIN", "https://dewpoint.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_entry_points_expose_the_first_party_plugins() -> None:
    assert [p.name for p in installed_plugins()] == [
        "email",
        "flow",
        "google_chat",
        "http",
        "mist",
        "pagerduty",
        "servicenow",
        "slack",
        "syslog",
        "teams",
        "webhook",
    ]


def test_plugins_sync_is_idempotent(cli_env) -> None:  # type: ignore[no-untyped-def]
    runner = CliRunner()
    first = runner.invoke(app, ["plugins", "sync"])
    assert first.exit_code == 0, first.output
    installed = sum(len(p.nodes) for p in installed_plugins())  # flow's 11 and a node per curated Mist operation
    assert installed > 11 and f"added {installed}, unchanged 0" in first.output
    second = runner.invoke(app, ["plugins", "sync"])
    assert second.exit_code == 0 and f"added 0, unchanged {installed}" in second.output
    listed = runner.invoke(app, ["plugins", "list"])
    assert {"flow.if@1", "mist.org_wlans.get@1"} <= set(listed.output.split())


def test_plugins_sync_warns_about_node_types_this_build_lacks(cli_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from dewpoint.apps.cli import main as cli

    runner = CliRunner()
    assert runner.invoke(app, ["plugins", "sync"]).exit_code == 0
    kept = [p for p in installed_plugins() if p.name != "webhook"]
    monkeypatch.setattr(cli, "installed_plugins", lambda: kept)
    again = runner.invoke(app, ["plugins", "sync"])
    assert again.exit_code == 0, again.output
    warning = next(line for line in again.output.splitlines() if line.startswith("WARNING: this build lacks "))
    assert "webhook." in warning and "flow.if@1" not in warning
