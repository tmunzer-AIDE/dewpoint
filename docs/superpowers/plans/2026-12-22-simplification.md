# Simplification plan

**Goal:** make Dewpoint usable by one organisation that hosts it itself, and remove the machinery that exists only
for many customer tenants, large scale or an upgrade history the project doesn't have.

**Approach:** four phases. Phase 1 adds what blocks ordinary use. Phase 2 removes whole mechanisms that sit beside
the engine. Phase 3 simplifies inside the engine, one cut at a time. Phase 4 is new work and is only listed.
Every task is one pull request that leaves `main` working.

**Stack:** unchanged (Python 3.12, FastAPI, Temporal, PostgreSQL, React 19).

**Based on:** the review of 2026-12-22 at `main` 3cc760b1, and the owner's two rulings of that day: the first
release is for a single organisation; taint tracking is among the cuts.

This plan is deliberately short. Each task says what goes, what replaces it, what is lost and how to tell it is
done. The detail of a task is worked out when the task starts, in its pull request, not in another plan document.

## Rules for the whole plan

- **No database is preserved.** Until the first release tag, a schema change edits the baseline migration (task
  2.1) and development databases are recreated. No online migrations, no upgrade notes.
- **No ABI ceremony.** `ENGINE_ABI` stays at 11 until the first release tag. An engine change re-records the
  replay histories in place; development workflows are republished.
- **A removal deletes its tests, migrations objects, CLI commands, API routes, frontend code, runbook and CI steps
  in the same pull request.** A task is done when a search for its names finds nothing.
- **Comments say what the code does.** When a file is touched, references to rulings, checkpoints, milestone
  numbers and commit hashes in it are removed. No bulk sweep.
- **Checks for every task:**
  - backend: `cd backend && uv run ruff check . && uv run mypy src && uv run lint-imports`, then the tests of the
    packages touched with `uv run pytest -n auto <paths>`; the whole suite before merge;
  - frontend, when touched: `cd frontend && npx pnpm@12.6.0 check:api && npx pnpm@12.6.0 lint && npx pnpm@12.6.0
    typecheck && npx pnpm@12.6.0 test`;
  - once per phase: the Compose run of task 1.2 end to end, then the Playwright specs.
- **Kept as they are:** the tenant model and row-level security, sign-in with mandatory MFA, roles and
  permissions, envelope encryption, the audit chain with a signed file anchor, the egress guard, the payload
  codec, the claim check for large values, the separate ingress process, the patched CEL wheel.

## Open decisions

| # | Decision | Recommendation |
|---|---|---|
| O1 | Temporal in Compose. Today it is Temporal's development server on a SQLite file, which Temporal doesn't recommend for production. | Decide in task 1.2 after reading Temporal's current self-hosting guidance: either keep the development server and say so in the README, or run the standard server on the same PostgreSQL. |
| O2 | The plans under `docs/superpowers/plans` (about 230,000 lines) describe a design this plan changes. | Remove them from `main` in task 2.8 (git history keeps them); keep the three specs with a "superseded in part" note. |
| O3 | Loop batches (task 3.4). | Measure first; cut only if the measurement allows. |

## Phase 1: usable

### 1.1 Runs start on any deployment

- **Goes:** the `production`/`development` distinction and its gate: the checks in admission, `start_run`, dispatch
  and matching; `apps/dispatcher/gate.py` and the `platform disable-production-runs` command; the gate's advisory
  lock; the hold on starts while retention is unhealthy (`core/retention/slo.py`), which only a production
  deployment applied; ingress's refusal outside development; `DEWPOINT_ENVIRONMENT`;
  `deploy/compose/docker-compose.dev.yml`; `GET /api/v1/platform/status` and the frontend's development banner.
- **Replaces it:** nothing for runs. Temporal's transport is one plain setting, `DEWPOINT_TEMPORAL_PLAINTEXT`
  (`true` in Compose, where Temporal is on the internal network; unset, with the existing TLS settings, for an
  external server).
- **Kept:** the deployment's record of its Temporal namespace (`dewpoint platform init-environment`, without its
  `--environment` option) and the namespace check before any process connects. Before the record exists, nothing
  starts (`environment_not_recorded`) and ingress refuses to start.
- **Left for 2.1:** the `environment` and `production_runs` columns and the SQL functions that read them. The
  application writes the constant `development` to the column, under which those functions restrict nothing.
- **Lost:** a switch that keeps a deployment from running anything until an operator says so, and starts waiting
  for a healthy retention sweep.
- **Done when:** plain `docker compose up` (no override file) starts a manual run that succeeds, and a search for
  `production_runs` (outside the model's column), `INSECURE_DEV` and `docker-compose.dev` finds nothing.

### 1.2 One command to a running system

- **Adds:** `deploy/compose/setup.sh`: writes `.env` with generated secrets if absent, runs
  `postgres/make-dev-ca.sh`, runs `docker compose up -d --build --wait`, records the schedule inventory's cutover
  (an upgrade step of earlier builds that a new database still needs; it goes with the baseline, 2.1), and prints
  the `dewpoint admin init` command. The `migrate` step also runs `dewpoint plugins sync`.
- **Changes:** webhook ingress starts with the other services: its Compose profile is gone, and
  `DEWPOINT_INGRESS_KEY_B64` is required.
- **Changes:** `README.md` rewritten: what Dewpoint does today, the one command, first sign-in, first connection,
  first workflow. The stale status paragraph and the sections on removed features go.
- **Changes:** `release.yml` builds and publishes the `cel-evaluator` image too (until task 3.3 removes it).
- **O1, decided (owner, 2026-12-22):** Compose runs Temporal's standard server on the same PostgreSQL (two
  databases of its own, a schema job before the server, a namespace job after it, the Web UI as its own service).
- **Done when:** on a clean checkout, `./deploy/compose/setup.sh` followed by the printed command gives a sign-in
  page, and CI's end-to-end job uses the same script.

### 1.3 Connections of every type

- **Changes:** `frontend/src/routes/Connections.tsx`. The add form lists every type from `GET
  /api/v1/connection-types` and renders the type's `config_schema`, then its `secret_schema` as password fields
  (`lib/connectionForm.ts`: every type's schemas are flat, so the editor's schema form isn't needed). Mist's cloud
  is chosen by host.
- **Changes:** `GET /api/v1/connection-types` also returns each type's `secret_schema` (names, titles and limits,
  never a value), and the plugins give their connection fields written titles ("Organization ID", "Webhook URL").
- **Adds:** edit (name and config), replace the secret, and delete, using the existing `PATCH` and `DELETE` routes.
  Delete asks for confirmation; the API still refuses while an enabled workflow or an unstarted run uses the
  connection, and its refusal now names those workflows.
- **Not included:** the API's advisory destination preflight from the old 4g proposal. The worker's guard still
  checks every request.
- **Done when:** a Slack connection created in the UI is offered by the Slack step's connection picker, and an
  end-to-end test covers create, edit and delete for one non-Mist type.

### 1.4 Users

- **Adds:** Settings → Users, for platform admins: list users (`GET /api/v1/admin/users`), create one (the existing
  `POST /api/v1/admin/users`), set a new password for one (`POST /api/v1/admin/users/{user_id}/password`, which
  ends that user's sessions, leaves their second factor as it is, and is audited).
- **Adds:** CLI `dewpoint admin create-user --email` and `dewpoint admin reset-password --email`, for an admin
  locked out of the UI.
- **Not included:** email invitations and self-service reset (both need outbound email settings); resetting a
  user's second factor; deactivating or deleting an account.
- **Done when:** a platform admin can create a second user in the UI, add them to the tenant, and that user can
  sign in and enrol MFA.

### 1.5 Remove a workflow

- **Adds:** `archived_at` on `workflows` (migration 0075). `POST …/workflows/{id}/archive` disables the workflow
  and hides it from the list; `POST …/workflows/{id}/restore` shows it again, disabled; an archived workflow isn't
  enabled until restored. Its schedules and webhook bindings stay and start nothing, because admission refuses a
  disabled workflow (schedules are also paused in Temporal, as on any disable).
- **Adds:** in the workflows list: Archive, an "Archived" view with Restore, and Duplicate (a new workflow from the
  same draft).
- **Deferred to after 2.2:** `DELETE …/workflows/{id}`. A workflow's versions are immutable by a trigger that only
  a tenant's erasure passes, and six tables name a workflow or its versions (schedules with their Temporal
  schedules among them). The baseline (2.1) and erasure's removal (2.2) simplify both; the delete goes in then.
- **Done when:** an archived workflow's schedule no longer fires and its webhook no longer matches, proved by a
  test for each.

### 1.6 A render error doesn't blank the app

- **Adds:** on the router's root, a screen for a render error (message, Reload button; the error goes to the
  console) and a not-found screen. Both replace the whole page, the navigation included.
- **Done when:** a test that throws in a route shows the message, and an unknown path shows the not-found page.

### 1.7 The Mist webhook trigger, confirmed (owner's action)

- The trigger's code says it isn't supported until a real Mist delivery confirms the `Authorization` header. This
  needs one delivery from a real Mist organisation to a Dewpoint endpoint. Once seen, the caveat is removed or the
  verification is corrected.

## Phase 2: remove what stands beside the engine

Order matters. 2.1 goes first, so later tasks delete objects from one file instead of adding migrations that drop
them. Erasure (2.2) goes before recovery (2.3) because it imports the evidence and blocker code.

### 2.1 One baseline migration

- **Goes:** the 75 revisions, `migrations/online.py`, `migrations/equivalents.py`, `core/platform/inventory.py` (a cutover for databases from
  before old migration 0040), `expected_0053.json`,
  `snapshot_0053.sql`, `backend/tests/migrations/` (except a test that the baseline applies and matches the models),
  `dewpoint deployment migrate`'s recording of intent and outcome, `DEWPOINT_EXPECTED_DATABASE`,
  `DEWPOINT_UPGRADE_SETTINGS_ATTESTED`, the `keys tick-cutover` and `schedules inventory-cutover` commands (the
  baseline records both cutovers), and the upgrade sections of `docs/operations/deployment.md`.
- **Replaces it:** one revision, `0001_baseline`, that executes `migrations/baseline.sql`: a schema-only dump of a
  database migrated to today's head, with its functions, policies and grants, and the rows a new database starts
  with. `tests/core/test_baseline.py` checks that it applies and matches the models.
- **Lost:** upgrading a database created by an earlier commit.
- **Done when:** a schema dump of a database built from the old chain equals one built from the baseline (checked
  once, in the pull request), and the whole suite passes on the baseline.

### 2.2 Tenant erasure

- **Goes:** `apps/erasure/`, `core/erasure/`, `core/models/erasure.py`, `apps/api/routes/erasure.py`, the erasure
  CLI commands, `docs/operations/erasure.md`, `core/tenancy/lifecycle.py` and its 19 call sites (`hold_shared`,
  `require_active`, `is_active`, `calls_allowed`), the `tenant_erasing` refusal in admission, dispatch, matching,
  ticks, schedule sync and plugin calls, and the erasure races handled in `apps/dispatcher/schedule_sync.py`.
- **Replaces it:** nothing. One organisation removes its data by removing the deployment.
- **Lost:** deleting one tenant's data from a shared deployment.
- **Done when:** a search for `erasure`, `erasing` and `tenant_lifecycle` finds nothing, and
  `schedule_sync.py` has lost its erasure branches.

### 2.3 Operator recovery and execution evidence

- **Goes:** `apps/dispatcher/evidence.py`, `commands.py`, `recovery.py`; `core/recovery.py`; `core/blockers.py`
  (the send-intent store of old migration 0054);
  `core/models/recovery.py`; `apps/cli/recovery.py`; `apps/api/routes/recovery.py`; `core/platform/boundary.py`,
  `apps/api/routes/namespace_boundaries.py`; the roles `dewpoint_recovery` and `dewpoint_start_check`;
  `deploy/temporal/` (the Go server and authorizer); `backend/tests/proofs/`, `backend/tests/qualification/`;
  `docs/operations/temporal-certificates.md` where it concerns them; `core/crypto/retire.py`'s dependence on
  evidence (its `run_histories` check; the payload floor, open runs, records, digests and schedule checks stay).
- **Kept:** `apps/dispatcher/observe.py` (the current build, which admission reads), `failures.py` (bounded
  retry) and `budget.py` (a pass's time budget).
- **Replaces it:** in `apps/dispatcher/reconcile.py`, a start whose outcome can't be read from Temporal for 10
  minutes is marked `failed` with reason `start_unknown`, and a run whose history Temporal no longer has, `failed`
  with `history_missing`. An admin re-runs it from the Runs page. A held item is released by deleting its
  `work_failures` row.
- **Lost:** proof that a run whose history was lost never executed anything. Rare; the run page says the outcome
  is unknown.
- **Done when:** the reconciler test for an unreadable start ends in `failed / start_unknown`, and a search for
  `evidence`, `recovery_` (outside MFA recovery codes) and `namespace_boundar` finds nothing in `apps/` and
  `core/`.

### 2.4 Ingress without a capacity budget

- **Goes:** the deployment-wide capacity budget and deferred triggers (the objects of old migration 0050),
  the capacity check in `apps/dispatcher/recount.py` (its recount of event counters stays),
  `core/platform/readiness.py`, `apps/api/routes/ingress_capacity.py`,
  the capacity CLI commands and their sections in `docs/operations/ingress.md`; the Compose `ingress` profile.
- **Replaces it:** the per-endpoint rate limit and size limit that ingress already applies. Ingress runs by
  default in Compose.
- **Lost:** a guarantee that one tenant's webhook volume can't delay another's.
- **Done when:** the Compose webhook check passes with no profile, and a search for `ingress_capacity` finds
  nothing.

### 2.5 Plugins without a lifecycle

- **Goes:** `core/plugins/lifecycle.py`, the `lifecycle` CLI group, its shared locks at publish, activation,
  admission, dispatch and run start (`apps/workflow_ops.py`, `apps/admission.py`, `apps/runs.py`,
  `apps/dispatcher/dispatch.py`, `core/workflows/service.py`), and `docs/operations/plugin-lifecycle.md`'s
  deprecation and retirement sections (including the config-migration sentence, which describes nothing built).
- **Kept:** `plugins sync`, the contract hash, and the loader's `version_unusable` refusal of a version whose node
  type the build lacks. `plugins sync` now warns about registered node types the build lacks.
- **Lost:** removing a node type's code in an orderly way while runs use it. Until then a node type is removed by
  a release note.
- **Done when:** publish, activate and start take no advisory lock on node types, and their tests pass.

### 2.6 Audit: the chain and a file anchor

- **Goes:** `core/audit/s3.py`, `monitor.py`, `administration.py`, `prune.py`, their settings
  (`DEWPOINT_AUDIT_S3_*`, the administration credentials) and CLI commands.
- **Kept:** the hash chain, the signed anchor file, `dewpoint audit verify`, `audit freshness`, and `audit anchor`
  as one pass by hand.
- **Adds to the UI:** nothing here; the audit log page is phase 4.
- **Lost:** a built-in off-host anchor. The README says to copy the anchor file off the host.
- **Done when:** `audit verify` passes in the Compose run and no setting names S3.

### 2.7 Four database roles, fewer containers

- **Roles:** `dewpoint_api`; `dewpoint_engine` (today's worker, dispatch and retention); `dewpoint_ingress`
  (unchanged: three functions, no table); `dewpoint_admin` (today's admin and auditor). Grants in the baseline are
  merged accordingly; `deploy/compose/initdb/10-roles.sh` follows. `pg_hba.conf`, `make-dev-ca.sh` and TLS between
  the services and Compose's PostgreSQL go.
- **Containers:** the retention loop and the audit-anchor loop become periodic tasks of the dispatcher process
  (`apps/dispatcher/periodic.py`); the `retention` and `audit-anchor` services go, and `dewpoint retention` and
  `dewpoint audit anchor` run one pass by hand. The anchor's health is the dispatcher's health check.
- **Result:** `.env` needs 4 database passwords instead of 7, beside the owner's and Temporal's; Compose runs
  postgres, temporal (with its schema, namespace and UI services), api, worker, dispatcher, cel-evaluator, ingress,
  web.
- **Lost:** a smaller blast radius per process, and retention or anchoring surviving a dispatcher that is down.
- **Done when:** the role × endpoint and row-level-security tests pass with four roles, and the SIGTERM check
  covers the merged loops.

### 2.8 One ABI's histories, and the documents

- **Goes:** `backend/tests/engine/replay/dewpoint-0.1.0+abi1` to `+abi10` (20 MB), `tests/engine/replay/gate.py`
  (the "never rewritten" rule was all it did) with its tests and its CI step, the
  `workflow.patched("cancel-pending-yield")` branch in `engine/runtime/execution.py` (the cancel is now
  unconditional), and the changelog comment in `engine/__init__.py`.
- **Kept:** `test_replay.py` over the current histories, re-recorded with `record.py` when the engine changes. The
  abi11 histories were re-recorded in place; none held the patch's marker.
- **Documents:** `docs/operations/` reduced to what still exists (deployment, runs, key rotation, audit, egress,
  ingress, retention, CEL evaluator), each rewritten to what an operator does; `temporal-certificates.md` goes, its
  part on an external Temporal folded into `deployment.md`. O2 is left open: `docs/superpowers/` is untouched.
- **Done when:** the replay test passes, and no runbook mentions a removed command.

## Phase 3: inside the engine

One cut per pull request, each with the replay histories re-recorded. Before each, the whole worker test suite is
green; after each, the same.

### 3.1 Loop state within fixed caps

- **Goes:** live-state spilling and segment collections: `engine/runtime/bounds.py`, the containers' claims, the
  live-state budget's enforcement and the segment collections in `scheduler.py`, their units in `execution.py`
  (results claimed before they merge, the 1 KiB floor sent to activities), the assemble, concat and forwarding
  forms of the spill activity in `apps/worker/claims.py`, the `segment` claim kind, and the open-iteration cap
  pinned in each version (`open_scopes_cap` and `loop_depth` in the two version tables): the cap is the constant
  100.
- **Stays:** the `claims.spill` activity in its plain form, a value the workflow holds written as a size claim. A
  command over the payload limit still has its largest values claimed first, a value many CEL binding sets share
  is still sent once, and a loop's collected list is written through it.
- **Replaces it:** fixed limits. A loop takes at most 10,000 items (the CSV row cap; `item_cap_exceeded` at run
  time, `loop.item_cap_exceeded` at publish for a list written in the workflow). What a loop collects, its values
  and failures together, is held in the workflow until it ends, at most 1 MiB (`loop_output_too_large`), and each
  list past 64 KiB is then claimed as one value. Nothing else leaves the workflow: a run that must continue as new
  with more than 1.5 MiB of state fails `snapshot_too_large`, and it continues early only while its state is under
  1 MiB.
- **Lost:** loops of 100,000 iterations with megabytes of live state; a loop collecting more than 1 MiB (at 10,000
  items, more than about 95 bytes each; a reference to a stored value counts 50 to 85 bytes); a long run holding
  more than 1.5 MiB of inline results at once (for example ten iterations at a time of several steps returning tens
  of kilobytes each), whatever its iteration count.
- **Done when:** a 10,000-row CSV loop completes in the work-unit test, and the snapshot stays under Temporal's
  payload limit in that test. Measured: 45,538 events in 204 executions, the longest history 449 events, the
  largest continued input 882,154 bytes with 90 bytes collected a row; at the cap, 1,096,332 bytes.

### 3.2 Claims by size, redaction in the run view

- **Goes:** taint tracking and declassification: `engine/taint.py`, `engine/cel/written.py`, the taint analysis and
  its fixpoint in `engine/graph/validate.py` (the `taint.*` diagnostics), the declassify entries of the graph
  model, the `workflow.declassify` permission and `declassify.forbidden`, the `taint` part of the validation
  answer, the taint columns of versions and draft snapshots, the claims' `sensitive_pointers`, claiming of what is
  sensitive, undeclared or repeats a secret in `engine/split.py` and the worker's claim activities (the evaluator's
  `tainted` and `decision` requests, the child input's re-claiming, the "plain data at a sensitive position"
  tripwire), and in the frontend the declassify panel and the code that kept its entries in step with the graph.
- **Kept:** claiming of values over 64 KiB; the payload codec; `x-sensitive` in schemas and the publish check that
  refuses a literal written at such a position; the run tree's secret index and its matcher. Also kept, because
  claims by size need them: `claims.derive` (whether a reference into a claim addresses anything, and a claim of
  its own past the pointer bound) and `claims.grant` with the owner-or-grant check on every read (a sub-flow reads
  its parent's claims, and its parent the child's result).
- **Replaces it:** sensitivity is read from the schema of the field. The `run_steps` projection redacts the
  positions a node's config and output schemas mark, as before. The strings at marked positions of a run's input,
  a step's config and a step's output join the secret index, beside the secrets of the connections the run opens;
  every row and every error message is masked against it. The run's input, read back for the run page, is redacted
  at the positions its schema marked when it was admitted, kept as a record beside the envelope (`marks`), and at
  each value claimed by size. In the editor's data tree and a step test's form, `sensitive` means the schema marks
  the field. Sensitive values otherwise travel in Temporal history, encrypted by the codec.
- **Lost:** keeping sensitive values out of Temporal history from someone who holds the tenant key; the rule that a
  decision over sensitive data must be declared at publish; tracking of derived values (a formula's result, a
  template's text, a transform's field, a variable, a loop's collected items, a sub-flow's output: shown as they
  are unless they repeat an indexed string of 4 characters or more, so a number, a boolean, a short string or a
  transformed secret is shown); "unknown counts as sensitive" (a field no schema declares, such as the answer of a
  free-form Mist API call or an undeclared input key, is shown and isn't indexed); the publish refusals of a
  sensitive wait duration, failure message or sub-flow input field; the refusal of a formula that reads run data
  and writes a fixed value at a sensitive position (a formula that reads no run data is still refused).
- **Done when:** a run over a schema-sensitive field shows `[redacted]` in the run page and in the API, the
  validator returns no declassify diagnostics, and a search for `taint` and `declassif` in `backend/src`,
  `backend/tests`, `frontend/src` and `docs/operations` finds nothing.

### 3.3 CEL in one place

- **First, check:** that the CEL runtime's iteration budget and an input-size cap bound one evaluation's time and
  memory without the static estimate (`engine/cel/caps.py` records a quadratic accumulator case). Run the existing
  gate tests with the estimator bypassed. If they don't hold, keep `estimate.py` as the bound and do only the
  second half of this task.
- **Goes, first half:** `engine/cel/estimate.py`, the cost side of `classify.py`, and the 1 ms pacing timers for
  CEL. An expression is evaluated in the workflow when all its inputs are in workflow state (so under 64 KiB), and
  in the `cel.evaluate` activity when an input is a claim handle.
- **Goes, second half:** `apps/cel_evaluator/`, `engine/cel/ipc.py`, `apps/cel_client.py`,
  `deploy/docker/cel-evaluator.Dockerfile`, the Compose service, the per-profile queues and
  `docs/operations/cel-evaluator.md`. The activity evaluates in the worker process, in a thread.
- **Lost:** isolation of the worker from an expression that crashes or exhausts the native runtime; an author in
  the organisation could take a worker down with a crafted expression, and Temporal would retry the step.
- **Done when:** Compose runs without the evaluator service, the CEL fuzz and gate tests pass against the worker
  path, and the `cel-gates` CI job is folded into the backend job.

### 3.4 Loop batches: measure, then decide

- **Measure:** with batches disabled in a branch, the event count and snapshot size of a 10,000-iteration loop of
  three steps at concurrency 10, as a work-unit test (events counted, not time).
- **If** continue-as-new keeps each run under Temporal's history limits: remove `LoopBatch` (`engine/runtime/
  workflow.py`, the budget protocol in `budget.py` and `execution.py`, its worker registration).
- **Otherwise:** keep batches and stop here; the reason is recorded in the pull request.

### 3.5 The editor component

- **Changes:** `frontend/src/routes/editor/Editor.tsx` (one 1,500-line component) split by concern into hooks
  beside it: draft saving and leaving, publish and activation, version viewing, keyboard and selection, history.
  No behaviour change; `Editor.test.tsx` passes unchanged and is then split along the same lines.
- **Also:** `src/test/nodeTypes.ts` generated from the backend's manifests by a script that CI checks, as
  `messageCases.json` already is.

## Phase 4: new work (not planned here)

In the order the review suggests: the live "Run step against Mist" dialog; Mist gaps (firmware upgrade, device
claim and assignment, array query parameters, a generic HTTP request step with headers and GET); pages for the
audit log, retention and webhook event history, whose APIs exist; then the AI sub-project.

## What to watch in review

- **A removed lock that also protected something else.** Tenant and node-type locks were taken "first, as every
  writer"; after 2.3 and 2.5, check each call site for a second purpose (the read-committed assertions stay).
- **Grants after the role merge (2.7).** The merged engine role can now delete retained data; no API path may use
  it.
- **Redaction after 3.2.** Every place that shows run data (run page, samples, simulation results, logs, error
  messages, exports) must still redact schema-sensitive positions; one test per surface.
- **Workflow-task time after 3.3.** An inline evaluation near the caps must not trip Temporal's deadlock detector;
  the gate tests cover the worst cases found so far.
- **Archived workflows (1.5).** A run already queued when its workflow is archived: it runs; nothing new is
  admitted.
