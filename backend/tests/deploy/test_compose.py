# SPDX-License-Identifier: Apache-2.0
"""Compose's wiring (`deploy/compose/docker-compose.yml`), rendered as Compose renders it for a `.env` whose Temporal
namespace isn't the default."""

import re
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

COMPOSE = Path(__file__).parents[3] / "deploy" / "compose" / "docker-compose.yml"
ENV = {
    "POSTGRES_PASSWORD": "owner-pw",
    "DEWPOINT_API_DB_PASSWORD": "api-pw",
    "DEWPOINT_ADMIN_DB_PASSWORD": "admin-pw",
    "DEWPOINT_AUDITOR_DB_PASSWORD": "auditor-pw",
    "DEWPOINT_WORKER_DB_PASSWORD": "worker-pw",
    "DEWPOINT_DISPATCH_DB_PASSWORD": "dispatch-pw",
    "DEWPOINT_INGRESS_DB_PASSWORD": "ingress-pw",
    "DEWPOINT_RETENTION_DB_PASSWORD": "retention-pw",
    "DEWPOINT_TEMPORAL_DB_PASSWORD": "temporal-pw",
    "DEWPOINT_KEK_B64": "k" * 44,
    "DEWPOINT_INGRESS_KEY_B64": "i" * 44,
    "DEWPOINT_AUDIT_SIGNING_KEY_B64": "s" * 44,
    "DEWPOINT_TEMPORAL_NAMESPACE": "dewpoint-ci",
    # The administration sink's (2b-4b M4 recovery): D6's bucket, and the migrate step's own put-only identity
    "DEWPOINT_AUDIT_S3_BUCKET": "audit-anchors",
    "DEWPOINT_AUDIT_S3_PREFIX": "deployment-1/",
    "DEWPOINT_ADMINISTRATION_AWS_ACCESS_KEY_ID": "administration-put-only",
    "DEWPOINT_ADMINISTRATION_AWS_SECRET_ACCESS_KEY": "administration-secret",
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


def test_the_migrate_step_alone_records_its_migration_off_the_host_with_its_own_put_only_identity() -> None:
    """The owner's review of gate C (finding 2): `migrate` runs `dewpoint deployment migrate`, which refuses in
    production without the administration sink. `.env`'s bucket and the sink's credentials reach that step, and no
    other service holds the credentials."""
    assert "dewpoint deployment migrate;" in service("migrate")["command"][2]
    migrate = environment("migrate")
    assert (migrate["DEWPOINT_AUDIT_S3_BUCKET"], migrate["DEWPOINT_AUDIT_S3_PREFIX"]) == (
        "audit-anchors",
        "deployment-1/",
    )
    assert (migrate["AWS_ACCESS_KEY_ID"], migrate["AWS_SECRET_ACCESS_KEY"]) == (
        "administration-put-only", "administration-secret")  # fmt: skip
    compose: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())
    for name, other in compose["services"].items():
        given = other.get("environment") or {}
        held = {rendered(str(v)) for v in (given.values() if isinstance(given, dict) else given)}
        assert name == "migrate" or not held & {"administration-put-only", "administration-secret"}, name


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


def test_the_dispatcher_runs_as_the_dispatch_role_on_the_recorded_namespace() -> None:
    """Engine 2b spec §7.3, §14: `dewpoint dispatcher` (with its reconciler) logs in as `dewpoint_dispatch`, and checks
    the namespace the migrate step recorded before it connects to Temporal (§2.1)."""
    dispatcher, env = service("dispatcher"), environment("dispatcher")
    assert dispatcher["command"] == ["dewpoint", "dispatcher"]
    assert env["DEWPOINT_DATABASE_URL"] == "postgresql+asyncpg://dewpoint_dispatch_login:dispatch-pw@postgres/dewpoint"
    assert (env["DEWPOINT_TEMPORAL_ADDRESS"], env["DEWPOINT_TEMPORAL_NAMESPACE"]) == ("temporal:7233", "dewpoint-ci")
    assert dispatcher["depends_on"]["migrate"] == {"condition": "service_completed_successfully"}
    assert dispatcher["depends_on"]["temporal-namespace"] == {"condition": "service_completed_successfully"}


def test_a_stopping_dispatcher_outlasts_a_starts_deadline() -> None:
    """A start in flight when the dispatcher is stopped gets its answer, or its deadline, before the process goes."""
    from dewpoint.apps.dispatcher.dispatch import START_DEADLINE

    grace = service("dispatcher")["stop_grace_period"]
    assert grace.endswith("s") and int(grace[:-1]) > START_DEADLINE.total_seconds()


# The processes that talk to Temporal: Compose's own, on the internal network, without TLS
TEMPORAL_CLIENTS = ("worker", "dispatcher", "retention", "api")


def test_plain_compose_reaches_its_own_temporal_in_plaintext_and_needs_no_override() -> None:
    """Compose runs as it is: every process that talks to Temporal connects to Compose's own server in plaintext, by
    one setting an operator turns off for an external Temporal. CI runs the same file, with no override."""
    for name in TEMPORAL_CLIENTS:
        assert environment(name)["DEWPOINT_TEMPORAL_PLAINTEXT"] == "true"
    assert "DEWPOINT_ENVIRONMENT" not in environment("migrate")
    assert not COMPOSE.with_name("docker-compose.dev.yml").exists()
    assert "COMPOSE_FILE" not in CI.read_text()


def test_a_dispatcher_that_exits_is_restarted() -> None:
    """The whole-branch review: a dispatcher process that ends (whatever the cause) comes back, so queued runs keep
    starting once what stopped it recovers."""
    assert service("dispatcher")["restart"] == "unless-stopped"


def test_the_database_init_makes_an_ingress_login_from_its_password() -> None:
    """2b-3b: ingress logs in as `dewpoint_ingress_login`, which a fresh database's init creates in the group role, from
    `DEWPOINT_INGRESS_DB_PASSWORD`; CI writes one like every other login's."""
    assert environment("postgres")["DEWPOINT_INGRESS_DB_PASSWORD"] == "ingress-pw"
    init = (COMPOSE.parent / "initdb" / "10-roles.sh").read_text()
    assert '-v ingress_pw="$DEWPOINT_INGRESS_DB_PASSWORD"' in init
    assert "CREATE ROLE dewpoint_ingress_login LOGIN PASSWORD :'ingress_pw' IN ROLE dewpoint_ingress;" in init
    assert "rolname='dewpoint_ingress') THEN CREATE ROLE dewpoint_ingress NOLOGIN" in init
    assert "DEWPOINT_INGRESS_DB_PASSWORD=" in (COMPOSE.parent / ".env.example").read_text()


def test_the_database_init_makes_a_retention_login_from_its_password() -> None:
    """2b-4 (engine 2b spec §10.3): retention logs in as `dewpoint_retention_login`, which a fresh database's init
    creates in the group role, from `DEWPOINT_RETENTION_DB_PASSWORD`; CI writes one like every other login's."""
    assert environment("postgres")["DEWPOINT_RETENTION_DB_PASSWORD"] == "retention-pw"
    init = (COMPOSE.parent / "initdb" / "10-roles.sh").read_text()
    assert '-v retention_pw="$DEWPOINT_RETENTION_DB_PASSWORD"' in init
    assert "CREATE ROLE dewpoint_retention_login LOGIN PASSWORD :'retention_pw' IN ROLE dewpoint_retention;" in init
    assert "rolname='dewpoint_retention') THEN CREATE ROLE dewpoint_retention NOLOGIN" in init
    assert "DEWPOINT_RETENTION_DB_PASSWORD=" in (COMPOSE.parent / ".env.example").read_text()


def test_retention_runs_as_its_own_login_without_a_key_and_comes_back() -> None:
    """§10.3: `dewpoint retention` is its own process, as the only login that deletes retained data. It never decrypts
    anything, so it holds no key-encryption key; one that ends comes back, since the SLO needs a sweep a day. It carries
    tenant erasures on too (2b-4a M4), through Temporal, with a plain client that decodes nothing."""
    retention = service("retention")
    assert retention["command"] == ["dewpoint", "retention"]
    env = environment("retention")
    assert env == {
        "DEWPOINT_DATABASE_URL": "postgresql+asyncpg://dewpoint_retention_login:retention-pw@postgres/dewpoint",
        "DEWPOINT_TEMPORAL_ADDRESS": "temporal:7233",
        "DEWPOINT_TEMPORAL_NAMESPACE": "dewpoint-ci",
        "DEWPOINT_TEMPORAL_PLAINTEXT": "true",
    }
    assert not [name for name in env if "KEK" in name]
    assert retention["restart"] == "unless-stopped" and "ports" not in retention
    assert retention["read_only"] is True and retention["cap_drop"] == ["ALL"]
    done = {"condition": "service_completed_successfully"}
    assert retention["depends_on"] == {"migrate": done, "temporal-namespace": done}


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
    for name in ("setup.sh", "postgres/make-dev-ca.sh"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes((COMPOSE.parent / name).read_bytes())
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


def test_the_anchor_job_stops_on_sigterm_and_a_failed_run_ends_it_visibly() -> None:
    """The owner's rulings A1, A5: the anchor job is `dewpoint audit anchor --every`, a process that stops itself on
    SIGTERM (no shell at PID 1 dropping it); a failed run ends the container, never restarted, so a job that stopped
    anchoring shows in `docker compose ps -a`."""
    anchor = service("audit-anchor")
    assert anchor["command"] == ["dewpoint", "audit", "anchor", "--every", "900"]
    assert anchor["restart"] == "no" and "init" not in anchor


def test_the_anchor_jobs_health_outlasts_a_run_cut_by_a_stop() -> None:
    """Its healthcheck's freshness window is at least twice its cadence: a run cut or skipped by a stop or a restart
    never turns it unhealthy, a job that stopped anchoring does."""
    anchor = service("audit-anchor")
    every = int(anchor["command"][anchor["command"].index("--every") + 1])
    test = anchor["healthcheck"]["test"]
    assert test[:4] == ["CMD", "dewpoint", "audit", "freshness"]
    assert int(test[test.index("--max-age-minutes") + 1]) * 60 >= 2 * every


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


STOP_PROOF = "The long-running services stop on SIGTERM (the owner's rulings V1, V2)"


def _event(name: str) -> str:
    """A service's stop line names it as its log events are named: `audit-anchor`'s is `audit_anchor_stopped`."""
    return name.replace("-", "_")


def _stop_proof(tmp_path: Path, exits: dict[str, int], stopped: set[str],
                event: Callable[[str], str] = _event) -> subprocess.CompletedProcess[str]:  # fmt: skip
    """The CI step's script, run as GitHub runs it (`bash -eo pipefail`) against a stand-in `docker`: each service's
    exit code, and its log's stop line (`event(name)_stopped`) where `stopped` names it."""
    run = {step.get("name", ""): step for step in yaml.safe_load(CI.read_text())["jobs"]["e2e"]["steps"]}[STOP_PROOF]
    docker = tmp_path / "docker"
    docker.write_text("\n".join([
        "#!/bin/bash",
        'case "$*" in',
        f"  'compose stop {' '.join(SERVICES)}') ;;",
        "  'compose ps --all --quiet '*) echo \"id-${@: -1}\" ;;",
        *(f"  'inspect --format {{{{.State.ExitCode}}}} id-{name}') echo {code} ;;" for name, code in exits.items()),
        *(f"  'compose logs --no-color {name}') echo '{name}-1  | {{\"event\": \"{event(name)}_stopped\", \"level\": "
          f"\"info\"}}' ;;" for name in stopped),
        "  'compose logs --no-color '*) echo 'some-1  | {\"event\": \"stop_requested\"}' ;;",
        '  *) echo "unexpected: docker $*" >&2; exit 2 ;;',
        "esac",
    ]) + "\n")  # fmt: skip
    docker.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", run["run"]], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=30)  # fmt: skip


SERVICES = ("worker", "dispatcher", "retention", "audit-anchor", "api")
ALL_EXIT_0 = {name: 0 for name in SERVICES}


@pytest.mark.parametrize(
    ("exits", "stopped", "event", "passes"),
    [
        (ALL_EXIT_0, set(SERVICES), _event, True),
        ({**ALL_EXIT_0, "worker": 137}, set(SERVICES), _event, False),  # SIGKILLed at its grace
        (ALL_EXIT_0, {"worker", "retention", "audit-anchor", "api"}, _event, False),  # exit 0, but not its own stop
        ({**ALL_EXIT_0, "audit-anchor": 1}, set(SERVICES) - {"audit-anchor"}, _event, False),  # an anchor run failed
        (ALL_EXIT_0, set(SERVICES) - {"api"}, _event, False),  # the API's shutdown didn't run to its end
        (ALL_EXIT_0, set(SERVICES), lambda name: name, False),  # `audit-anchor_stopped`: no process logs that
    ],
)
def test_cis_stop_proof_passes_only_when_each_service_stopped_itself(
    tmp_path: Path, exits: dict[str, int], stopped: set[str], event: Callable[[str], str], passes: bool
) -> None:
    """Exit 0 is what only a stop of its own gives (Compose's SIGKILL is 137, a failed anchor run's 1), with its
    `<service>_stopped` line: no clock, so a slow runner can't fail it."""
    proof = _stop_proof(tmp_path, exits, stopped, event)
    assert (proof.returncode == 0) is passes, proof.stderr
    assert "unexpected: docker" not in proof.stderr


def test_cis_stop_proof_runs_once_everything_else_the_job_proves_is_done() -> None:
    """It stops the services the earlier steps (the run, the schedule, the webhook, the end-to-end tests) need."""
    steps = [step.get("name", step.get("run", "")) for step in yaml.safe_load(CI.read_text())["jobs"]["e2e"]["steps"]]
    always = [i for i, step in enumerate(yaml.safe_load(CI.read_text())["jobs"]["e2e"]["steps"]) if "if" in step]
    assert steps.index(STOP_PROOF) == min(always) - 1
