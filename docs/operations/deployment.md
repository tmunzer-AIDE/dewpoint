# Deployment

Dewpoint runs on one host with Docker Compose. This page covers starting it, its settings, the database logins,
Temporal, updating, stopping and backups. The quick start is in the [README](../../README.md).

## Start

```bash
./deploy/compose/setup.sh
```

The script needs Docker with Compose v2, and `openssl`. It:

1. writes `deploy/compose/.env` with generated passwords and keys, unless the file exists;
2. builds the images and starts every service (`docker compose up -d --build --wait`);
3. prints the command that creates the first administrator.

Run it again after pulling a new version or editing `.env`. Every step is safe to repeat.

## What runs

| Service | What it does | Database login |
|---|---|---|
| `postgres` | PostgreSQL 16: Dewpoint's database, and Temporal's two | |
| `migrate` | runs once at each start, then exits ([below](#the-migrate-step)) | owner, then `dewpoint_admin_login` |
| `api` | the HTTP API | `dewpoint_api_login` |
| `worker` | executes runs, on Temporal | `dewpoint_engine_login` |
| `dispatcher` | starts queued runs, schedules and webhook events; sweeps retention; signs audit anchors | `dewpoint_engine_login` |
| `ingress` | receives webhooks | `dewpoint_ingress_login` |
| `cel-evaluator` | evaluates expressions for the worker; no network, no secrets | none |
| `web` | nginx: the web app, and the proxy to `api` and `ingress`; published on `127.0.0.1:8080` | none |
| `temporal-schema`, `temporal-namespace` | run once at each start: Temporal's schema, then its namespace | `temporal` |
| `temporal` | Temporal's server | `temporal` |
| `temporal-ui` | Temporal's Web UI, on `127.0.0.1:8233` only: it has no sign-in | none |

More on each: [runs](runs.md) (worker and dispatcher), [ingress](ingress.md), [the CEL evaluator](cel-evaluator.md),
[retention](retention.md), [audit](audit.md), [outbound network access](egress.md), [key rotation](key-rotation.md).

## Settings in `.env`

`setup.sh` generates the first group. `deploy/compose/.env.example` lists them for a file written by hand.

| Setting | |
|---|---|
| `POSTGRES_PASSWORD` | The database owner's password. |
| `DEWPOINT_API_DB_PASSWORD`, `DEWPOINT_ENGINE_DB_PASSWORD`, `DEWPOINT_INGRESS_DB_PASSWORD`, `DEWPOINT_ADMIN_DB_PASSWORD` | The four logins' passwords. Letters and digits only: each sits inside a URL. |
| `DEWPOINT_TEMPORAL_DB_PASSWORD` | Temporal's login. |
| `DEWPOINT_KEK_B64` | The key-encryption key: 32 bytes in base64. **Losing it makes every stored secret unreadable.** |
| `DEWPOINT_INGRESS_KEY_B64` | Seals webhook endpoints' secrets. |
| `DEWPOINT_AUDIT_SIGNING_KEY_B64` | Signs audit anchors. |
| `DEWPOINT_PUBLIC_ORIGIN` | The origin browsers use, such as `https://dewpoint.example.com`. Default `http://localhost:8080`. |
| `DEWPOINT_RP_ID` | The passkeys' relying-party id: the public host name. Default `localhost`. |

Optional:

| Setting | Default | |
|---|---|---|
| `DEWPOINT_TRUSTED_PROXIES` | none | Addresses or networks of the TLS proxy in front of `web`. Leave empty without one. |
| `DEWPOINT_HOOKS_SUBNET` | `172.31.255.248/29` | The network between `web` and `ingress`. Change it if it overlaps one of the host's. |
| `DEWPOINT_TEMPORAL_NAMESPACE` | `default` | The Temporal namespace. Recorded at the first start; it can't change afterwards. |
| `DEWPOINT_TEMPORAL_VERSION` | `1.33.0` | The Temporal server's and its schema tool's image version. |
| `DEWPOINT_TEMPORAL_UI_VERSION` | `2.56.1` | The Temporal Web UI's image version. |
| `DEWPOINT_KEK_ID`, `DEWPOINT_KEK_PREVIOUS_B64`, `DEWPOINT_KEK_PREVIOUS_ID` | `env-1`, none | For a KEK rotation ([key rotation](key-rotation.md)). |
| `DEWPOINT_INGRESS_KEY_ID`, `DEWPOINT_INGRESS_KEY_PREVIOUS_B64`, `DEWPOINT_INGRESS_KEY_PREVIOUS_ID` | `ingress-1`, none | For an ingress key rotation. |

Beyond localhost, browsers require HTTPS for sessions and passkeys: put a TLS proxy in front of `web`, set
`DEWPOINT_PUBLIC_ORIGIN` and `DEWPOINT_RP_ID` to the public host, and `DEWPOINT_TRUSTED_PROXIES` to the proxy.

## The migrate step

`migrate` runs before the other services at every start, and they wait for it to succeed. It runs, in order:

| Command | As | What it does |
|---|---|---|
| `dewpoint deployment migrate` | the owner | Creates the schema in an empty database, and leaves a database that has it as it is. |
| `dewpoint platform init-environment` | the owner | Records the Temporal namespace, once. The same value again changes nothing; another is refused. |
| `dewpoint plugins sync` | `dewpoint_admin_login` | Registers this build's node types and its CEL profile. |
| `dewpoint keys ensure-tenants` | `dewpoint_admin_login` | Gives a data key and an inbound keypair to any tenant without one. |

When it fails, nothing else starts. Read its output:

```bash
docker compose --project-directory deploy/compose logs migrate
```

**`plugins sync`** prints `added <n>, unchanged <m>`. Two other outcomes:

- `WARNING: this build lacks <node types>, registered by an earlier build`: an earlier build registered node types
  this one doesn't have. The start goes on. A workflow version that uses one can't run on this build: its runs fail
  with `version_unusable` until the workflow is published again without it.
- `ERROR: the contract of <node types> changed` (exit 2): a node type's contract differs from the one registered
  under the same version. The build is wrong: a changed node type needs a new version number.

**There is no upgrade path between commits before the first release.** The schema is one baseline, and a change to
it edits that baseline. A database created by an earlier commit may not match the code: start from an empty
database (`docker compose --project-directory deploy/compose down --volumes` deletes the database, Temporal's
state and the audit anchors).

## Database roles and logins

Dewpoint's database has four roles, and each service logs in with a login of exactly one. Row-level security
confines a tenant's rows to sessions scoped to that tenant.

| Role | Login | Used by | May |
|---|---|---|---|
| `dewpoint_api` | `dewpoint_api_login` | `api` | serve the web app: accounts, tenants, workflows, connections; admit runs |
| `dewpoint_engine` | `dewpoint_engine_login` | `worker`, `dispatcher` | start and execute runs, write their steps, delete data past retention, record audit anchors |
| `dewpoint_ingress` | `dewpoint_ingress_login` | `ingress` | call three functions; no table |
| `dewpoint_admin` | `dewpoint_admin_login` | `migrate`, key and egress commands | manage keys, the node type registry and the egress allowlist |

The owner (`dewpoint_owner`) creates the schema and is used by `migrate` only. The logins and Temporal's databases
are created when the PostgreSQL volume is first initialised (`deploy/compose/initdb/10-roles.sh`). Changing a
password in `.env` afterwards doesn't change it in the database: change it there too, with `ALTER ROLE`.

Connections between the services and PostgreSQL use Compose's internal network, without TLS.

## Temporal

Compose runs Temporal's standard server as one process, with its state in the same PostgreSQL: the `temporal` and
`temporal_visibility` databases. `temporal-schema` brings their schemas to the server's version before each start,
and `temporal-namespace` creates the namespace, with 7 days of retention, if it isn't there.

- **Upgrade Temporal one minor version at a time** (`DEWPOINT_TEMPORAL_VERSION`): Temporal supports no skipped
  minor version.
- The Web UI at <http://127.0.0.1:8233> shows runs' workflows. Their payloads are encrypted with the tenant's data
  key: ids, types and times are readable, values are not.
- Don't edit a Dewpoint schedule in Temporal's UI: the dispatcher keeps Temporal's schedules in step with its own
  table.

Every process that talks to Temporal (the worker, the dispatcher, and the commands that ask Temporal) compares its
`DEWPOINT_TEMPORAL_NAMESPACE` with the recorded one before it connects, and exits 2 when they differ or nothing is
recorded.

### An external Temporal

The Compose file connects the worker and the dispatcher to its own Temporal, in plain text on the internal network
(`DEWPOINT_TEMPORAL_PLAINTEXT=true`). To use another Temporal, add a Compose override that sets these on `worker`
and `dispatcher`, and mounts the files they name:

| Setting | |
|---|---|
| `DEWPOINT_TEMPORAL_ADDRESS` | `host:port` of the Temporal frontend. |
| `DEWPOINT_TEMPORAL_PLAINTEXT` | `false`. |
| `DEWPOINT_TEMPORAL_TLS_CA` | A CA file the server's certificate is verified against. The system roots when unset. |
| `DEWPOINT_TEMPORAL_TLS_SERVER_NAME` | The name verified, when it isn't the address's host. |
| `DEWPOINT_TEMPORAL_TLS_CERT`, `DEWPOINT_TEMPORAL_TLS_KEY` | Mutual TLS: the client's certificate and key files. |
| `DEWPOINT_TEMPORAL_BEARER_TOKEN_FILE` | A file holding a JWT the server's claim mapper accepts. Not a Temporal Cloud API key. |

Set exactly one of mutual TLS or the token file. Both, neither, a certificate without its key, or a file that can't
be read stops the process at start, with the setting named.

- A client certificate is read when the process connects: after replacing the files, restart the worker and the
  dispatcher.
- The token file is read again every minute: a replaced token needs no restart.
- The namespace must exist, with a retention of at most 30 days and archival disabled.

Check what a deployment reaches:

```bash
dewpoint temporal check
```

It prints the address, the namespace, its retention and its archival. It exits 1 on a problem (a plain-text
connection, a retention over 30 days, archival enabled, or a Temporal that doesn't answer), and 2 when the settings
are refused or the namespace isn't the recorded one. With Compose's own Temporal it always reports the plain-text
connection.

## Builds

Each build has a build id, `dewpoint-<version>+abi<engine ABI>`. A run finishes on the build it started on, and new
runs start on the **current** build.

Compose runs one build at a time: its worker makes its own build current as it starts
(`DEWPOINT_WORKER_SET_CURRENT=true`).

```bash
docker compose --project-directory deploy/compose exec worker dewpoint deployment status
```

```text
current: dewpoint-0.1.0+abi11
dewpoint-0.1.0+abi11  current
```

`dewpoint deployment set-current --build-id <build id>` makes another build current; it waits up to `--wait`
seconds (60 by default) for one of that build's workers to poll. It is needed only where two builds' workers run
side by side, which Compose doesn't do.

## Updating

```bash
git pull
./deploy/compose/setup.sh
```

- **Let runs end first.** Replacing the worker removes the old build's only worker. A run still going on the old
  build waits until a worker of that build polls again.
- **When the engine ABI changed**, workflow versions published for the old one no longer start: their queued runs
  are cancelled with `engine_abi_changed`. Publish each workflow again.
- Before the first release, a schema change means an empty database ([above](#the-migrate-step)).

## Stopping and restarting

`docker compose stop`, `restart` and a recreate by `up` send SIGTERM. Each service stops at a safe point and exits 0:

| Service | On SIGTERM | Compose waits |
|---|---|---|
| `worker` | Stops polling. Lets running step attempts and evaluations finish within `DEWPOINT_WORKER_SHUTDOWN_GRACE_S` (30 by default), then cancels them. | 45 s |
| `dispatcher` | Ends the cycle in hand; gives a retention sweep or an anchoring pass in hand 5 seconds. | 20 s |
| `api`, `ingress` | Finish the requests in flight. | 10 s |

A step attempt cancelled at the end of the grace ends as on a lost worker: retried, or `outcome_unknown` when its
request may have been sent. A dispatcher cycle cut by Compose's wait loses nothing: the next dispatcher resumes or
settles what it held. A second SIGTERM ends the worker or the dispatcher at once.

`worker`, `dispatcher`, `api`, `ingress`, `temporal` and `temporal-ui` restart by themselves when they end
(`restart: unless-stopped`).

## Health

```bash
docker compose --project-directory deploy/compose ps -a
```

| Service | Healthy when | When it isn't |
|---|---|---|
| `api`, `ingress` | `GET /health/ready` answers 200 | the database is unreachable, or the process is down |
| `dispatcher` | `dewpoint audit freshness --max-age-minutes 30` passes | audit anchoring has been stuck for 30 minutes ([audit](audit.md)) |
| `cel-evaluator` | its `--health` check passes | [the CEL evaluator](cel-evaluator.md) |
| `temporal` | port 7233 accepts connections | read `logs temporal`, and `temporal-schema`'s output |

The worker has no Compose health check. It checks itself at start and every 30 seconds: that its KEK wraps and
unwraps a key, and that its database role has the grants it needs. A worker that fails the check stops polling and
exits 3; Compose restarts it. The dispatcher starts runs only while every live worker of the current build is
healthy, so an unhealthy worker shows as runs that stay queued.

Exit codes to recognise in `ps -a`:

| Exit | Meaning |
|---|---|
| 0 | stopped by itself, after SIGTERM |
| 2 | refused to start: the Temporal namespace isn't the recorded one, a Temporal setting is refused, or (ingress) the KEK is in its environment |
| 3 | the worker's self-check failed: wrong KEK, or missing grants |
| 137 | killed by Compose at the end of its wait |

## If the database is unavailable

- Steps never write to the database themselves. The worker writes each step's progress through one activity that
  retries until the database answers, so rows catch up afterwards and no step's effect repeats.
- Processes cache a tenant's data key for 5 minutes. In an outage longer than that, step attempts that start or
  end fail: they are retried, or end `outcome_unknown` when their request may have been sent. Expect failed steps
  after a long outage, and run those runs again.
- Ingress answers 503 to webhooks, and the `api` and `ingress` health checks fail.

## Backups

Back up three things, together:

1. **The PostgreSQL cluster**: Dewpoint's database and Temporal's two.

   ```bash
   docker compose --project-directory deploy/compose exec postgres pg_dumpall -U dewpoint_owner > dewpoint.sql
   ```

2. **`deploy/compose/.env`**: the KEK above all. A database backup can't be read without the KEK that was current
   when it was taken ([key rotation](key-rotation.md#backups)).
3. **The audit anchors' file**, copied off the host ([audit](audit.md#copy-the-anchors-off-the-host)).
