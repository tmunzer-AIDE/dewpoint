# Simplification plan

**Goal:** make Dewpoint usable by one organisation that hosts it itself, and remove the machinery that exists only
for many customer tenants, large scale or an upgrade history the project doesn't have.

**Approach:** four phases. Phase 1 adds what blocks ordinary use. Phase 2 removes whole mechanisms that sit beside
the engine. Phase 3 simplifies inside the engine, one cut at a time. Phase 4 is new work, set out when it started.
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
    typecheck && npx pnpm@12.6.0 test`, and `npx pnpm@12.6.0 check:node-types` when a flow node's manifest
    changes;
  - once per phase: the Compose run of task 1.2 end to end, then the Playwright specs.
- **Kept as they are:** the tenant model and row-level security, sign-in with mandatory MFA, roles and
  permissions, envelope encryption, the audit chain with a signed file anchor, the egress guard, the payload
  codec, the claim check for large values, the separate ingress process, the patched CEL wheel.

## Open decisions

| # | Decision | Recommendation |
|---|---|---|
| O1 | Temporal in Compose. Today it is Temporal's development server on a SQLite file, which Temporal doesn't recommend for production. | Decide in task 1.2 after reading Temporal's current self-hosting guidance: either keep the development server and say so in the README, or run the standard server on the same PostgreSQL. |
| O2 | The plans under `docs/superpowers/plans` (about 230,000 lines) describe a design this plan changes. | Remove them from `main` in task 2.8 (git history keeps them); keep the three specs with a "superseded in part" note. |
| O3 | Loop batches (task 3.4). | Answered by the measurement in 3.4: kept. One shape fails without them (a loop that collects close to 1 MiB while its steps return tens of kilobytes). The owner may overturn it by accepting that loss. |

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
- **Control steps:** no manifest describes what a control step shows, so the validator works it out from the
  schemas its config reads, by position: a transform's fields, a filter's kept items, a loop's `collect`, a
  sub-flow's output schema, a timer's config (shown by a simulation). A reference read at or under a marked part
  marks its field. Publish and a draft snapshot store these schemas, reduced to their marks (`sensitive.marking`),
  for the steps that have a mark (`step_schemas`, `{}` for most versions); the worker loads them with the version
  and redacts the row with them, and an assignment with the variables schema. Derived values are still not tracked.
- **Lost:** keeping sensitive values out of Temporal history from someone who holds the tenant key; the rule that a
  decision over sensitive data must be declared at publish; tracking of derived values (a formula's result and a
  template's text, wherever they are written: a transform's field, a variable no schema marks, a loop's collected
  items, a sub-flow's output; shown as they are unless they repeat an indexed string of 4 characters or more, so a
  number, a boolean, a short string or a transformed secret is shown); "unknown counts as sensitive" (a field no schema declares, such as the answer of a
  free-form Mist API call or an undeclared input key, is shown and isn't indexed); the publish refusals of a
  sensitive wait duration, failure message or sub-flow input field; the refusal of a formula that reads run data
  and writes a fixed value at a sensitive position (a formula that reads no run data is still refused).
- **Done when:** a run over a schema-sensitive field shows `[redacted]` in the run page and in the API, the
  validator returns no declassify diagnostics, and a search for `taint` and `declassif` in `backend/src`,
  `backend/tests`, `frontend/src` and `docs/operations` finds nothing.

### 3.3 CEL in one place

- **Checked first, and it doesn't hold:** the CEL runtime's only budget is a count of comprehension iterations
  (10,000 an evaluation). It has no deadline and counts neither bytes nor work, and an evaluation holds the
  interpreter lock from start to end. Measured on the patched wheel, each probe in a process of its own:
  - memory: `l.map(x, x)` keeps every accumulator copy, 20 MiB for 1,000 items, 90 for 2,000, 321 for 4,000 and
    1,750 for 9,999 (a list of 9,999 numbers is 20 KiB of JSON); `l.all(x, size(s + … + s) > 0)` with 24 terms
    takes 926 MiB with a list of 200 and a string of 16 KiB, and the operating system killed the process with
    9,999 items and a string of 40 KiB;
  - time: `l.all(x, !s.contains('ab'))` costs 8.6 ns for each byte of `s` at each iteration (3.4 s of CPU at
    9,999 x 40 KB, in 1 MiB of memory), so about 340 s at the activity's 4 MiB request, for each such term;
  - in a thread: another Python thread, ticking every 10 ms, ran once during a 1.4 s evaluation;
  - the gates with the estimator bypassed: the workflow-task gate (`test_gate_cost.py`, inputs within the old
    caps) measured 8 s to 119 s of CPU between two yield points against its target of 1 s (python calls 8.4 s,
    regex 48 s, search 94 s, text 119 s, up to 1.1 s for one evaluation).
- **So nothing goes.** `engine/cel/estimate.py`, the cost side of `classify.py` and the pacing timers are what
  bound an evaluation inside a workflow task, and stay. The evaluator service stays too: its forked child, with
  256 MiB of address space and 5 s of CPU and of wall-clock time, is the only bound on an expression the
  estimator sends to the activity, and nothing in the worker process can stop a native evaluation once it runs.
  In a thread, a plain `map` over a 10,000-item list would take 1.75 GB of the worker's memory, and a search over a
  large string would stop every activity and heartbeat of that worker for minutes. That is more than the loss this
  task accepted (a crafted expression taking a worker down).
- **Stays as it is:** the `cel-gates` CI job (the evaluator's tests fork from a single-threaded process, on Linux),
  the Compose service, the per-profile queue, `docs/operations/cel-evaluator.md`.
- **To cut it later** the runtime itself must enforce a deadline and a memory limit (a change to the patched
  wheel), or every expression must be refused at publish unless the estimator bounds it, which loses expressions
  over large values.

### 3.4 Loop batches: measured, and kept

- **Measured:** each loop shape twice, as shipped and with every iteration inline in the run (the 100-item
  threshold lifted in the test, no source change), ten iterations at a time, three steps an iteration. Counted from
  the histories on the time-skipping server; the wait, cancel, iteration-cap and wall-time cases on Temporal's
  development server, which enforces its limits. `tests/apps/worker/test_loop_inline_probe.py`, run by hand
  (`DEWPOINT_PROBE`).
  - 10,000 iterations inline: 124,595 events in 32 executions (31 continues), the longest history 4,057 events and
    2.1 MB, the largest continued input 180,856 bytes. With batches: 127,843 events in 101 executions, no
    continue, the longest history 1,286 events.
  - History limits hold inline in every shape: at most 4,345 events (Temporal warns at 10,240 and stops at 51,200)
    and 6.1 MB (10 MiB, 50 MiB) in one execution, since a run drains at 4,000 events or 8 MiB whatever it holds.
  - Largest continued input inline, of the 1,572,864 bytes allowed: 10,000 iterations collecting 94 characters
    each (1,039,000 bytes collected), 1,040,638; every third of 10,000 failing with `on_item_error: continue`,
    565,373; 250 iterations of 4,000 characters, 650,497; 20 x 500 nested, 106,920 (100 x 100 runs inline either
    way: 30,432); 1,000 iterations asleep across 7 continues, 63,459.
  - The shape that fails: 2,000 iterations collecting 480 characters (980 KB in the end), each step returning tens
    of kilobytes. Inline, the collected list and the open iterations' results travel in one continued input:
    1,317,427 bytes with 16,000-character results, 1,555,726 with 30,000 (1.1% under the limit), and with 40,000
    the run fails `snapshot_too_large` at iteration 1,672, its 5,017 step rows written. With batches the three
    succeed: the run holds the list and never continues, and a batch carries only its own iterations (at most
    617,797 bytes with 30,000-character results, 891,202 with 40,000).
  - Kept either way: a cancel mid-loop (3,000 iterations, cancelled at 1,500: the run ends cancelled, no row left
    `running`), a step row per iteration (30,001 rows at 10,000), the iteration budget (lowered to 2,500, a loop
    of 3,000 fails `iteration_cap_exceeded` with exactly 2,500 used), and at most 100 open iterations in one
    execution (91 activities at once in the nested shapes).
  - Batches buy no parallelism for one loop: its batches run one after the other. On the development server the
    inline run is faster: 5.8 s against 10.1 for 1,000 iterations, 17 against 27.5 for 3,000, 57 against 93 for
    10,000. Nested, batches use more events (20 x 500: 221,231 in 159 executions against 115,838 in 28). By the
    code, not measured: only a loop over more than 100 items inside two levels of loops runs wider with batches,
    each batch having its own 100 open iterations and 100 outstanding activities.
- **So nothing goes.** Without batches, a loop over more than 100 items that collects close to its 1 MiB while its
  steps return tens of kilobytes would fail part-way, after the steps of the iterations before it ran, where it
  completes today. `LoopBatch`, the batch's share of the budget protocol, `dewpoint.close_batch` and
  `runs.unconfirmed_batches` stay as they are; the replay histories are unchanged.
- **To cut it later** the collected list and the open iterations must fit one continued input together: a lower
  cap on what a loop collects, or a collected list written out before the loop ends. Either is a design change,
  the owner's to make; so is accepting the loss above, which the measurement leaves as the only one found.
- **Not settled by the measurement:** iterations that wait, inline, past 1,000 iterations. On the time-skipping
  server such a run stalled after 20 continues (the server refused a workflow task, `invalid history builder
  state for action`, as the run continued with its timers asleep); on the development server 1,000 iterations
  completed across 7 continues.

### 3.5 The editor component

- **Changed:** `frontend/src/routes/editor/Editor.tsx` (1,611 lines, one component holding every concern) is 967:
  the page that loads the workflow, then a component that composes hooks and draws (about 360 lines of
  composition and canvas commands, 460 of JSX). No behaviour change: no `data-testid`, role, label or text moved,
  and the order of the effects is the one the component had.
- **The hooks, beside it,** each owning one concern:
  - `useDraftHistory`: the undo history (the document drawn, the document as of now, an edit recorded, a step back
    or forward).
  - `useDraftSync`: the saver and its state; says a failed save.
  - `useLeaving`: the one decision an exit asks (the router's blocker, sign-out, a closed tab), the question, and
    the hold on the document once an exit is agreed to.
  - `useDraftCheck`: the saved draft's check, what only a publication found, and the per-step counts drawn from
    the two.
  - `usePublishing`: publish and make active, their confirmation, and the read that settles an answer lost.
  - `useVersionView`: a version on the canvas in the draft's place.
  - `useUnappliedEdits`: what is typed in a panel and not in the draft, what a step's drawer and the Triggers panel
    may do, and settling every edit at once.
  - `useLanding` and `useFocusWhenEditingStops`: where focus goes when a panel closes, a button goes, or editing
    stops.
  - `simulation/useResultOnCanvas`: a simulation's tags on the canvas and what changed since it ran.
  - `editorKeys` is a plain function, not a hook (it holds no state): the canvas's keys, Escape while placing, and
    Ctrl or Cmd+Z with the focus repair after it.
- **Left in the component:** the canvas commands (add, connect, delete, nudge, place), the export, and the save a
  simulation waits for. Each reads a dozen of the component's values, so a hook for them would take them all as
  parameters. The hooks that need something declared after them (`change`, `whenSettled`, `focus`, the check's
  `validate`) are given it as a function called later, as the component already did.
- **Tests:** `Editor.test.tsx` (2,403 lines, 156 tests) passed unchanged against the split component, and was
  then split by concern into nine files (`Editor.test.tsx` for the canvas and its keys, and `.saving`, `.check`,
  `.publish`, `.focus`, `.unapplied`, `.drawer`, `.triggers`, `.simulation`), the bodies moved as they were, the
  shared setup in `editorHarness.tsx`. The same 156 tests; the suite is 132 files and 1,734 tests, as before in
  124.
- **The node types the tests use:** `src/test/nodeTypes.ts` is generated, the flow plugin's eleven node types as
  `GET /api/v1/node-types` serves them: `dewpoint plugins node-types-fixture` prepares the manifests as
  `plugins sync` does, orders each object's keys as the registry's `jsonb` column gives them back, and passes them
  through the route's own rows and answer model (`palette`, which the route now calls too). `pnpm gen:node-types`
  writes the file; `pnpm check:node-types` fails on a difference, in CI's frontend job after `check:api`; a backend
  test holds the file to the generator and the generator to the API's answer read through PostgreSQL. The made-up
  types (a bare type with a given schema, the Acme service's steps) moved to the hand-written
  `src/test/madeUpTypes.ts`.
- **What the generated file showed:** the hand-kept one listed a step's fields in the order its config class
  declares them, and the API serves them in the registry's key order (shortest name first), which is the order the
  editor draws. Two assertions in `schemaForm.test.ts` changed to that order (Loop's options: collect, item_cap,
  concurrency, on_item_error; Run workflow: input, then workflow_id). The fixture also gained what the hand-kept
  one left out (icons, output schemas, four node types).

## Phase 4: new work

The phase was only listed when this plan was written. Its sub-tasks were set when it started, from what the code
held then. One pull request for the phase.

### 4.1 One read-only step of a draft, run for real

- **Built:** the draft-run request takes `mode: "simulate" | "live"` (default simulate). A live run needs a target
  step that is an action whose node type declares `side_effect: none`, and the caller needs `workflow.edit`,
  `run.start` and `connection.use`. Refusals: `live_step_required`, `live_step_not_read_only`,
  `connection_unusable` (a connection in error blocks a live step; a simulation still only reports it).
- **Below admission, each on its own:** the workflow refuses any other live target (`seeded_live_refused`); a draft
  run opens a connection only for its target step, read from the snapshot; every outbound channel of a draft
  attempt is read-only on the wire (GET and HEAD without a body over HTTP; websockets, SMTP send, raw TCP and UDP
  refused, code `read_only`); the two draft-shape CHECK constraints allow `live` only with a target step.
- **Editor:** in the Test tab, under "Simulate step", an orange-outline "Run step against Mist…" button, drawn only
  for such steps. Its dialog names the connection, the operation and the values, and says the request only reads.
  The result carries the Live chip wherever a simulated one says simulated.
- **Built since:** live runs of steps that write, after the connection's name is typed; no preview.
- **Not covered by Playwright:** a live step needs a real connection, and the deployed stack has no test plugin.

### 4.2 Mist gaps and a generic HTTP step

- **Mist, built:** `mist.site_devices.upgrade`, `mist.org_inventory.claim`, `mist.org_inventory.assign`,
  `mist.org_inventory.unassign` (all `ambiguous`), and the reads `mist.site_device_versions.list` and
  `mist.org_device_versions.list`. The four writes belong to their own nodes only: `mist.api.write` reaches none
  of their routes, and no node can send another `op` to the inventory. Claim codes are `x-sensitive`.
- **Mist, left:** array query parameters stay refused. The OpenAPI gives no encoding, so
  `backend/tests/probes/mist_query_arrays.py` asks a real organisation (four GETs) which one Mist reads. Site-wide
  and org-wide upgrades, and an upgrade-status read (the API has none for one device), are not released. `serials`
  on assign and unassign is unverified against Mist.
- **HTTP, built:** plugin `http`. Connection type "HTTP API": a base URL and, optionally, one secret header whose
  name the user chooses (`ConfigHeaderAuth`, SDK 0.9.0). Nodes `http.get` (`none`) and `http.request` (POST, PUT,
  PATCH, DELETE; `ambiguous`), with `path` under the base URL, `query` (arrays as repeated keys), `headers` and a
  JSON `body`. Output `{status, content_type, body}`, the body capped at 1 MiB. Both simulate without sending.
- **HTTP, left:** OAuth token refresh, form and multipart bodies, response headers, per-step secret headers, mTLS.
- A connection that stores no secret may change its host without giving one; one that stores a secret may not.

### 4.3 Pages for the audit log, retention and webhook events

- **Built, under Settings:** "Audit log" (admin and owner; who, action, target, details; a filter by exact action;
  "Load more"), "Data retention" (every role reads it, admin and owner change it; lowering asks first), and each
  webhook endpoint's events (status filter, the tenant's usage, cancel one or all waiting).
- **API:** typed responses for these routes; audit entries gain `actor_email` and the list an `action` filter; the
  retention read returns its bounds and default.
- **Left:** sweep status, a tenant-wide event list, replay, a link from an event to its runs, audit filters other
  than the action.

### 4.4 The AI sub-project

An MCP server with OAuth sign-in is built from `docs/superpowers/specs/2026-12-23-mcp-oauth-design.md`: part 1, the
sign-in and `whoami`, and part 2, the tools that find step types, write, validate and simulate a draft, and start a
published workflow. The in-app assistant and an agent step remain not started.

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
