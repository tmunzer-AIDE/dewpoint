# Runs

A run executes one published version of a workflow on Temporal. This page follows a run from its start to its end:
what each process does, the settings, what failure looks like and what to do.

## From a start to a run

1. **Admission.** A start is first a *request*, written to the database. Requests come from the web app or the
   API (a person's start, a re-run, a CSV start), from a schedule's tick, from a webhook event
   ([ingress](ingress.md)), or from `dewpoint dev run`. The API never talks to Temporal.
2. **Dispatch.** The `dispatcher` starts each queued request on Temporal, within its tenant's slots.
3. **Execution.** The `worker` runs the workflow: control steps inside it, each attempt of a plugin step as an
   activity. It copies every step's progress into the database, which is what the web app shows.

A request is `queued`, then `starting`, then `started`. One that never starts ends `cancelled`, `refused` (its
input doesn't match the workflow's input schema) or `dead` (it couldn't be started). A run is `running`, then
`succeeded`, `failed`, `cancelled` or `deadline_exceeded`.

### When a start is refused

The web app shows the reason. Those an operator acts on:

| Status and code | Meaning | What to do |
|---|---|---|
| 503 `environment_not_recorded` | The `migrate` step hasn't recorded the deployment. | Read `migrate`'s output ([deployment](deployment.md#the-migrate-step)). |
| 503 `no_current_build` | No dispatcher recorded a current build of the version's engine ABI in the last 2 minutes. | Check that the dispatcher and the worker run and reach Temporal. After an update that changed the engine ABI, publish the workflow again. |
| 503 `key_unusable` | The tenant's data key can't be read. | Check the KEK: `dewpoint keys status` ([key rotation](key-rotation.md)). |
| 503 `csv_busy`, `Retry-After: 1` | Every CSV slot of the API process is taken. | Try again. |
| 409 `workflow_disabled`, `not_active`, `version_changed` | The workflow is disabled, has no active version, or another version became active since the form was opened. | Enable, publish, or reload. |
| 409 `version_unusable` | The version uses a node type this build lacks. | Publish the workflow again without it. |
| 422 `input_invalid` | The input breaks the workflow's input schema, nests deeper than 64 levels, or holds a number that isn't finite. | Fix the input. |

A start carries an idempotency key: the same key with the same body returns the same request, so retrying after a
lost answer is safe.

## The dispatcher

`dewpoint dispatcher`, as a login of the `dewpoint_engine` role. It needs the database, the KEK, and Temporal
(`DEWPOINT_TEMPORAL_ADDRESS`, `DEWPOINT_TEMPORAL_NAMESPACE`). Every second it:

1. reads the current build from Temporal and records it, for admission's check;
2. starts each tenant's oldest queued request, then that tenant's next ones while the pass has run less than a
   second;
3. matches pending webhook events to their bindings ([ingress](ingress.md#what-becomes-of-an-event));
4. as the leader (one dispatcher at a time), reconciles what starts left uncertain, sends recorded cancels, and
   keeps Temporal's schedules in step with the `schedules` table.

Beside its cycles it sweeps [retention](retention.md) and signs [audit anchors](audit.md).

### Slots

A tenant runs at most 5 top-level runs at once: `platform_settings.max_concurrent_runs`, or the tenant's own
`tenant_run_limits.max_concurrent`. There is no command to change them: update the row as the database owner.
Requests past the limit stay queued; a run's end frees its slot.

A request also stays queued, with no attempt counted, while a worker of the current build is unhealthy or missing,
or while the tenant's key can't be read. Waiting isn't failing.

### What a start's answer leads to

| Temporal's answer | What follows |
|---|---|
| accepted | The request is `started`. |
| refused | Back in the queue after 5 seconds, doubling up to 10 minutes. The 10th refusal makes the request `dead` (`start_refused`) and its run `failed` with `start_failed`. |
| busy | Back in the queue, no attempt counted. |
| no answer | The request stays `starting`, its slot held, for the reconciler. |

A request whose stored input can't be decrypted is `dead` (`envelope_unreadable`): run it again.

A version published for another engine ABI than the current build's is `cancelled` with `engine_abi_changed`:
publish the workflow again.

### The reconciler

The leader asks Temporal about each uncertain item, at most once every 30 seconds:

- **A request still `starting` after 30 seconds.** If Temporal has the run, the request is `started`. If Temporal
  says it has none, the request goes back in the queue. If Temporal still can't say after 10 minutes, the request
  is `dead` and its run `failed` with **`start_unknown`**, its slot released. The run may have executed: check what
  it would have done, then run it again from the Runs page.
- **A run still `running` in the database whose workflow closed in Temporal.** Its end is recorded from what
  Temporal reports: its own result, `cancelled`, `failed` with `terminated` (ended in Temporal, outside Dewpoint),
  or `failed` with `internal_error`. Steps still `running` close as `failed` with `outcome_unconfirmed`.
- **A run whose history Temporal no longer has** ends `failed` with **`history_missing`**, its slot released. How
  it ended is unknown.
- **A sub-run still `running` after its root ended** has its end recorded the same way once its workflow closed.

### Items that keep failing

When the dispatcher fails on one item for an unexpected reason (a bug, or Temporal refusing that item), it logs the
failure by its type (`dispatch_failed`, `reconcile_failed`, `cancel_unsent`, `event_match_failed`), goes on with the
others, and tries the item again after 1, 2, 4, 8, 16, then 30 minutes.

The 7th failure in a row, about an hour after the first, **holds** the item and logs once: `dispatch_held`,
`reconcile_starting_held`, `reconcile_open_held`, `reconcile_slot_held`, `cancel_held`, `match_held` or
`subrun_held`, with the tenant, the item and the error's type. No pass takes a held item again.

To release one, either cancel it (a run from the Runs page, an event through the API), or, once the cause is fixed,
delete its row as the database owner:

```sql
DELETE FROM work_failures WHERE item_id = '<item id>' AND kind = '<kind>';
```

Outages are never counted: a database or a Temporal that doesn't answer holds nothing.

### A slow Temporal

A pass takes no new item once it has run 10 seconds, or once a call to Temporal took over a second or timed out. The
dispatcher then logs `dispatcher_pass_degraded`, at most every five minutes per pass. Other log events to watch:
`dispatcher_observe_failed` (the current build couldn't be read: nothing is dispatched that cycle) and
`dispatcher_cycle_failed`.

## The worker

`dewpoint worker`, as a login of the `dewpoint_engine` role. It polls two Temporal task queues: `dewpoint-engine`
(workflows and plugin steps, up to 100 step attempts at once) and `dewpoint-engine-internal` (the engine's own
writes to the database), so long steps never delay a run's rows or its end.

| Setting | Default | |
|---|---|---|
| `DEWPOINT_DATABASE_URL` | none | A `dewpoint_engine` login's URL. |
| `DEWPOINT_KEK_B64`, `DEWPOINT_KEK_ID` | none, `env-1` | Every payload exchanged with Temporal is encrypted with the tenant's data key. |
| `DEWPOINT_TEMPORAL_ADDRESS` | `localhost:7233` | Compose sets `temporal:7233`. |
| `DEWPOINT_TEMPORAL_NAMESPACE` | `default` | Must be the recorded one: exit 2 otherwise. |
| `DEWPOINT_CEL_SOCKET` | none | The CEL evaluator's socket ([the CEL evaluator](cel-evaluator.md)). |
| `DEWPOINT_CEL_MAX_CONCURRENT` | 2 | Evaluations sent at once: the evaluator's number of slots. |
| `DEWPOINT_CEL_SCHEDULE_TO_START_S` | 600 | An evaluation with no evaluator after this fails its step with `cel_profile_unavailable`. |
| `DEWPOINT_WORKER_SHUTDOWN_GRACE_S` | 30 | On SIGTERM, running attempts get this long to finish, then are cancelled. |
| `DEWPOINT_WORKER_SET_CURRENT` | off | The worker makes its build the current one. Compose sets it. |
| `DEWPOINT_MAX_RUN_DURATION_DAYS` | 30 | A run past it ends `deadline_exceeded`. Set it on the dispatcher, which starts runs. |

Its self-check, its exit codes and its stop are in [deployment](deployment.md#health).

## Cancelling and re-running

From the Runs page, or `POST /api/v1/t/{tenant}/runs/{id}/cancel` and `…/rerun`.

- Cancelling a queued request cancels it at once. For a starting or running one, the cancel is recorded and the
  dispatcher sends it to Temporal; the run ends `cancelled`.
- A re-run queues a new request on the workflow's active version, with the original input or a new one. The
  original input is gone once the run is past its tenant's retention (410 `input_not_retained`,
  [retention](retention.md)). A run of a draft is never re-run from here (409 `draft_run`): run the draft again
  from the editor.

## Running one step of a draft for real

In the editor, a step's Test tab simulates the step: nothing is sent. For an action, the tab also offers "Run step
against Mist…" (or the step's connection type; "Run step live…" for a reading step without a connection). It runs
that one step of the saved draft for real, with the values entered in the tab, after a dialog has said which
connection, which operation and which values (a sensitive one shown as "hidden"). The result is shown as live and
redacted as any run's. The run appears among the workflow's draft runs; it is never a sample for the editor's
prefills.

- **Which steps.** Any action. A reading one (`side_effect: none` in `GET /api/v1/node-types`, such as Mist's reads)
  only reads. A writing one (any other side effect: a Mist create or delete, a message, an HTTP POST) changes a real
  system, and may not be possible to undo; it must name a connection. A control step and a whole draft are only ever
  simulated.
- **Who.** A reading step needs `workflow.edit`, `run.start` and `connection.use`. A writing step also needs
  `workflow.publish`: without it the answer is 403 and nothing is recorded. The editor, admin and owner roles hold all
  four.
- **Confirming a write.** The dialog asks for the connection's name to be typed, and the request carries it as
  `confirm`. The server reads the name itself from the saved draft revision (`If-Match`): that of the connection in
  the step's first connection field that has a value, fields taken in ascending order of field name. It compares the
  two after trimming spaces around both; the comparison is case-sensitive. A reading step needs no confirmation.
- **No preview.** Nothing shows what a step would send before it is sent: an update's merged body, or what it would
  change. The dialog shows the values as entered; the result shows what happened.
- **Refusals** (`POST …/draft/simulations` with `"mode": "live"`): 422 `live_step_required` without a target step;
  422 `live_step_not_read_only` for a control step; 422 `live_step_no_connection` for a writing step that names no
  connection; 409 `connection_unusable` when a connection the step names is not the tenant's, is of the wrong type, or
  failed its last check (verify it on the Connections page; one never verified is taken); 422 `live_write_unconfirmed`
  for a writing step whose `confirm` is absent or isn't the connection's name; 403 without `connection.use`, or for a
  writing step without `workflow.publish`.
- **What is recorded.** A confirmed write's request and run carry `write_confirmed`. The `run.request` audit entry
  says who asked, the mode, the target step and the draft revision, and for a writing step `writes: true` and
  `connection_id` (the connection's id, when the step names one). The three refusals of a writing step's target
  (`live_step_no_connection`, `connection_unusable`, `live_write_unconfirmed`) are kept too, as a refused request
  under the idempotency key with its audit entry, so the log shows attempts at a write. A draft run's other refusals
  are answered and leave nothing, including a confirmed write then refused for its values. `confirm` itself is never
  stored or logged.
- **Sent once per confirmation.** The same `Idempotency-Key` with the same body returns the same request, and nothing
  is sent again; with another `confirm` or other values it is 409 `idempotency_conflict`. Running the step again from
  the editor asks for the name again.
- **Retries.** The step retries by its own settings, as in a published run. An unknown outcome (`outcome_unknown`: the
  request may have been sent, and the answer was lost) is never retried: check the receiving system. A node type that
  can safely repeat its request may retry after a lost answer.
- **The connection is not pinned.** The worker loads it when the step runs, as for a published run: one changed
  between the dialog and the send is used as it then is.
- **Below the API.** The database refuses a live draft run that names no step, and `write_confirmed` on anything but
  a live draft run of one step. The run itself refuses a step run live that is neither a reading action nor a
  confirmed write, and any control step (`seeded_live_refused`, nothing runs). The worker opens a connection for a
  draft run only for its one target step, of a node type that declares no side effect or in a run whose row says
  `write_confirmed`. Only the target step of a run whose row says so may write: every other request of a draft's live
  run is a GET or a HEAD without a body, through its connection or not, and it opens no stream, mail or raw socket;
  anything else fails the step `read_only` before it is sent, whatever its node type declares.

## Schedules

A schedule fires at most once a minute. Each firing is admitted like any start, by the dispatcher's own Temporal
worker on the `dewpoint-admission` task queue. The dispatcher's leader creates, updates and deletes Temporal's
schedules to match the `schedules` table, up to 50 changed schedules a cycle.

A firing missed while Dewpoint was down is caught up if it is within the schedule's catch-up window (10 minutes by
default, from 1 minute to 24 hours).

## Starting a run from the command line

```bash
docker compose --project-directory deploy/compose exec dispatcher \
  dewpoint dev run <workflow-uuid> --tenant <tenant-uuid> --wait 60
```

It admits a run of the workflow's active version, and the dispatcher starts it. It needs a `dewpoint_engine` login
and the KEK, which the `dispatcher` container has.

| Option | |
|---|---|
| `--input <file>` | A file holding the input, a JSON object. |
| `--simulate` | Each plugin step simulates: nothing is sent anywhere. |
| `--wait <seconds>` | Waits for the run's end and prints it. Without it, prints the queued request. |
| `--idempotency-key <key>` | Retries the same request. |

Exit 0 when admitted (with `--wait`: when the run succeeded), 1 when it ended otherwise, 2 when it wasn't admitted,
3 when the wait ran out.

## How a run ends

| Status | Code | Meaning |
|---|---|---|
| `succeeded` | | Every path finished, or a stop step ended the run. |
| `failed` | a step's code | A step failed and the workflow didn't handle it. |
| `failed` | `workflow_failed` | A fail step ended the run. |
| `failed` | `start_failed` | Temporal refused the start 10 times. Nothing ran. |
| `failed` | `start_unknown` | Temporal never said whether it started ([the reconciler](#the-reconciler)). It may have run. |
| `failed` | `history_missing` | Temporal no longer has the run's history. How it ended is unknown. |
| `failed` | `version_unusable` | This build can't load the version, for example a node type it lacks. Nothing ran. |
| `failed` | `internal_error` | A bug. The message names the exception's type, and the worker's log says where. |
| `failed` | `terminated` | The workflow was terminated in Temporal, outside Dewpoint. |
| `failed` | `payload_too_large`, `snapshot_too_large`, `loop_output_too_large` | The run's outputs, its state or what a loop collected passed a size limit ([below](#limits)). |
| `deadline_exceeded` | `deadline_exceeded` | The run passed `DEWPOINT_MAX_RUN_DURATION_DAYS`. |
| `cancelled` | `cancelled` | The run was cancelled. |

Step codes an operator may need to act on:

| Code | Meaning |
|---|---|
| `outcome_unknown` | The step's request may have been sent, and the answer was lost (a timeout, a stopped worker). It is not retried: check the receiving system. |
| `outcome_unconfirmed` | The run ended before the step's outcome was recorded. Whether it ran is unknown. |
| `cooldown` | A rate limit's wait ran out; nothing was sent ([outbound network access](egress.md#rate-limits)). |
| `cel_profile_unavailable` | No CEL evaluator answered ([the CEL evaluator](cel-evaluator.md)). |
| `node_type_unavailable` | The node type is registered, but this build's worker doesn't have it. |
| `claim_unavailable` | A stored value of the run couldn't be read or written: check the database and the tenant's key. |

## Limits

| Limit | Value |
|---|---|
| A tenant's top-level runs at once | 5 by default ([slots](#slots)) |
| Steps, loop batches and sub-flows running at once, per run | 100 |
| Items of one loop | 10,000, or the loop's own lower cap (`item_cap_exceeded`; a list written in the workflow is refused at publish) |
| Loop iterations and filter items per run, sub-flows included | 100,000 (`iteration_cap_exceeded`) |
| What one loop collects: its values and its failures together | 1 MiB, about 95 bytes an item at 10,000 items (`loop_output_too_large`) |
| One payload sent to Temporal: a step's input, a result | 1.75 MiB encrypted (`payload_too_large`) |
| A long run's state: the results it still holds in Temporal when it continues in a new execution | 1.5 MiB encrypted (`snapshot_too_large`) |
| A run's duration | `DEWPOINT_MAX_RUN_DURATION_DAYS`, 30 by default |
| A run's input | 64 levels of nesting |
| A CSV | 10,000 rows and 5 MiB; an upload is kept one hour |
| Strings a run tree's secret masking tracks | 100,000, or 8 MiB (`secret_index_limit`) |

Values over 64 KiB are not sent to Temporal: they are stored encrypted in the database and the run carries a
reference to them. A loop's collected list is stored that way, as one value, when the loop ends.

**What a run shows of sensitive data.** A field a schema marks sensitive (`x-sensitive`: in the workflow's input
schema, a CSV's sensitive column, a node type's config or output) travels with the run's other data in Temporal,
encrypted with the tenant's key. Where the run is shown, the run page, the API behind it and a simulation's
result, that field reads `[redacted]`, and so does any text that repeats its value or a secret of a connection the
run used (values of 4 characters or more). A step that copies the field by reference keeps it redacted, whatever
its value (a number, a short text): a transform's field, a variable the variables schema marks, the items a filter
keeps or a loop collects, a sub-flow's output, a simulated delay's duration. Publishing works out those positions
from the schemas and stores them with the version. A value computed from a sensitive one (by a formula, or put into
a longer text) and written to a field that isn't marked is shown as it is: mark the field that receives it. So is a
`fail` step's message, apart from the text it repeats. A field no schema declares is shown as it is.

A run holds its other results in Temporal. Each is at most 64 KiB, and a run that holds more than 1.5 MiB of them
when its history grows long (about 4,000 events, or 8 MiB) fails `snapshot_too_large`: a loop of 10,000 rows whose
steps return a few hundred bytes each is far below it; one that runs ten rows at a time through several steps
returning tens of kilobytes each is not. A failed loop or run names the limit in its message; the workflow has to
collect less per item (a reference instead of a whole response), or work on fewer items per run.

**CSV and the API's memory.** A CSV start at the caps can hold about 235 MiB in the API process until it commits.
`DEWPOINT_CSV_CONCURRENCY` (2 by default) bounds how many CSV uploads and starts an API process handles at once;
one past it is answered 503 `csv_busy`. Give the `api` container memory for that many.

## If the database or Temporal is unavailable

- **The database.** Step progress is written by an activity that retries until the database answers: rows catch up,
  and a run's end waits for them. In an outage longer than 5 minutes, step attempts fail
  ([deployment](deployment.md#if-the-database-is-unavailable)).
- **Temporal.** The dispatcher starts nothing and logs `dispatcher_observe_failed`; requests stay queued. Running
  runs resume when Temporal and the worker are back. A start in flight when Temporal went away is settled by
  [the reconciler](#the-reconciler).
