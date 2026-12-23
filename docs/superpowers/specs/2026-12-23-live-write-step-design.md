# Running one writing step of a draft for real: design

**Status:** draft for the owner's approval, 2026-12-23. Base: `main` at 8b341c3c.

## Intent

The editor's Test tab can run one step of a draft for real when the step only reads (simplification plan, task
4.1). A step that writes (a Mist create, update, delete, upgrade or claim, a message, an HTTP POST) can only be
simulated there; to try it for real, its workflow has to be published and run.

This design lets a person run one writing step of a draft for real, after a plain confirmation. There is no
particular use case behind it beyond closing that gap, so it is the plainest version that is safe: one dialog, one
typed confirmation, and one deliberate opening in each of the server's layers.

## Goals

- From the Test tab, run any one action step of a draft for real, whatever its side effect.
- Before anything is sent, the person sees what the step is, on which connection, with which values, and that it
  changes a real system; they confirm by typing the connection's name.
- The server never sends a draft's write on the strength of the dialog alone: it checks the typed confirmation
  itself, and the layers below admission each check a fact recorded by admission.
- The audit log says who ran which writing step of which draft revision, on which connection.

## Non-goals

- A preview of what would be sent (the merged body of an update, a before-and-after). The result shows what was
  sent, afterwards. See Approaches.
- Running a whole draft live, or a control step (if, switch, loop, sub-workflow) live. Both stay refused.
- A confirmation that scales with what is touched (counts, an organisation's name for wide writes). One rule for
  every writing step.
- A new permission or role.

## Anti-goals

- A draft write that can happen without a confirmation the server itself verified.
- A confirmation that can be replayed for a different step, different values or a later revision.
- Loosening anything for draft runs that are not confirmed writes: a draft's reading step keeps its GET-and-HEAD-only
  network, and every other draft run sends nothing.

## How it works today (what this changes)

A live run of a draft step passes four independent checks, each of which refuses a write:

1. **Admission** (`apps/admission.py`, `apps/workflow_ops.py::reads_only`): `live_step_not_read_only` unless the
   target is an action whose node type declares `side_effect: none`.
2. **The workflow** (`engine/runtime/workflow.py::_target_refused`): `seeded_live_refused` for the same condition,
   read from the manifest the run carries.
3. **Connection lookup** (`apps/worker/network.py::DbConnections.named_by`): a draft-snapshot run opens a connection
   only for its target step, and only when the worker's own node class has `SideEffect.NONE`.
4. **The wire** (`DbConnections.reads_only`, `AttemptNetwork.settle`): every outbound channel of a draft-snapshot
   attempt is read-only (GET and HEAD without a body; websockets, SMTP send, raw TCP and UDP refused).

Two CHECK constraints (`run_requests_draft_shape`, `runs_draft_shape`) allow `live` on a draft row only with a
target step.

## Approaches

Three were considered.

- **A. Don't build it.** Publish and run against a test target, which works today. Nothing to build or secure; no
  way to try a write before publishing.
- **B. Plain confirmation (chosen by the owner).** The dialog shows the connection, the operation and the values as
  entered, and asks for the connection's name typed. The server verifies it and records that the run is a confirmed
  write; the lower layers open for that one step on that fact. No preview: the result shows what was sent.
- **C. Full preview.** B, plus each step computes what it would send before the confirmation (exact body, a
  before-and-after for updates). It needs a preview ability in the plugin SDK, an implementation per kind of step,
  and something binding the preview to the execution. Several times the work of B; it is the earlier design
  (outline row B9) that the simplification ruling moved away from.

B was picked: it closes the gap with one dialog, and anyone allowed to use it can already publish the same step and
run it with no confirmation at all.

## Design

### Who may do it

The caller needs `workflow.edit`, `run.start`, `connection.use` (as for a reading step) **and `workflow.publish`**.
Publishing is the existing gate for making a workflow's writes real; requiring it here means this feature gives
nobody a write they could not already make by publishing and running. Today the editor, admin and owner roles hold
all four.

The route keeps checking the first three before admission, as today. Whether the step writes is only known once the
draft is loaded, so `workflow.publish` is checked inside admission, for a writing target only, before any row is
written: a caller without it gets 403 `forbidden` and leaves no request row and no audit entry, exactly like the
route's own 403s. It comes after the draft's own checks (revision conflict, invalid draft, invalid target) and
before the confirmation is compared.

### Which steps

Any action step. A reading action runs live as it does today, with or without a connection, and nothing about it
changes. A writing action must name at least one connection: one that names none is refused
(`live_step_no_connection`), since there would be nothing to type, and no first-party node is one. A control step
is refused as today (`live_step_not_read_only` keeps its meaning for those; see Admission).

### The request

The existing route, `POST /t/{t}/workflows/{w}/draft/simulations`, with `mode: "live"` and a target step, gains one
optional field:

- `confirm: string | null`: what the person typed.

It is required when the target step's node type has a side effect other than `none`, and ignored otherwise (a
reading step needs none, so today's requests are unchanged).

**What must be typed:** the name of the step's connection, exactly as stored (compared after trimming surrounding
whitespace on both sides; case-sensitive). A step with several connection fields uses the first that has a value,
in ascending order of field name (the declared order isn't stored). The server resolves the name itself from the draft revision named by `If-Match`; it never trusts a name sent
by the client.

The confirmation is part of the request's idempotency digest together with the mode, target and values, as the mode
already is: the same `Idempotency-Key` with anything different is a conflict, and an exact retry returns the same
run without sending twice. A new click in the editor makes a new key and so needs the dialog again. `If-Match`
already ties the request to one draft revision.

### Admission

In order, each refusal a 4xx with its own code and a sentence:

| Code | Status | When |
|---|---|---|
| `live_step_required` | 422 | no target step (unchanged) |
| `live_step_not_read_only` | 422 | the target is a control step, or not a step that can run alone (unchanged meaning for these) |
| `live_step_no_connection` | 422 | a writing action that names no connection |
| `connection_unusable` | 409 | a named connection is missing, of the wrong type or in error (unchanged) |
| `live_write_unconfirmed` | 422 | a writing action, and `confirm` is absent or isn't the connection's name |

A writing action that passes is admitted with `write_confirmed = true` on its request row. A reading action is
admitted as today, `write_confirmed = false`.

The three refusals of a writing target (`live_step_no_connection`, `connection_unusable`, `live_write_unconfirmed`)
are recorded, unlike a draft run's other refusals, which are answered and leave nothing: a refused request row under
the idempotency key and a `run.request` audit entry. For a writing target the entry carries `writes: true` and
`connection_id` whether the request was admitted or refused, so the log shows failed attempts at a write too. A
confirmed write refused afterwards for its values (seeds or input) is answered like any draft run's and not recorded.

### What is recorded

- `run_requests.write_confirmed boolean not null default false`, copied to `runs.write_confirmed` when the run row
  is created at dispatch.
- Both draft-shape CHECK constraints gain: `write_confirmed` is true only on a draft-snapshot row that is `live`
  with a target step. No row of a published version can carry it.
- The `run.request` audit entry, which already records the mode, target step and draft revision, gains
  `writes: true` and `connection_id` for a writing target (see Admission).
- The connection's content is not pinned: the worker loads the connection when the step runs, as for a published
  run. A connection re-pointed between the dialog and the send is used as it then is.

### Below admission

Each layer keeps its own check and opens only on the recorded fact:

1. **The workflow.** `RunInput` gains `write_confirmed: bool = False`, set by the dispatcher from the run's row.
   `_target_refused` lets a non-reading action run live alone only when it is true; a control step stays refused
   whatever the flag. `ENGINE_ABI` stays 11; replay histories are re-recorded in place if the new field changes
   them.
2. **Connection lookup.** For a draft-snapshot run, `named_by` opens the target step's connections when the node
   reads, or when the run's row has `write_confirmed`. Still only the target step, still only connections in the
   snapshot's graph.
3. **The wire.** `reads_only` is true for a draft-snapshot run unless its row has `write_confirmed`. An attempt that
   hasn't read its row yet stays read-only, as today.

The worker reads the fact from the database row, not from the workflow's input, so a forged or buggy workflow input
cannot open the wire by itself.

### Retries and unknown outcomes

The step runs with its own retry settings, exactly as it would in a published run: the point is to see what the
workflow would do. A writing step whose request may have arrived and whose answer was lost ends `outcome_unknown`
and is never retried, unless its node type can safely repeat its request (existing rule); the result says the request may have been sent and to check the receiving
system. Running it again is a new confirmation.

### The editor

- **Test tab.** The live button ("Run step against Mist…", or the connection type's label) is drawn, in the same
  orange-outline variant under "Simulate step", for every reading action as today (including "Run step live…" for
  one without a connection) and now for every writing action that names a connection. Nothing is drawn for a
  control step or for a writing action without a connection.
- **Dialog for a writing step.** Same layout as the reading one: connection name (and for Mist the cloud and org
  id), the operation (node type title), the values as entered with sensitive ones shown as "hidden". Then, in place
  of "It only reads":
  - one sentence: "This makes a real request that changes {Mist | the connection type's label}. It may not be
    possible to undo."
  - a text field labelled "Type the connection's name to confirm", with the name shown beside it;
  - the solid orange confirm button ("Run step"), disabled until the field matches.
- **Refusals** show the server's sentence under "Not run", as today. `live_write_unconfirmed` should only be seen if
  the connection was renamed while the dialog was open; its sentence says so and the dialog reads the name again.
- **Result.** Same place as today, with the Live chip; "sent", or "may have been sent" for an unknown outcome.
- A person without `workflow.publish` doesn't see the button for a writing step (the server refuses regardless).

No sample is taken from the result: draft runs are already excluded from the values the Test tab prefills.

### Documentation

`docs/operations/runs.md`, section "Running one step of a draft for real": who may run a writing step, the typed
confirmation, what is recorded, and that nothing previews the request.

## Constraints

- The four layers stay independent: none trusts another's check.
- No new table, no new background process, no new permission.
- A baseline change goes through the regeneration script (no hand-edited dump); no other migration.
- UI rules of the editor outline (sections 3 and 6): orange only where a real call is or will be made; no
  decorative patterns.

## Tests the design requires

- Admission: each refusal above; a wrong, empty, differently-cased and whitespace-padded confirmation; the name
  resolved from the draft revision, not the client; `workflow.publish` required; the idempotency digest (same key,
  different confirmation or values: conflict; exact retry: same run, one send).
- Constraints: `write_confirmed` refused on a published-version row and on a draft row that isn't live with a
  target.
- Workflow: a non-reading target without the flag is `seeded_live_refused`; with it, it runs; a control step is
  refused with it.
- Worker, end to end against a local server: a confirmed writing step sends its POST or PUT once and the row says
  sent; an unconfirmed draft run of the same step opens no connection and sends nothing; a confirmed run still opens
  nothing for a step that isn't its target; a reading step of a draft still cannot POST; secrets echoed in the
  answer are masked in the stored result.
- Editor: the button's presence by step kind and role; the confirm button disabled until the name matches; sensitive
  values hidden; each refusal's sentence; the Live chip and both result labels.

## Left to the builder

- The exact wording of sentences and labels, within the rules above.
- Whether the confirmation field and its check live in `LiveStepDialog.tsx` or a small component beside it.
- The name of the dispatcher and store plumbing that carries `write_confirmed` from the request to the run row and
  into `RunInput`.

## Calls made here, not by the owner

- `workflow.publish` is required in addition to the reading step's three permissions.
- The typed text is the connection's name (not the step's, the workflow's or the organisation's).
- A writing action with no connection is refused rather than given another confirmation text.
- Retries follow the step's own settings; there is no "one attempt only" rule for a draft write.
- The fact is a boolean column on the request and run rows, not a separate confirmation record.
- A caller without `workflow.publish` is refused inside admission with no row and no audit entry; an unconfirmed
  write is recorded as a refusal, with the connection, in the audit log.
- The connection is not pinned between the confirmation and the send.
- A reading step without a connection keeps its live run.
