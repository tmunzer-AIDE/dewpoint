# Dewpoint

Self-hosted, no-code automation for Juniper Mist. You draw a workflow in the browser; it starts by hand, on a
schedule or when a webhook arrives, and its steps call the Mist API, send notifications (email, Slack, Teams,
Google Chat, PagerDuty, syslog, webhooks), open ServiceNow records, or call any other HTTP API that answers in
JSON or text.

**Status:** pre-release. The editor, runs, schedules and webhook triggers work. A workflow can be archived and
restored but not yet deleted ([the plan](docs/superpowers/plans/2026-12-22-simplification.md)). There is no upgrade path between commits before
the first release: expect to start from an empty database.

## Quick start

On one host with Docker (Compose v2) and `openssl`:

```bash
./deploy/compose/setup.sh
```

The script writes `deploy/compose/.env` with generated secrets, builds the images, starts every service and prints
the command that creates the first administrator:

```bash
docker compose --project-directory deploy/compose exec api dewpoint admin init --email you@example.com
```

It asks for a password of 12 characters or more. Then:

1. Open <http://localhost:8080> and sign in. Enrol a passkey or an authenticator app: a second factor is required.
2. Create a tenant: your organisation's space for workflows, connections and runs.
3. Under **Connections**, add your Mist organisation (its cloud, its organisation ID and an API token).
4. Under **Workflows**, choose **New workflow**, pick what starts it, add steps, publish and run it.

Run `setup.sh` again after pulling a new version or editing `.env`: every step is safe to repeat.

More people: a platform admin adds accounts under **Settings → Users** and gives each a role under **Members &
roles**. Dewpoint sends no email, so the admin passes the first password on. When no admin can reach the web app:

```bash
docker compose --project-directory deploy/compose exec api dewpoint admin create-user --email you@example.com
```

```bash
docker compose --project-directory deploy/compose exec api dewpoint admin reset-password --email you@example.com
```

A new password ends that user's sessions, disconnects their AI agents and leaves their second factor as it is.

**Keep `deploy/compose/.env`.** It holds `DEWPOINT_KEK_B64`, the key that encrypts stored secrets such as API
tokens: without it they can't be read. Rotation: [`docs/operations/key-rotation.md`](docs/operations/key-rotation.md).

The audit log's signed anchors are written to a file on the `anchors` volume. Copy it off the host regularly:
[`docs/operations/audit.md`](docs/operations/audit.md#copy-the-anchors-off-the-host).

## Beyond localhost

Browsers require HTTPS for the session cookies and for passkeys. Put a TLS proxy in front of the `web` service
(published on `127.0.0.1:8080`) and set in `.env`:

- `DEWPOINT_PUBLIC_ORIGIN=https://<host>` and `DEWPOINT_RP_ID=<host>`;
- `DEWPOINT_TRUSTED_PROXIES` to the proxy's address or network, so each client keeps its own rate limits. Without a
  proxy, leave it empty: clients can't then forge their address.

Webhooks arrive on the same host, at `/hooks/<endpoint id>`
([`docs/operations/ingress.md`](docs/operations/ingress.md)).

An AI agent that speaks MCP, such as Claude Code, connects at `/mcp` and acts as the person who approved it. It writes,
validates and simulates workflow drafts, and runs workflows that a person published:
[`docs/operations/agents.md`](docs/operations/agents.md).

## What runs

| Service | |
|---|---|
| `web` | nginx: the web app, and the proxy to `api` and `ingress` |
| `api` | the HTTP API |
| `worker` | executes runs, on Temporal |
| `dispatcher` | starts queued runs, schedules and webhook events; deletes data past its retention, hourly; signs the audit log's chain heads every 15 minutes |
| `ingress` | receives webhooks |
| `cel-evaluator` | evaluates the expressions the worker hands off; no network, no secrets |
| `postgres` | the database: Dewpoint's data and Temporal's |
| `temporal`, `temporal-ui` | the workflow engine's server and its Web UI (<http://127.0.0.1:8233>, this host only) |

`migrate` runs once at each start: the database schema, then this build's node types. `temporal-schema` and
`temporal-namespace` do the same for Temporal.

Operations: [`deployment`](docs/operations/deployment.md), [`runs`](docs/operations/runs.md),
[`ingress`](docs/operations/ingress.md), [`retention`](docs/operations/retention.md),
[`audit`](docs/operations/audit.md), [`key rotation`](docs/operations/key-rotation.md),
[`outbound network access`](docs/operations/egress.md), [`the CEL evaluator`](docs/operations/cel-evaluator.md).

## Development

See [`CONTRIBUTING.md`](CONTRIBUTING.md). Security reports: [`SECURITY.md`](SECURITY.md).

Licensed under the Apache License 2.0.
