# Live run of one writing draft step: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** from the editor's Test tab, run one writing action step of a draft for real after the person types the
connection's name, with the server verifying the confirmation and each lower layer opening only on a recorded fact.

**Architecture:** the existing draft-run request gains `confirm`. Admission verifies it and stores
`write_confirmed` on the request row; dispatch copies it to the run row and into `RunInput`. The workflow's target
guard, the worker's connection lookup and the worker's read-only wire rule each read that fact (the worker from the
database row) and open for the one target step.

**Tech stack:** Python 3.12, FastAPI, SQLAlchemy, Temporal, PostgreSQL; React 19, TanStack Query, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-23-live-write-step-design.md`

## Global constraints

- Sign off every commit (`git commit -s`); new source files start with the SPDX header.
- `ENGINE_ABI` stays 11. If a recorded history changes, re-record
  `backend/tests/engine/replay/dewpoint-0.1.0+abi11` in place with `backend/tests/engine/replay/record.py`.
- The database changes only through the baseline: write SQL to a file and regenerate `backend/migrations/baseline.sql`
  from a scratch database (`pg_dump --schema-only`, header and seed section kept). No new migration revision, no
  hand-edited dump.
- The four layers stay independent: none trusts another's check. The worker reads `write_confirmed` from the `runs`
  row, never from the workflow's input.
- No new table, permission, background process or route.
- Frontend commands run from `frontend/` as `npx pnpm@12.6.0 <script>`. UI follows
  `docs/superpowers/plans/2026-10-05-editor-ui-4-outline.md` sections 3 and 6 (orange only where a real call is or
  will be made; none of the banned decorative patterns; tokens only).
- When a route or response model changes: `cd backend && uv run dewpoint api openapi > ../frontend/src/api/openapi.json`,
  then `cd frontend && npx pnpm@12.6.0 gen:api`.
- Before a push: `uv run pytest tests/probes -n auto -q` and
  `uv run dewpoint api openapi | diff -u ../frontend/src/api/openapi.json -` (must print nothing).
- `core/audit/service.record` refuses a details key containing `password`, `secret`, `token`, `code` or
  `credential`.

## Review focus

Each line names where its test lives.

1. A confirmation replayed for something else: the same `Idempotency-Key` with a different step, values or
   confirmation must conflict; a new key without `confirm` must be refused (Task 2).
2. A confirmed run opening a connection for a step that isn't its target, or a connection outside the snapshot's
   graph (Task 4).
3. A connection renamed between opening the dialog and confirming: refused `live_write_unconfirmed`, nothing sent,
   and the dialog reads the name again (Tasks 2 and 5).
4. A step with two connection fields: the name to type is that of the first field with a value, in ascending order
   of field name (the declared order isn't stored); the other connection's name is refused (Task 2).
5. A published-version row or a simulated draft row carrying `write_confirmed`: the database refuses it (Task 1).

---

### Task 1: the recorded fact

**Files:**
- Modify: `backend/migrations/baseline.sql` (regenerated), `backend/src/dewpoint/core/models/requests.py`,
  `backend/src/dewpoint/core/models/runs.py`
- Test: `backend/tests/core/runs/test_draft_shape.py`, `backend/tests/core/test_baseline.py` (existing check)

**Interfaces:**
- Produces: columns `run_requests.write_confirmed` and `runs.write_confirmed`
  (`boolean NOT NULL DEFAULT false`); model attributes `RunRequest.write_confirmed: Mapped[bool]` and
  `Run.write_confirmed: Mapped[bool]`.

- [ ] **Step 1: failing tests** in `test_draft_shape.py`, in the file's existing style (insert a row, expect
  `IntegrityError`), for each of `run_requests` and `runs`:
  - `write_confirmed = true` on a published-version row: refused;
  - `write_confirmed = true` on a draft row with `mode = 'simulate'`: refused;
  - `write_confirmed = true` on a draft row with `mode = 'live'` and a target step: accepted;
  - `write_confirmed` omitted: defaults to false.
- [ ] **Step 2:** run `uv run pytest tests/core/runs/test_draft_shape.py -q`. Expected: the new tests fail (column
  missing).
- [ ] **Step 3:** SQL change file: add both columns; drop and re-create `run_requests_draft_shape` and
  `runs_draft_shape` as today's expression `AND (NOT write_confirmed OR (draft_snapshot_id IS NOT NULL AND mode =
  'live' AND target_step_id IS NOT NULL))`. Regenerate the baseline. Add the two model attributes.
- [ ] **Step 4:** `uv run pytest tests/core/runs/test_draft_shape.py tests/core/test_baseline.py -q`. Expected: pass.
  `git diff --stat backend/migrations/baseline.sql`: only the two tables' lines change.
- [ ] **Step 5:** commit `feat(db): a draft run's confirmed write is recorded on its request and run`.

### Task 2: admission and the route

**Files:**
- Modify: `backend/src/dewpoint/apps/admission.py`, `backend/src/dewpoint/apps/workflow_ops.py`,
  `backend/src/dewpoint/apps/api/routes/simulations.py`, `backend/src/dewpoint/apps/api/responses.py` (only if the
  response shows the fact), `frontend/src/api/openapi.json`, `frontend/src/api/schema.d.ts` (regenerated)
- Test: `backend/tests/apps/test_admission_drafts.py`, `backend/tests/apps/api/test_simulations_api.py`

**Interfaces:**
- Consumes: Task 1's `RunRequest.write_confirmed`.
- Produces:
  - `SimulateIn.confirm: str | None = None` (max length 200);
  - `admission.Simulation.confirm: str | None = None`, included in `digested()` when the target is given;
  - `admission.admit_draft(..., may_publish: bool)`: whether the caller holds `workflow.publish`;
  - `admission.PublishRequiredError` (no row, no audit entry; the route maps it to 403 `{"error": "forbidden"}`);
  - reasons `LIVE_STEP_NO_CONNECTION = "live_step_no_connection"` and
    `LIVE_WRITE_UNCONFIRMED = "live_write_unconfirmed"`, both 422 (added to the route's `refused` set);
  - `workflow_ops.writes(checked, step_id) -> bool`: an action whose node type's side effect isn't `none`;
  - `workflow_ops.confirmation_name(s, tenant_id, checked, step_id) -> tuple[uuid.UUID, str] | None`: the id and
    stored name of the connection in the step's first connection field with a value (ascending field name), or None
    when the step names none.

- [ ] **Step 1: failing admission tests** (`test_admission_drafts.py`, with the existing draft fixtures and the
  testkit's writing node), live with a target step:
  - a writing action, `confirm` equal to the connection's name: admitted, `request.write_confirmed is True`;
  - `confirm` absent, empty, wrong, differently cased: refused `live_write_unconfirmed`, a refused row and a
    `run.request` audit entry whose details hold `writes: True` and `connection_id`;
  - `confirm` with surrounding whitespace: admitted;
  - a control step with a correct-looking `confirm`: `live_step_not_read_only`;
  - a writing action naming no connection: `live_step_no_connection`;
  - a writing action whose connection is in error: `connection_unusable`, before the confirmation is compared;
  - two connection fields: the first field's name admits, the second's is refused (Review focus 4);
  - the connection renamed after the client read it: the old name is refused (Review focus 3);
  - `may_publish=False` with a writing target: `PublishRequiredError`, and no `run_requests` row and no audit entry
    exist afterwards; with a reading target it is admitted as today;
  - a reading action with any `confirm`: admitted, `write_confirmed is False`;
  - the admitted entry's audit details hold `writes: True` and `connection_id`;
  - same idempotency key, then a different `confirm`, different values or a different step: 
    `IdempotencyConflictError`; an exact retry returns the same request (`new is False`) (Review focus 1).
- [ ] **Step 2:** run the file. Expected: the new tests fail.
- [ ] **Step 3:** implement in `_draft_frozen`, in this order for a live target: `live_step_not_read_only` when the
  target isn't an action; for a writing action: `PublishRequiredError` when `may_publish` is false (raised before
  any row is written, after the draft's revision, validity and target checks); `live_step_no_connection`;
  `connection_unusable` (existing helper); `live_write_unconfirmed` unless `confirm.strip()` equals the stored
  name exactly. Set `write_confirmed` on the frozen row. Add `writes` and `connection_id` to the audit details of
  admitted and refused entries for a writing target. A reading target keeps today's path.
- [ ] **Step 4: failing route tests** (`test_simulations_api.py`): the body takes `confirm`; an editor's confirmed
  write is 202; an operator-with-edit-like role lacking `workflow.publish` is 403 `forbidden` (build the role the
  way the file's other permission tests do); `live_write_unconfirmed` and `live_step_no_connection` are 422 with
  `messages`; `confirm` over 200 characters is 422.
- [ ] **Step 5:** implement the route: pass `confirm` into `Simulation` and
  `may_publish=P.WORKFLOW_PUBLISH in ROLE_PERMISSIONS[ctx.role]` into `admit_draft`; map the new error and reasons.
  Update the route's docstring. Regenerate the API schema and client.
- [ ] **Step 6:** `uv run pytest -n auto tests/apps/test_admission_drafts.py tests/apps/api/test_simulations_api.py
  tests/apps/api/test_openapi.py -q`. Expected: pass. `uv run dewpoint api openapi | diff -u
  ../frontend/src/api/openapi.json -` prints nothing.
- [ ] **Step 7:** commit `feat(api): a draft's writing step is admitted live on a typed confirmation`.

### Task 3: dispatch and the workflow

**Files:**
- Modify: `backend/src/dewpoint/engine/runtime/activities.py` (`RunInput`),
  `backend/src/dewpoint/engine/runtime/workflow.py` (`_target_refused`),
  `backend/src/dewpoint/apps/dispatcher/dispatch.py` (the run row and `RunInput`)
- Test: `backend/tests/apps/worker/test_run_graph_seeded.py`, the dispatcher's draft-run tests under
  `backend/tests/apps/dispatcher` (`git grep -ln target_step_id backend/tests/apps/dispatcher` names the file),
  `backend/tests/engine/replay/test_replay.py`

**Interfaces:**
- Consumes: `RunRequest.write_confirmed`, `Run.write_confirmed`.
- Produces: `RunInput.write_confirmed: bool = False`; the run row created at dispatch carries the request's value.

- [ ] **Step 1: failing tests:** in `test_run_graph_seeded.py`: a live targeted run of the testkit's writing node
  with `write_confirmed=False` ends `seeded_live_refused` (existing behaviour, keep its test); with `True` it runs
  the step; a control step with `True` ends `seeded_live_refused`. In the dispatcher test: a request with
  `write_confirmed=True` yields a run row with it true and a `RunInput` with it true; false stays false.
- [ ] **Step 2:** run them. Expected: the new ones fail.
- [ ] **Step 3:** add the field; `_target_refused` refuses a live target when the step is a control step, or when
  it isn't read-only and `start.write_confirmed` is false; dispatch copies the value in both places.
- [ ] **Step 4:** `uv run pytest -n auto tests/apps/worker/test_run_graph_seeded.py tests/apps/dispatcher
  tests/engine/replay -q`. Expected: pass. If a replay history fails only because `RunInput` gained a field,
  re-record in place and rerun.
- [ ] **Step 5:** commit `feat(engine): a confirmed writing step runs live alone`.

### Task 4: the worker

**Files:**
- Modify: `backend/src/dewpoint/apps/worker/network.py` (`DbConnections.named_by`, `DbConnections.reads_only`)
- Test: `backend/tests/apps/worker/test_draft_live_step.py`

**Interfaces:**
- Consumes: `Run.write_confirmed`.
- Produces: no new names. `named_by` returns a draft run's target step's connections when the node reads **or** the
  run's row has `write_confirmed`; `reads_only` is true for a draft-snapshot run unless its row has
  `write_confirmed`.

- [ ] **Step 1: failing tests**, in the file's existing end-to-end style (admission, dispatch, `RunGraph`, a local
  server):
  - a confirmed writing step sends its POST once, the step succeeds, its row's outcome is `applied`, and a secret
    echoed in the answer is masked in the stored preview;
  - the same step in a draft run whose row has `write_confirmed = false` (forced past admission as the file's
    existing "write node" test does) opens no connection and the server receives nothing;
  - a confirmed run asked for a connection by a step that isn't its target gets none (`named_by` at the attempt
    level) (Review focus 2);
  - a confirmed run cannot open a connection that isn't in the snapshot's `connection_ids` (Review focus 2);
  - the existing tests stay: a reading step of a draft still cannot POST (`read_only`), an unsettled attempt is
    read-only, a published-version attempt is unaffected.
- [ ] **Step 2:** run the file. Expected: the new tests fail.
- [ ] **Step 3:** select `Run.write_confirmed` in both functions and apply the rule above. Update both docstrings.
- [ ] **Step 4:** `uv run pytest -n auto tests/apps/worker -q`. Expected: pass.
- [ ] **Step 5:** commit `feat(worker): a confirmed draft write opens its step's connection and the wire`.

### Task 5: the editor

**Files:**
- Modify: where the draft-run request is built and sent with `mode: "live"` (under
  `frontend/src/routes/editor/simulation/`: `TestTab.tsx`, `LiveStepDialog.tsx`, `lifecycle.ts`, `useSimulation.ts`;
  the request takes `confirm`), `Refusal.tsx` (sentences for the two
  new codes if it maps codes), `frontend/src/routes/editor/Editor.tsx` only if `canPublish` must be passed down
- Test: `frontend/src/routes/editor/simulation/TestTab.live.test.tsx`, a new
  `LiveStepDialog.test.tsx`, `Refusal.test.tsx`

**Interfaces:**
- Consumes: the regenerated client's `confirm` field (Task 2); `canPublish(role)` from `lib/workflows.ts`.
- Produces: `LiveStepDialog` props gain `writes: boolean` and `connectionName: string`; its confirm callback is
  called with the typed text for a writing step (`onConfirm(confirm?: string)`).

- [ ] **Step 1: failing tests:**
  - Test tab: the live button is drawn for a writing action that names a connection when the role may publish; not
    drawn for a writing action without a connection, for a control step, or for a writing action when the role may
    not publish; drawn as today for reading actions, with or without a connection.
  - Dialog, writing step: shows the connection's name, the operation, the values with sensitive ones as "hidden",
    the sentence that the request changes the real system and may not be undoable, and the text field; the confirm
    button is disabled until the field equals the name (after trimming), and case matters; confirming sends
    `mode: "live"` with `confirm` set to the typed text.
  - Dialog, reading step: unchanged (no field; `confirm` not sent).
  - `live_write_unconfirmed` from the server: its sentence shows, and the connections query is refetched so the
    dialog shows the current name (Review focus 3). `live_step_no_connection` shows its sentence.
- [ ] **Step 2:** `npx pnpm@12.6.0 test -- simulation`. Expected: the new tests fail.
- [ ] **Step 3:** implement. The button keeps the `live-outline` variant and its existing label rule. The dialog's
  field is a labelled text input ("Type the connection's name to confirm") with the name shown beside it; no
  autofill of the name; Enter submits only when enabled.
- [ ] **Step 4:** `npx pnpm@12.6.0 check:api && npx pnpm@12.6.0 lint && npx pnpm@12.6.0 typecheck &&
  npx pnpm@12.6.0 test`. Expected: all pass.
- [ ] **Step 5:** commit `feat(editor): a writing step runs live after its connection's name is typed`.

### Task 6: the runbook and the whole check

**Files:**
- Modify: `docs/operations/runs.md` (section "Running one step of a draft for real"),
  `docs/superpowers/plans/2026-12-22-simplification.md` (task 4.1's "Not built" line)

- [ ] **Step 1:** rewrite the section: who may run a writing step (the four permissions), the typed confirmation,
  what is recorded (`write_confirmed`, the audit entry with the connection), that nothing previews the request, the
  two new refusal codes, and that an unknown outcome is never retried.
- [ ] **Step 2:** the whole check, from `backend/`: `uv run ruff check . && uv run ruff format --check . &&
  uv run mypy src && uv run lint-imports`; `uv run pytest -n auto tests/core tests/apps
  --ignore=tests/apps/cel_evaluator -q`; `uv run pytest -n auto tests/deploy tests/plugins tests/sdk tests/engine
  -q`; `uv run pytest tests/apps/cel_evaluator -q`; `uv run pytest tests/probes -n auto -q`; the OpenAPI diff.
  From `frontend/`: `check:api`, `check:node-types`, `lint`, `typecheck`, `test`. Expected: all pass.
- [ ] **Step 3:** a Compose run (`./deploy/compose/setup.sh` from a scratch copy, the CI job's proofs, the
  Playwright specs). A live write is not exercised there: it needs a real connection.
- [ ] **Step 4:** commit `docs: a draft's writing step, run for real`.
