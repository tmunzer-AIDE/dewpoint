# SPDX-License-Identifier: Apache-2.0
"""Compose's wiring (`deploy/compose/docker-compose.yml`), rendered as Compose renders it for a `.env` whose Temporal
namespace isn't the default."""

import re
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

COMPOSE = Path(__file__).parents[3] / "deploy" / "compose" / "docker-compose.yml"
ENV = {
    "POSTGRES_PASSWORD": "owner-pw",
    "DEWPOINT_API_DB_PASSWORD": "api-pw",
    "DEWPOINT_ADMIN_DB_PASSWORD": "admin-pw",
    "DEWPOINT_ENGINE_DB_PASSWORD": "engine-pw",
    "DEWPOINT_INGRESS_DB_PASSWORD": "ingress-pw",
    "DEWPOINT_TEMPORAL_DB_PASSWORD": "temporal-pw",
    "DEWPOINT_KEK_B64": "k" * 44,
    "DEWPOINT_INGRESS_KEY_B64": "i" * 44,
    "DEWPOINT_AUDIT_SIGNING_KEY_B64": "s" * 44,
    "DEWPOINT_TEMPORAL_NAMESPACE": "dewpoint-ci",
}


def rendered(value: str) -> str:
    """Compose's interpolation: `${VAR}`, `${VAR:-default}`, `${VAR:?message}`, and `$$` for a literal `$`."""

    def one(m: re.Match[str]) -> str:
        name, op, arg = m.group(1), m.group(2), m.group(3)
        if name is None:
            return "$"
        value = ENV.get(name, "")
        if not value and op == ":?":
            raise KeyError(f"{name}: {arg}")
        return arg if not value and op == ":-" else value

    return re.sub(r"\$\$|\$\{(\w+)(?:(:-|:\?)([^}]*))?\}", one, value)


def service(name: str) -> dict[str, Any]:
    compose: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())
    return compose["services"][name]  # type: ignore[no-any-return]


def environment(name: str) -> dict[str, str]:
    return {k: rendered(str(v)) for k, v in service(name)["environment"].items()}


def test_the_migrate_step_records_the_namespace_the_worker_checks() -> None:
    """Review (2b-1a): the migrate step records the deployment's Temporal namespace once, for good, and the worker exits
    2 unless its own matches it. Both take it from the same `.env` setting."""
    namespaces = [environment(name).get("DEWPOINT_TEMPORAL_NAMESPACE") for name in ("migrate", "worker")]
    assert namespaces == ["dewpoint-ci", "dewpoint-ci"]


def test_the_migrate_step_registers_node_types_and_gives_tenants_keys_as_the_key_admin() -> None:
    """After the schema and the namespace's record, as `dewpoint_admin` (never the owner, which bypasses row-level
    security): this build's node types, so a new deployment needs no further command, and tenants' data keys."""
    command = rendered(service("migrate")["command"][-1])
    schema, admin = command.split("export DEWPOINT_DATABASE_URL=$DEWPOINT_ADMIN_DATABASE_URL;")
    assert "dewpoint deployment migrate; dewpoint platform init-environment;" in schema
    assert "dewpoint plugins sync; dewpoint keys ensure-tenants" in admin
    assert environment("migrate")["DEWPOINT_ADMIN_DATABASE_URL"] == (
        "postgresql+asyncpg://dewpoint_admin_login:admin-pw@postgres/dewpoint"
    )


CI = COMPOSE.parents[2] / ".github" / "workflows" / "ci.yml"


def test_the_dispatcher_runs_as_the_engine_role_on_the_recorded_namespace() -> None:
    """`dewpoint dispatcher` (with its reconciler) logs in as `dewpoint_engine_login`, the worker's login too, and
    checks the namespace the migrate step recorded before it connects to Temporal."""
    dispatcher, env = service("dispatcher"), environment("dispatcher")
    assert dispatcher["command"] == ["dewpoint", "dispatcher"]
    assert env["DEWPOINT_DATABASE_URL"] == "postgresql+asyncpg://dewpoint_engine_login:engine-pw@postgres/dewpoint"
    assert environment("worker")["DEWPOINT_DATABASE_URL"] == env["DEWPOINT_DATABASE_URL"]
    assert (env["DEWPOINT_TEMPORAL_ADDRESS"], env["DEWPOINT_TEMPORAL_NAMESPACE"]) == ("temporal:7233", "dewpoint-ci")
    assert dispatcher["depends_on"]["migrate"] == {"condition": "service_completed_successfully"}
    assert dispatcher["depends_on"]["temporal-namespace"] == {"condition": "service_completed_successfully"}


def test_the_dispatcher_sweeps_and_anchors_in_place_of_services_of_their_own() -> None:
    """The retention sweep and the audit anchor are the dispatcher's periodic tasks: no service runs either, and the
    dispatcher holds what anchoring needs, the signing key and the anchors' volume."""
    compose = yaml.safe_load(COMPOSE.read_text())
    assert set(compose["services"]) == {
        "postgres", "migrate", "api", "temporal-schema", "temporal", "temporal-namespace", "temporal-ui", "worker",
        "dispatcher", "cel-evaluator", "ingress", "web",
    }  # fmt: skip
    dispatcher, env = service("dispatcher"), environment("dispatcher")
    assert env["DEWPOINT_AUDIT_SIGNING_KEY_B64"] == "s" * 44
    assert env["DEWPOINT_AUDIT_ANCHOR_PATH"] == "/anchors/anchors.jsonl"
    assert dispatcher["volumes"] == ["anchors:/anchors"] and "anchors" in compose["volumes"]
    assert "DEWPOINT_AUDIT_SIGNING_KEY_B64" not in environment("worker")  # the same login, never the key


def test_the_dispatchers_health_is_its_anchors_freshness_and_outlasts_a_run_cut_by_a_stop() -> None:
    """Its healthcheck's freshness window is at least twice the anchor's period, and its stop grace covers the
    periodic tasks' own: an anchor cut or skipped by a stop or a restart never turns it unhealthy, a dispatcher that
    stopped anchoring does."""
    from dewpoint.apps.dispatcher import periodic
    from dewpoint.apps.dispatcher.dispatch import START_DEADLINE
    from dewpoint.apps.dispatcher.main import ADMISSION_GRACE
    from dewpoint.core.config import Settings

    dispatcher = service("dispatcher")
    assert "DEWPOINT_AUDIT_ANCHOR_INTERVAL_S" not in dispatcher["environment"]  # the default, then
    every = Settings.model_fields["audit_anchor_interval_s"].default
    test = dispatcher["healthcheck"]["test"]
    assert test[:4] == ["CMD", "dewpoint", "audit", "freshness"]
    assert int(test[test.index("--max-age-minutes") + 1]) * 60 >= 2 * every
    grace = int(dispatcher["stop_grace_period"].removesuffix("s"))
    assert grace >= (START_DEADLINE + ADMISSION_GRACE).total_seconds() + periodic.GRACE


def test_a_stopping_dispatcher_outlasts_a_starts_deadline() -> None:
    """A start in flight when the dispatcher is stopped gets its answer, or its deadline, before the process goes."""
    from dewpoint.apps.dispatcher.dispatch import START_DEADLINE

    grace = service("dispatcher")["stop_grace_period"]
    assert grace.endswith("s") and int(grace[:-1]) > START_DEADLINE.total_seconds()


# The processes that talk to Temporal: Compose's own, on the internal network, without TLS
TEMPORAL_CLIENTS = ("worker", "dispatcher", "api")


def test_plain_compose_reaches_its_own_temporal_in_plaintext_and_needs_no_override() -> None:
    """Compose runs as it is: every process that talks to Temporal connects to Compose's own server in plaintext, by
    one setting an operator turns off for an external Temporal. CI runs the same file, with no override."""
    for name in TEMPORAL_CLIENTS:
        assert environment(name)["DEWPOINT_TEMPORAL_PLAINTEXT"] == "true"
    assert "DEWPOINT_ENVIRONMENT" not in environment("migrate")
    assert not COMPOSE.with_name("docker-compose.dev.yml").exists()
    assert "COMPOSE_FILE" not in CI.read_text()


def test_a_dispatcher_that_exits_is_restarted() -> None:
    """A dispatcher process that ends (whatever the cause) comes back, so queued runs keep starting, and the sweep and
    the anchor running, once what stopped it recovers."""
    assert service("dispatcher")["restart"] == "unless-stopped"


@pytest.mark.parametrize("role", ["api", "engine", "ingress", "admin"])
def test_the_database_init_makes_each_roles_login_from_its_password(role: str) -> None:
    """Four group roles, each with one login a fresh database's init creates from its own password."""
    password = f"DEWPOINT_{role.upper()}_DB_PASSWORD"
    assert environment("postgres")[password] == f"{role}-pw"
    init = (COMPOSE.parent / "initdb" / "10-roles.sh").read_text()
    assert f'-v {role}_pw="${password}"' in init
    assert f"CREATE ROLE dewpoint_{role}_login LOGIN PASSWORD :'{role}_pw' IN ROLE dewpoint_{role};" in init
    assert f"rolname='dewpoint_{role}') THEN CREATE ROLE dewpoint_{role} NOLOGIN" in init
    assert f"{password}=" in (COMPOSE.parent / ".env.example").read_text()


def test_the_database_init_and_the_baseline_name_the_same_roles() -> None:
    baseline = (Path(__file__).parents[2] / "migrations" / "versions" / "0001_baseline.py").read_text()
    roles = set(re.findall(r'"(dewpoint_\w+)"', baseline[baseline.index("ROLES = ") : baseline.index("BASELINE = ")]))
    init = (COMPOSE.parent / "initdb" / "10-roles.sh").read_text()
    assert roles == set(re.findall(r"CREATE ROLE (dewpoint_\w+) NOLOGIN", init))
    assert roles == {"dewpoint_api", "dewpoint_engine", "dewpoint_ingress", "dewpoint_admin"}
    assert set(re.findall(r"PASSWORD: \$\{(\w+_DB_PASSWORD)", COMPOSE.read_text())) == {
        "DEWPOINT_API_DB_PASSWORD", "DEWPOINT_ENGINE_DB_PASSWORD", "DEWPOINT_INGRESS_DB_PASSWORD",
        "DEWPOINT_ADMIN_DB_PASSWORD", "DEWPOINT_TEMPORAL_DB_PASSWORD",
    }  # fmt: skip


def test_postgres_runs_as_the_image_runs_it() -> None:
    """Every client is on Compose's internal network: the image's own entrypoint and admission rules (the socket
    trusted, every other connection by its password), no certificate, and no port published."""
    postgres = service("postgres")
    assert "entrypoint" not in postgres and "command" not in postgres and "ports" not in postgres
    assert postgres["volumes"] == ["pgdata:/var/lib/postgresql/data", "./initdb:/docker-entrypoint-initdb.d:ro"]
    assert not (COMPOSE.parent / "postgres" / "make-dev-ca.sh").exists()
    assert "make-dev-ca" not in SETUP.read_text() and "make-dev-ca" not in CI.read_text()


NGINX = Path(__file__).parents[3] / "deploy" / "docker" / "nginx.conf"
HOOKS_SUBNET = "172.31.255.248/29"


def test_ingress_always_runs_as_its_own_login_without_a_key_encryption_key() -> None:
    """Ingress starts with the rest (no profile). Its environment is its own (it refuses one holding the
    key-encryption key), its database login has no table privilege, and it publishes no port: it's reached through
    `web` only."""
    ingress = service("ingress")
    assert "profiles" not in ingress
    assert ingress["command"] == ["dewpoint", "ingress", "--host", "0.0.0.0", "--port", "8001"]  # noqa: S104 - no port published
    env = environment("ingress")
    assert not [name for name in env if "KEK" in name]
    assert env["DEWPOINT_DATABASE_URL"] == "postgresql+asyncpg://dewpoint_ingress_login:ingress-pw@postgres/dewpoint"
    assert env["DEWPOINT_INGRESS_TRUSTED_PROXIES"] == HOOKS_SUBNET
    assert "ports" not in ingress and ingress["read_only"] is True and ingress["cap_drop"] == ["ALL"]
    assert ingress["depends_on"] == {"migrate": {"condition": "service_completed_successfully"}}


def test_web_reaches_ingress_on_a_network_of_their_own_whose_addresses_ingress_trusts() -> None:
    """Ruling 11: X-Forwarded-For is believed only from configured proxies. `web` and ingress share a small network
    (`hooks`), on which ingress is `hooks-ingress`; nginx proxies there, so the peer ingress sees is `web` on that
    network, the one range it trusts. nginx writes the client it recovered into X-Forwarded-For, never a client's own,
    and streams a body to ingress as it arrives (chunked ones too, over HTTP/1.1), so ingress's whole-body deadline and
    its requests-in-flight limit hold through it (the owner's M4 review); its own gap timeout matches."""
    compose: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())
    assert rendered(compose["networks"]["hooks"]["ipam"]["config"][0]["subnet"]) == HOOKS_SUBNET
    assert service("ingress")["networks"] == {"default": None, "hooks": {"aliases": ["hooks-ingress"]}}
    assert service("web")["networks"] == ["default", "hooks"]
    conf = NGINX.read_text()
    hooks = conf[conf.index("location /hooks/") :].split("}", 1)[0]
    assert "set $ingress http://hooks-ingress:8001;" in conf
    assert "proxy_pass $ingress;" in hooks
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in hooks
    assert "client_body_timeout 10s;" in hooks
    assert "proxy_request_buffering off;" in hooks and "proxy_http_version 1.1;" in hooks


def test_web_sends_what_agents_call_to_the_api_and_the_consent_page_to_the_app() -> None:
    """The MCP endpoint, the token endpoint and the discovery documents reach the API as `/api/` does, with the client's
    address and scheme nginx recovered. `/oauth/authorize` is a page of the web app: no location takes it from `/`."""
    conf = NGINX.read_text()
    locations = {
        found[1]: [line.split("#")[0].strip() for line in found[2].strip().splitlines()]
        for found in re.finditer(r"^  location ([^{]+) \{\n(.*?)^  \}", conf, re.MULTILINE | re.DOTALL)
    }
    to_api = [
        "proxy_pass $api;",
        "proxy_set_header Host $host;",
        "proxy_set_header X-Forwarded-For $remote_addr;",
        "proxy_set_header X-Forwarded-Proto $scheme;",
    ]
    for location in ("/api/", "= /mcp", "/mcp/", "= /oauth/token", "/.well-known/oauth-"):
        assert locations.get(location) == to_api, location
    assert [name for name in locations if "oauth" in name] == ["= /oauth/token", "/.well-known/oauth-"]
    assert "try_files $uri /index.html;" in locations["/"]


def test_the_api_and_ingress_hold_the_same_required_ingress_key() -> None:
    """The API seals endpoints' secrets under the ingress key and ingress opens them: Compose refuses to start
    without one."""
    for name in ("api", "ingress"):
        env = environment(name)
        assert env["DEWPOINT_INGRESS_KEY_B64"] == "i" * 44 and env["DEWPOINT_INGRESS_KEY_ID"] == "ingress-1"
        assert service(name)["environment"]["DEWPOINT_INGRESS_KEY_B64"] == "${DEWPOINT_INGRESS_KEY_B64:?set in .env}"


def test_temporal_keeps_its_state_in_this_deployments_postgresql() -> None:
    """Temporal's standard server (never its development server, whose SQLite file Temporal supports for development
    only), its two databases in Compose's PostgreSQL under a login of its own; their schema brought up to date before
    the server starts, and the deployment's namespace created before anything that uses it."""
    init = (COMPOSE.parent / "initdb" / "10-roles.sh").read_text()
    assert "CREATE ROLE temporal LOGIN PASSWORD :'temporal_pw';" in init
    assert "CREATE DATABASE temporal OWNER temporal;" in init
    assert "CREATE DATABASE temporal_visibility OWNER temporal;" in init
    server, schema = service("temporal"), service("temporal-schema")
    assert server["image"].startswith("temporalio/server:") and "command" not in server
    assert (environment("temporal")["POSTGRES_SEEDS"], environment("temporal")["POSTGRES_PWD"]) == (
        "postgres", "temporal-pw")  # fmt: skip
    assert "ports" not in server  # the internal network only
    assert server["depends_on"] == {"temporal-schema": {"condition": "service_completed_successfully"}}
    assert schema["image"].split(":")[1] == server["image"].split(":")[1]  # the schema tool of the server's version
    assert "update-schema -d /etc/temporal/schema/postgresql/v12/$$kind/versioned" in schema["command"][0]
    assert environment("temporal-namespace")["NAMESPACE"] == "dewpoint-ci"
    assert service("temporal-ui")["ports"] == ["127.0.0.1:8233:8080"]
    compose: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())
    assert "temporal-data" not in compose["volumes"]


SETUP = COMPOSE.parent / "setup.sh"


def test_setup_writes_every_setting_compose_requires(tmp_path: Path) -> None:
    """`setup.sh` writes `.env` once, readable by its owner only: every setting Compose refuses to start without,
    database passwords in hex (each sits inside a URL). Run here on a copy, with a `docker` that does nothing."""
    (tmp_path / "setup.sh").write_bytes(SETUP.read_bytes())
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\necho "$@" >> "$(dirname "$0")/calls"\n')
    stub.chmod(0o755)
    env = {"PATH": f"{stub.parent}:/usr/bin:/bin"}
    first = subprocess.run(["sh", str(tmp_path / "setup.sh")], env=env, capture_output=True, text=True, check=True)
    written = (tmp_path / ".env").read_text()
    values = dict(line.split("=", 1) for line in written.splitlines() if "=" in line and not line.startswith("#"))
    required = set(re.findall(r"\$\{(\w+):\?", COMPOSE.read_text()))
    assert required and required <= values.keys()
    assert all(re.fullmatch(r"[0-9a-f]{48}", values[name]) for name in required if name.endswith("_PASSWORD"))
    assert len(set(values[name] for name in required)) == len(required)
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
    calls = (stub.parent / "calls").read_text().splitlines()
    assert "compose up -d --build --wait" in calls
    assert "dewpoint admin init --email" in first.stdout
    subprocess.run(["sh", str(tmp_path / "setup.sh")], env=env, capture_output=True, text=True, check=True)
    assert (tmp_path / ".env").read_text() == written  # a second run keeps the keys


def test_ci_starts_with_setup_and_proves_a_webhook_through_nginx() -> None:
    e2e = yaml.safe_load(CI.read_text())["jobs"]["e2e"]
    assert "env" not in e2e
    steps = {step.get("name", ""): step for step in e2e["steps"]}
    assert {"run": "./deploy/compose/setup.sh"} in e2e["steps"]
    proof = steps["A webhook through nginx and ingress (engine 2b spec §8.3, §12)"]
    assert proof["timeout-minutes"] == 5
    assert "http://127.0.0.1:8080/hooks/$endpoint" in proof["run"]
    assert "ci/ingress-proof.py" in proof["run"]
    assert 'test "$trickled" = 408' in proof["run"]  # a slow body's deadline holds through nginx


def _answer_408_after(sock: socket.socket, seconds: float) -> None:
    """A stand-in for nginx and ingress: a request's first bytes, then its 408 once the deadline passes, then the rest
    of the body read away before closing, as nginx does."""
    while True:
        conn, _ = sock.accept()
        try:
            conn.settimeout(5)
            conn.recv(4096)
            time.sleep(seconds)
            conn.sendall(b"HTTP/1.1 408 Request Timeout\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
            conn.shutdown(socket.SHUT_WR)
            conn.settimeout(1)
            while conn.recv(4096):
                pass
        except OSError:
            pass
        finally:
            conn.close()


def _trickle_check(port: int) -> str:
    """The CI step's trickled-body check, aimed at a local stand-in."""
    e2e = yaml.safe_load(CI.read_text())["jobs"]["e2e"]
    run = {step.get("name", ""): step for step in e2e["steps"]}[
        "A webhook through nginx and ingress (engine 2b spec §8.3, §12)"
    ]["run"]
    block = run[run.index("# A body trickled") : run.index("# Matched by the Compose dispatcher")]
    return "set -e\n" + block.replace("http://127.0.0.1:8080/hooks/$endpoint", f"http://127.0.0.1:{port}/hooks/x")


@pytest.mark.parametrize(("bound", "passes"), [("14", True), ("1", False)])
def test_cis_trickle_check_times_curl_even_where_sigpipe_is_ignored(bound: str, passes: bool) -> None:
    """PR #37's first CI run: GitHub's runner ignores SIGPIPE, so the trickle kept writing (and sleeping) after curl had
    its 408, and the step timed the whole trickle (about 60 s), not curl's answer. The check times curl itself, the
    trickle stops at its first failed write, and the bound still bites (1 s against a 2 s answer)."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    threading.Thread(target=_answer_408_after, args=(sock, 2.0), daemon=True).start()
    check = _trickle_check(sock.getsockname()[1])
    if bound != "14":
        assert "took <= 14" in check
        check = check.replace("took <= 14", f"took <= {bound}")
    began = time.monotonic()
    assert signal.getsignal(signal.SIGPIPE) == signal.SIG_IGN  # CPython's own; the runner's too
    run = subprocess.run(["bash", "-c", check], capture_output=True, text=True, timeout=90, restore_signals=False)
    assert (run.returncode == 0) is passes, run.stderr
    assert time.monotonic() - began < 14  # the trickle stopped once curl had its answer


def test_cis_ingress_checks_each_stop_a_failing_step() -> None:
    """`bash -e` ignores a failure before a list's last `&&`: each check is a command of its own."""
    e2e = yaml.safe_load(CI.read_text())["jobs"]["e2e"]
    run = {step.get("name", ""): step for step in e2e["steps"]}[
        "A webhook through nginx and ingress (engine 2b spec §8.3, §12)"
    ]["run"]
    assert [line for line in run.splitlines() if line.strip().startswith("test ") and "&&" in line] == []


@pytest.mark.parametrize("name", ["api", "ingress"])
def test_the_ingress_keys_holders_take_a_previous_key_for_its_rollout(name: str) -> None:
    """2b-4 (engine 2b spec §8.3): the ingress key's rollout configures the previous key on every process that holds
    it; unset, it's empty."""
    env = environment(name)
    assert env["DEWPOINT_INGRESS_KEY_PREVIOUS_B64"] == "" and env["DEWPOINT_INGRESS_KEY_PREVIOUS_ID"] == ""


def test_a_worker_that_exits_is_restarted() -> None:
    """The owner's ruling C1 (graceful stop): a worker that ends on its own (exit 3 after a failed self-check, engine 2b
    spec §2.7, or a crash) comes back, as its process manager should bring it back (docs/operations/deployment.md)."""
    assert service("worker")["restart"] == "unless-stopped"


def test_a_stopping_worker_outlasts_its_shutdown_grace() -> None:
    """SIGTERM: running attempts get DEWPOINT_WORKER_SHUTDOWN_GRACE_S, plugin calls in flight their answer, before
    Compose's SIGKILL."""
    from dewpoint.apps.worker.plugin_calls import CALL_TIMEOUT_S
    from dewpoint.core.config import Settings

    grace, attempts = service("worker")["stop_grace_period"], Settings.model_fields["worker_shutdown_grace_s"].default
    assert "DEWPOINT_WORKER_SHUTDOWN_GRACE_S" not in service("worker")["environment"]  # the default, then
    assert grace.endswith("s") and int(grace[:-1]) > attempts + CALL_TIMEOUT_S


def test_an_api_that_exits_is_restarted() -> None:
    """The owner's ruling P1: an API that ends on its own (a crash, its settings refused at startup) comes back, as
    ingress does; a stop of Compose's own is never restarted. uvicorn is its PID 1, no init before it: its re-raised
    SIGTERM after a graceful shutdown is then dropped, and it exits 0, which CI's stop proof checks."""
    assert service("api")["restart"] == "unless-stopped" and "init" not in service("api")


def test_web_reaches_a_restarted_api_through_dockers_dns() -> None:
    """`web` waits for a healthy API only when it starts; after that, nginx re-resolves `api` every 10 s, so an API
    restarted or recreated with another address is reached again without restarting `web`."""
    assert service("web")["depends_on"] == {"api": {"condition": "service_healthy"}}
    conf = NGINX.read_text()
    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in conf and "set $api http://api:8000;" in conf
    api = conf[conf.index("location /api/") :].split("}", 1)[0]
    assert "proxy_pass $api;" in api


def test_the_app_image_reports_a_native_crash_with_its_threads_stacks() -> None:
    """The owner's ruling O1: a native crash (temporalio's bridge, say) prints each thread's stack, files, functions and
    lines, never a value, instead of a bare 139."""
    image = (COMPOSE.parents[1] / "docker" / "app.Dockerfile").read_text()
    [env] = [line for line in image.splitlines() if line.startswith("ENV PATH=")]
    assert "PYTHONFAULTHANDLER=1" in env.split()


STOP_PROOF = "The long-running services stop on SIGTERM"
SERVICES = ("worker", "dispatcher", "api")
PERIODIC = ("retention", "audit_anchor")  # the dispatcher's periodic tasks, each with a stop line in its log
ALL_EXIT_0 = {name: 0 for name in SERVICES}
ALL_STOPPED = {*SERVICES, *PERIODIC}


def _stop_proof(tmp_path: Path, exits: dict[str, int], stopped: set[str]) -> subprocess.CompletedProcess[str]:
    """The CI step's script, run as GitHub runs it (`bash -eo pipefail`) against a stand-in `docker`: each service's
    exit code, and in its log the `<name>_stopped` line of each name in `stopped` (a periodic task's is in the
    dispatcher's)."""
    run = {step.get("name", ""): step for step in yaml.safe_load(CI.read_text())["jobs"]["e2e"]["steps"]}[STOP_PROOF]

    def log(service: str) -> str:
        names = [n for n in (service, *(PERIODIC if service == "dispatcher" else ())) if n in stopped]
        lines = ['some-1  | {"event": "stop_requested"}',
                 *(f'{service}-1  | {{"event": "{n}_stopped", "level": "info"}}' for n in names)]  # fmt: skip
        return "printf '%s\\n' " + " ".join(f"'{line}'" for line in lines)

    docker = tmp_path / "docker"
    docker.write_text("\n".join([
        "#!/bin/bash",
        'case "$*" in',
        f"  'compose stop {' '.join(SERVICES)}') ;;",
        "  'compose ps --all --quiet '*) echo \"id-${@: -1}\" ;;",
        *(f"  'inspect --format {{{{.State.ExitCode}}}} id-{name}') echo {code} ;;" for name, code in exits.items()),
        *(f"  'compose logs --no-color {name}') {log(name)} ;;" for name in SERVICES),
        '  *) echo "unexpected: docker $*" >&2; exit 2 ;;',
        "esac",
    ]) + "\n")  # fmt: skip
    docker.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", run["run"]], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=30)  # fmt: skip


@pytest.mark.parametrize(
    ("exits", "stopped", "passes"),
    [
        (ALL_EXIT_0, ALL_STOPPED, True),
        ({**ALL_EXIT_0, "worker": 137}, ALL_STOPPED, False),  # SIGKILLed at its grace
        (ALL_EXIT_0, ALL_STOPPED - {"dispatcher"}, False),  # exit 0, but not its own stop
        (ALL_EXIT_0, ALL_STOPPED - {"api"}, False),  # the API's shutdown didn't run to its end
        (ALL_EXIT_0, ALL_STOPPED - {"retention"}, False),  # the dispatcher's sweep never ended
        (ALL_EXIT_0, ALL_STOPPED - {"audit_anchor"}, False),  # nor its anchor
    ],
)
def test_cis_stop_proof_passes_only_when_each_service_stopped_itself(
    tmp_path: Path, exits: dict[str, int], stopped: set[str], passes: bool
) -> None:
    """Exit 0 is what only a stop of its own gives (Compose's SIGKILL is 137), with its `<service>_stopped` line and,
    for the dispatcher, its periodic tasks': no clock, so a slow runner can't fail it."""
    proof = _stop_proof(tmp_path, exits, stopped)
    assert (proof.returncode == 0) is passes, proof.stderr
    assert "unexpected: docker" not in proof.stderr


def test_the_stop_lines_ci_reads_are_the_ones_the_dispatcher_logs() -> None:
    import inspect

    from dewpoint.apps.dispatcher import periodic

    source = inspect.getsource(periodic.start)
    assert all(f'every("{name}", ' in source for name in PERIODIC)
    assert 'log.info(f"{name}_stopped")' in inspect.getsource(periodic.every)


def test_cis_stop_proof_runs_once_everything_else_the_job_proves_is_done() -> None:
    """It stops the services the earlier steps (the run, the schedule, the webhook, the end-to-end tests) need."""
    steps = [step.get("name", step.get("run", "")) for step in yaml.safe_load(CI.read_text())["jobs"]["e2e"]["steps"]]
    always = [i for i, step in enumerate(yaml.safe_load(CI.read_text())["jobs"]["e2e"]["steps"]) if "if" in step]
    assert steps.index(STOP_PROOF) == min(always) - 1
