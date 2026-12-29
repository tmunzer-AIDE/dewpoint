# Three Open Bounds: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the three bounds left open after #169: a schedule that stores an input every firing will refuse, the
schedule check wording places without a budget, and a preview with no cap on its work.

**Architecture:** Three small, independent changes. The first two are in the API process and change no stored data.
The third is in replayed workflow code and changes what some previews show, so it needs the owner's ruling on
`ENGINE_ABI` before it is built.

**Tech Stack:** Python 3.12, pytest (`-n auto`).

**Spec:** none of its own; the items are listed under "Deferred minors" in
`docs/superpowers/plans/2026-12-28-path-text.md` and "Not closed by this change" in
`docs/superpowers/plans/2026-12-26-own-schema-check.md`.

## Measured before the change

| Place | Input | Work today |
|---|---|---|
| Schedule check, wording places | 100 schedules, 5 reasons each, a 60-level draft schema of about 9,000 parts | 4,560,000 schemas visited (9,120 per reason); 9,120 in all when the walk is shared |
| Preview | a 30 KB value of 3,000 parts under a built type of 93,000 parts (3,000 places, 30 alternatives each) | 5.3 million Python calls, inside a workflow task; not redacted, 580,000 steps allowed |
| Preview, allowance | a 64 KiB value of 32,000 parts | 2,684,080 steps allowed, about 25 million calls by the ratio above (not run) |

Temporal's Python SDK stops a workflow task that holds its thread for 2 seconds. A few million calls is near that on
a slow machine.

## Global Constraints

- Every new source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- Tests count work (steps, schemas visited, calls), never seconds.
- No message, diagnostic or log line carries a value; a place is named by the draft's own fields only.
- `engine/runtime/projection.py` is replayed workflow code: task 3 changes it only as its ruling says, and proves
  every preview within the new cap is exactly today's against a verbatim copy of today's `preview`.
- Commits are signed off (`git commit -s`) and made only on the owner's go.
- Run only what a task touches: `uv run pytest <paths> -n auto -q` from `backend/`.

## Planning rulings

1. **A schedule's input is refused on create and replace when its sensitive places pass 1 MiB**, with the sentence a
   run start gives. Today it is stored and then refused at every firing. Cost if wrong: none new; such a schedule
   never produced a run.
2. **A schedule stored before this change with such an input** keeps failing at each firing, as it does today. Not
   migrated: there is nothing to do for it but replace its input.
3. **The schedule check words places with one shared walk and 50,000 schemas visited per check** (`PLACE_STEPS`),
   apart from its 50,000 keyword steps. Out of them, the schedule's reasons end there and it is marked as having
   more, as its other bounds do. Cost if wrong: a draft with a very large input schema shows fewer reasons for its
   later schedules.
4. **A preview's steps are capped at 250,000** (`PREVIEW_STEPS_MAX`): `min(250_000, 100_000 + 80 * values)`. Past the
   cap the value shows whole as `[redacted]`, as it does today past its allowance. An ordinary schema spends 1 to 5
   steps a value, so a 64 KiB preview of 32,000 values spends at most 160,000. Cost if wrong: a value of more than
   1,875 parts under a type with very many alternatives shows `[redacted]` on a run's page; the run is unaffected.
   **Needs the owner's ruling, with ruling 5.**
5. **`ENGINE_ABI`: owner's decision, asked before task 3.** A run in flight whose preview spent between 250,000 and
   its old allowance would project a different row on replay. Options: (a) `ENGINE_ABI` 13, as for earlier changes
   to replayed code: versions published for 12 need republishing and the replay histories are regenerated;
   (b) keep 12 and accept that such a run, if one is in flight at the update, fails its replay; (c) leave the
   preview as it is.

## Review Focus

1. A schedule whose input is at the limit is stored; one past it is refused on create and on replace, and nothing is
   written. Test in task 1.
2. The run-start path still refuses and takes exactly what it did (the limit moved into a shared helper). Test in
   task 1.
3. The schedule check's reasons are word for word today's for every case its tests hold. Test in task 2.
4. Out of place steps, no reason is worded with a wrong or partial place. Test in task 2.
5. A preview within the cap is exactly today's, redaction included. Test in task 3.

---

### Task 1: A schedule's input meets the limit on sensitive places when it is stored

**Files:**
- Modify: `backend/src/dewpoint/apps/inputs.py`, `backend/src/dewpoint/apps/schedules.py` (`_checked_input`)
- Test: `backend/tests/apps/test_inputs.py`, `backend/tests/apps/api/test_run_input_budget.py`

**Interfaces:**
- Produces: `kept_marks(marked: list[str]) -> list[str]` in `apps/inputs.py`: the places outside `/rows`, raising
  `InputRefusedError([TOO_COSTLY_TO_CHECK])` when they total more than `MAX_MARKS_TEXT` characters. `checked` uses it
  in place of its own filter and test; `_checked_input` calls it on what `examined` returns.

- [ ] **Step 1: Write the failing tests:** through the schedules route, an input of 100,000 sensitive strings under
  `tokens` answers 422 `input_invalid` with `TOO_COSTLY_TO_CHECK` on create and on replace, and no schedule row is
  written; 10,000 of them are stored; `checked` still returns today's places for the two existing cases.
- [ ] **Step 2: Run them.** `uv run pytest tests/apps/api/test_run_input_budget.py tests/apps/test_inputs.py -n auto -q`.
  Expected: FAIL (the schedule is stored).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/apps/test_inputs.py tests/apps/api -n auto -q`. Expected: PASS.
- [ ] **Step 5: Run** `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run lint-imports`.
  Expected: clean.

### Task 2: The schedule check words places within a budget

**Files:**
- Modify: `backend/src/dewpoint/apps/schedule_checks.py` (`_reasons` and what calls it)
- Test: `backend/tests/apps/test_schedule_checks.py`

**Interfaces:**
- Produces: `PLACE_STEPS: Final = 50_000`. One `Locations(schema)` and one spend of `PLACE_STEPS` are made per check
  and passed to every `location(...)` call (`places=`, `spend=`). When the spend raises, the reasons of that stored
  input end there with `more=True`, and later inputs of the same check are reported as unchecked, as when the
  keyword steps run out.
- The module docstring's list of bounds gains this one.

- [ ] **Step 1: Write the failing tests:** 100 stored inputs with 5 reasons each against the 60-level schema above:
  schemas visited (counted through a wrapped `location`) under 50,000, and every reason equal to today's (a verbatim
  copy of today's `_reasons`); a schema that needs more than `PLACE_STEPS` for one place: that input has
  `more=True` and no reason holds a partial place.
- [ ] **Step 2: Run them.** Expected: FAIL (4,560,000 visited).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/apps/test_schedule_checks.py tests/apps/api -n auto -q`. Expected: PASS.
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 3: A preview's work has a cap (only after rulings 4 and 5)

**Files:**
- Modify: `backend/src/dewpoint/engine/runtime/projection.py` (`preview`); under option (a) also `ENGINE_ABI`, the
  replay histories directory and `docs/operations/deployment.md`
- Test: `backend/tests/engine/runtime/test_projection.py`, `backend/tests/engine/replay`

**Interfaces:**
- Produces: `PREVIEW_STEPS_MAX: Final = 250_000`; `preview` allows `min(PREVIEW_STEPS_MAX, PREVIEW_STEPS +
  PREVIEW_STEPS_PER_VALUE * values)`.

- [ ] **Step 1: Write the failing tests:** the 93,000-part shape above with a 64 KiB value shows `[redacted]` and the
  calls made (counted with a wrapped `spend`) stay under 250,001 steps; a fixed-seed comparison with a verbatim copy
  of today's `preview` on 3,000 generated values and schemas whose spend is under the cap: identical output; a
  32,000-value list under an ordinary schema is shown, not redacted.
- [ ] **Step 2: Run them.** Expected: FAIL on the first.
- [ ] **Step 3: Implement**, and under option (a) set `ENGINE_ABI = 13`, regenerate the replay histories into
  `dewpoint-0.1.0+abi13/` and add the deployment note that versions need republishing.
- [ ] **Step 4: Run** `uv run pytest tests/engine/runtime tests/engine/replay -n auto -q`. Expected: PASS.
- [ ] **Step 5: Run** the four lint commands, then
  `uv run pytest tests/apps tests/engine tests/core tests/probes --ignore=tests/apps/cel_evaluator -n auto -q` and
  `uv run dewpoint api openapi | diff -u ../frontend/src/api/openapi.json -`. Expected: PASS, an empty diff.
  The full run takes about 15 minutes: ask first.

### Task 4: The runbook

**Files:**
- Modify: `docs/operations/agents.md`, `docs/superpowers/plans/2026-12-28-path-text.md` (one closing line)

- [ ] **Step 1:** In the refusal table, extend the row for a run's sensitive places to say a schedule's input is
  refused the same way when saved; under option (a) or (b) of ruling 5, extend the `[redacted]` row with the cap.
- [ ] **Step 2:** Add the closing line to the earlier plan's deferred minors.

## Not in this plan

- A re-run of a run admitted before #169 with more than 1 MiB of sensitive places stays refused.
- The refusal's sentence still doesn't name sensitive places as the cause; the runbook does.

## As built

- Owner's rulings (2026-12-29): the preview cap is 250,000 steps and `ENGINE_ABI` stays 12 (ruling 5, option b).
- `kept_marks` in `apps/inputs.py` is shared by a run's start and a schedule's create and replace.
- The schedule check shares one `Locations` and `PLACE_STEPS = 50_000` per check. Out of them it raises its existing
  `Exhausted`: that input and the rest are counted unchecked (not `more=True` on that input, as planned): one way of
  running out, already handled and worded.
- `PREVIEW_STEPS_MAX = 250_000`. What the cap removes is the tail: a 64 KiB value was allowed 2,684,080 steps. It
  does not close the case measured above: that one spent 282,000 steps, so it is cut at 250,000 and still makes 4.7
  million calls (5.3 before). The reviewer's worst at the cap within 64 KiB: about 5.3 million calls for one
  preview, and the cap is per preview, not per workflow task.
- Ruling 4's "1 to 5 steps a value, at most 160,000" was wrong: the reviewer measured 267 shipped Mist nodes at a
  median of 3.2 and up to 10 steps a value; the closest (site insights) reaches 216,000 steps at 64 KiB. None passes
  the cap. One more alternative in such a union would: the value then reads `[redacted]` where it read
  `[truncated]`. No value was found that goes from shown to `[redacted]`.
- The tests are in `tests/engine/runtime/test_preview_cap.py`, not `test_projection.py`.

### Deferred minors (from the review)

- A large dense value under a plugin's type can read `[redacted]` instead of `[truncated]`; the runbook says so.
- Several previews in one workflow task each get the cap.
