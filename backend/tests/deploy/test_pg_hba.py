# SPDX-License-Identifier: Apache-2.0
"""Compose's PostgreSQL admission file and TLS: a lint of `deploy/compose/postgres/pg_hba.conf` read as the server
reads it (the first matching line decides), and of the files around it. No server.

- A service's login connects over TCP by its password, and the socket keeps the image's own rule.
- Compose serves TLS with the deployment's certificate (`make-dev-ca.sh` makes a development authority's, never
  committed) and uses this file; CI makes that authority before Compose starts."""

import ipaddress
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.deploy.test_compose import service

ROOT = Path(__file__).parents[3]
POSTGRES = ROOT / "deploy" / "compose" / "postgres"
HBA = POSTGRES / "pg_hba.conf"


@dataclass(frozen=True)
class Line:
    kind: str  # local, host, hostssl, hostnossl
    databases: tuple[str, ...]
    users: tuple[str, ...]
    address: str | None
    method: str


def lines() -> list[Line]:
    """The file's rules, in order (comments and blank lines aside)."""
    rules = []
    for raw in HBA.read_text().splitlines():
        fields = raw.split("#", 1)[0].split()
        if not fields:
            continue
        kind, databases, users, *rest = fields
        address = None if kind == "local" else rest.pop(0)
        rules.append(Line(kind, tuple(databases.split(",")), tuple(users.split(",")), address, rest[0]))
    return rules


@dataclass(frozen=True)
class Connection:
    kind: str  # local, or tcp
    ssl: bool
    database: str  # a name, or "replication" for a replication connection
    user: str
    groups: frozenset[str]
    address: str | None  # a TCP connection's source


def _user_matches(line: Line, c: Connection) -> bool:
    for user in line.users:
        if user == "all" or user == c.user:
            return True
        if user.startswith("+") and user[1:] in c.groups:
            return True
        if user.startswith("/") and re.search(user[1:], c.user):
            return True
    return False


def _database_matches(line: Line, c: Connection) -> bool:
    if c.database == "replication":
        return "replication" in line.databases
    return "all" in line.databases or c.database in line.databases


def _kind_matches(line: Line, c: Connection) -> bool:
    if line.kind == "local" or c.kind == "local":
        return line.kind == c.kind
    return line.kind == "host" or (line.kind == "hostssl") == c.ssl


def _address_matches(line: Line, c: Connection) -> bool:
    if line.address is None or line.address == "all":
        return True
    return ipaddress.ip_address(c.address or "") in ipaddress.ip_network(line.address)


def decided(c: Connection) -> str:
    """The method of the first line matching `c` (the server's own rule), or `reject` when none does."""
    for line in lines():
        if _kind_matches(line, c) and _database_matches(line, c) and _user_matches(line, c) and _address_matches(
                line, c):  # fmt: skip
            return line.method
    return "reject"


def test_a_services_login_still_connects_by_its_password_and_the_socket_keeps_the_images_rule() -> None:
    for ssl in (False, True):
        api = Connection("tcp", ssl, "dewpoint", "dewpoint_api_login", frozenset({"dewpoint_api"}), "172.18.0.5")
        assert decided(api) == "scram-sha-256"
    owner = Connection("local", False, "dewpoint", "dewpoint_owner", frozenset(), None)
    assert decided(owner) == "trust"  # the image's initialization and its health check, inside the container


def test_compose_serves_tls_with_the_deployments_certificate_and_uses_this_file() -> None:
    postgres = service("postgres")
    started = " ".join(str(part) for part in postgres["entrypoint"])
    for setting in ("ssl=on", "hba_file=/etc/postgresql/pg_hba.conf",
                    "ssl_cert_file=/var/lib/postgresql/tls/server.crt",
                    "ssl_key_file=/var/lib/postgresql/tls/server.key"):  # fmt: skip
        assert f"-c {setting}" in started, setting
    assert "-m 600 /etc/postgresql/tls/server.key /var/lib/postgresql/tls/server.key" in started  # the server's own
    assert "exec docker-entrypoint.sh postgres" in started
    assert "./postgres/pg_hba.conf:/etc/postgresql/pg_hba.conf:ro" in postgres["volumes"]
    assert "${DEWPOINT_POSTGRES_TLS_DIR:-./postgres/tls}:/etc/postgresql/tls:ro" in postgres["volumes"]


def test_setup_makes_the_development_authority_before_compose_starts_and_ci_runs_setup() -> None:
    setup = (ROOT / "deploy" / "compose" / "setup.sh").read_text()
    made, up = setup.find("sh postgres/make-dev-ca.sh"), setup.find("docker compose up")
    assert 0 <= made < up
    assert "- run: ./deploy/compose/setup.sh" in (ROOT / ".github" / "workflows" / "ci.yml").read_text()


def test_the_development_authoritys_files_are_never_committed() -> None:
    for name in ("ca.crt", "ca.key", "server.crt", "server.key"):
        ignored = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", f"deploy/compose/postgres/tls/{name}"],
                                 check=False)  # fmt: skip
        assert ignored.returncode == 0, name


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command")
def test_the_development_authority_signs_a_server_certificate_for_compose_names(tmp_path: Path) -> None:
    made = subprocess.run(["sh", str(POSTGRES / "make-dev-ca.sh"), str(tmp_path)], capture_output=True, text=True,
                          timeout=60, check=False)  # fmt: skip
    assert made.returncode == 0, made.stderr
    assert (tmp_path / "server.key").stat().st_mode & 0o077 == 0  # its owner's alone
    verified = subprocess.run(["openssl", "verify", "-CAfile", str(tmp_path / "ca.crt"), str(tmp_path / "server.crt")],
                              capture_output=True, text=True, check=False)  # fmt: skip
    assert verified.returncode == 0, verified.stdout + verified.stderr
    text = subprocess.run(["openssl", "x509", "-in", str(tmp_path / "server.crt"), "-noout", "-text"],
                          capture_output=True, text=True, check=True).stdout  # fmt: skip
    assert "DNS:postgres" in text and "DNS:localhost" in text
    before = (tmp_path / "server.key").read_bytes()
    again = subprocess.run(["sh", str(POSTGRES / "make-dev-ca.sh"), str(tmp_path)], capture_output=True, text=True,
                           timeout=60, check=False)  # fmt: skip
    assert again.returncode == 0 and (tmp_path / "server.key").read_bytes() == before  # never replaced by a rerun
