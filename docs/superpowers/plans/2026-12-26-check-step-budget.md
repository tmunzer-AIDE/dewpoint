# A Step Budget on Every Check Against a Tenant's Schema: Implementation Plan

> **Superseded on 2026-12-26 by `2026-12-26-own-schema-check.md`.** Task 1 here (a meter around the JSON Schema
> library) was built and reviewed three times without converging; the owner chose Dewpoint's own check instead. Kept
> for the record of what was tried and measured.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** No check of a value against a schema, and no type a step builds, costs more than a known amount of work:
past it, a draft gets one clear error and a run start is refused.

**Architecture:** One module wraps the JSON Schema library so that each keyword it evaluates spends a step of a
budget. Validating a draft shares one budget across all its checks; a run's input gets a budget that grows with the
input. Separately, the validator measures a step's output type before building it. Nothing changes for a draft or an
input within the bounds.

**Tech Stack:** Python 3.12, jsonschema 4.x (`validators.extend`), pytest (`-n auto`).

**Spec:** `docs/superpowers/specs/2026-12-26-check-step-budget-design.md`.

## Global Constraints

- Every new source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- Numbers, each a named constant: `VALIDATION_STEPS = 1_000_000` (one validation); `INPUT_STEPS = 100_000` plus
  `STEPS_PER_VALUE = 8` for each value of an input; `MAX_BUILT_PARTS = 100_000` (a type a step builds).
- Within the bounds, every error, its order and its wording are what they are today. `ENGINE_ABI` stays 11.
- The same input always gets the same answer: nothing here reads a clock.
- Messages, verbatim:
  - `check.too_costly`: "Checking this value against its schema takes too much work. Simplify the schema, or the
    value."
  - run input: "The run's input takes too much work to check against the workflow's input schema."
  - `step.output_too_large`: "This step's output is made of too many parts to describe. Read fewer whole outputs, or
    pick the fields you need."
- No message carries a value. The scan for typed sensitive values is not a budgeted check and still runs in full.
- Tests count steps or parts, never seconds. A test that would be slow without the fix uses a size that fails in
  under 30 s.
- Commits are signed off (`git commit -s`) and made only on the owner's go.
- Run only what a task touches: `uv run pytest <paths> -n auto -q` from `backend/`. Never `-n` for
  `tests/apps/cel_evaluator`.

## Planning rulings

1. **A built type's limit is 100,000 parts, not the design's 10,000.** The largest installed step type's output is
   2,358 parts (`mist.site_settings.get@1`); a step that gathers five of them would have been refused. The design
   document is corrected. Cost if wrong: a doubling draft builds up to 100,000 parts before it is refused (about
   0.1 s).
2. **A simulation's seed values get an input's budget** (100,000 + 8 per value): they are checked against a step's
   output type, on a request, like an input.
3. **The budget for a validation lives in the validation's context**, created by `validate()` unless one is given, so
   every helper that checks (`problems`, `widen`) receives it as an argument. No global, no context variable.
4. **Out of steps is an exception inside the engine (`TooCostly`), turned into a diagnostic or a refusal at the
   outermost caller of each path**, so a check half done reports nothing else.

## Review Focus

1. A check that runs out leaves no partial answer: no error list cut short and presented as complete. Tests in
   tasks 2 and 3.
2. The largest CSV the caps allow (10,000 rows, 5 MiB) starts under its budget. Test in task 3, counted in steps on a
   generated input of 10,000 rows by 40 columns.
3. An ordinary draft of the test suite spends under 1% of a validation's budget. Test in task 2.
4. A draft whose budget ran out still reports a typed sensitive value. Test in task 2.
5. A step reading several whole large outputs is not refused; the doubling one is. Test in task 4.

---

### Task 1: The bounded check

**Files:**
- Create: `backend/src/dewpoint/engine/bounded.py`
- Test: `backend/tests/engine/test_bounded.py`

**Interfaces:**
- Produces:

```python
class TooCostly(Exception):
    """A check's steps ran out: what is left isn't checked."""

class Budget:
    def __init__(self, steps: int) -> None: ...
    left: int
    def spend(self) -> None: ...                      # raises TooCostly when none is left

def values_in(value: Any) -> int:
    """How many values `value` holds, itself included: each object, list, text, number, boolean and null. Iterative."""

def errors(schema: Mapping[str, Any] | bool, value: Any, budget: Budget, *,
           format_checker: FormatChecker | None = None) -> Iterator[ValidationError]:
    """The library's errors for `value`, each keyword evaluated spending a step first. Raises TooCostly."""

def fits(schema: Mapping[str, Any] | bool, value: Any, budget: Budget) -> bool: ...
```

- The extended validator class is built once at import (`validators.extend(Draft202012Validator, {...})`), not per
  call; the budget reaches the keywords through the validator instance, not a closure per call.

- [ ] **Step 1: Write the failing tests:**

```python
TWICE = {"$ref": "#/$defs/A", "$defs": {"A": {"allOf": [{"properties": {"x": {"$ref": "#/$defs/A"}}},
                                                        {"properties": {"x": {"$ref": "#/$defs/A"}}}]}}}
def deep(levels): ...   # {"x": {"x": ...}}

def test_the_errors_are_the_librarys(): ...          # same messages, paths and order as Draft202012Validator, for
                                                     # 20 schema/value pairs covering type, required, enum, anyOf,
                                                     # items, additionalProperties, $ref, format with a checker
def test_each_keyword_spends_a_step():
    b = Budget(1000); list(errors(FORM_OF_50_FIELDS, FILLED, b)); assert 1000 - b.left == 103
def test_a_check_out_of_steps_raises():
    with pytest.raises(TooCostly): list(errors(TWICE, deep(30), Budget(100_000)))
@pytest.mark.parametrize("levels", [10, 12])
def test_the_costly_shapes_spend_what_they_double(levels): ...   # steps(levels + 1) >= 1.9 * steps(levels), for
                                                     # TWICE and for unevaluatedProperties beside nested allOf
def test_a_budget_is_shared_between_checks(): ...     # two checks, one budget: the second raises
def test_fits_answers_like_is_valid_and_raises_alike(): ...
def test_values_are_counted(): assert values_in({"a": [1, "x", None], "b": {}}) == 6
def test_values_in_takes_a_document_nested_past_the_recursion_limit(): ...
def test_the_same_check_spends_the_same_steps_twice(): ...
```

- [ ] **Step 2: Run them.** `uv run pytest tests/engine/test_bounded.py -n auto -q`. Expected: FAIL, no module.
- [ ] **Step 3: Implement `bounded.py`.**
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Run** `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run lint-imports`.
  Expected: clean.

### Task 2: A validation spends one budget

**Files:**
- Modify: `backend/src/dewpoint/engine/graph/validate.py` (the default check in `_settings`, `unset` in
  `_Validator.__init__`, `_schema_errors`, `_check_instance`, `_ref_value`'s `widen`, `analyze`, `validate`),
  `backend/src/dewpoint/engine/graph/schema_messages.py` (`problems`), `backend/src/dewpoint/engine/graph/schemas.py`
  (`widen`, `_fits`), and any other caller of `problems` or `widen` (`grep`; `scope.py` reads through `analyze`)
- Test: `backend/tests/engine/graph/test_validate_budget.py` (new)

**Interfaces:**
- Consumes: `Budget`, `TooCostly`, `errors`, `fits` (task 1).
- Produces:
  - `problems(schema, instance, budget: Budget)` and `widen(schema, default, budget: Budget)`: the budget is required.
  - `validate(graph, ctx, *, steps: int = VALIDATION_STEPS)` and `analyze(graph, ctx, *, steps: int = ...)`: one
    `Budget(steps)` for `_settings` and the `_Validator` together.
  - `ValidationResult.steps_spent: int`, for the tests and for nothing else.
  - When `TooCostly` is raised inside a check: one `Diagnostic(code="check.too_costly", node=<the step or None>,
    field=<the place being checked>, message=<verbatim>)`, added once; every later check of that validation is
    skipped without a diagnostic of its own; the rest of the validation (structure, references, formulas, sensitive
    scans) goes on.

- [ ] **Step 1: Write the failing tests** through `validate`:

```python
def test_an_ordinary_draft_spends_a_sliver_of_the_budget(): ...     # a 10-step draft with variables, a child
    # workflow and defaults: result.steps_spent < VALIDATION_STEPS // 100, and its diagnostics are today's
@pytest.mark.parametrize("where", ["a variable's default", "an assignment", "a child's input", "a step's config",
                                   "a reference's default"])
def test_a_check_out_of_steps_is_told_once_at_its_place(where): ...  # TWICE-shaped schema, value 30 deep:
    # exactly one ("check.too_costly", <field>), no "config.invalid" from a half-done check
def test_unevaluated_properties_beside_nested_allof_is_told(): ...   # 16 levels, default {}
def test_later_checks_are_skipped_without_noise(): ...               # two costly values: one diagnostic
def test_a_typed_sensitive_value_is_still_reported_when_the_steps_ran_out(): ...
def test_the_rest_of_the_validation_goes_on(): ...                   # an unknown reference elsewhere is reported
def test_a_smaller_budget_gives_the_same_draft_the_same_answer_twice(): ...   # validate(..., steps=5_000) twice
```

- [ ] **Step 2: Run them.** Expected: FAIL; the costly cases take seconds each (sizes chosen to stay under 30 s).
- [ ] **Step 3: Implement.** Thread the budget; catch `TooCostly` at each of the validator's own check sites.
- [ ] **Step 4: Run** `uv run pytest tests/engine tests/core/workflows -n auto -q`. Expected: PASS, no existing test
  changed except for the new `budget` argument where a test calls `problems` or `widen` directly.
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 3: A run's input, a schedule's and a simulation's seeds are checked within a budget

**Files:**
- Modify: `backend/src/dewpoint/apps/inputs.py` (`reasons`), `backend/src/dewpoint/engine/graph/seeds.py`
  (`_schema_problem`, `check`)
- Test: `backend/tests/apps/test_inputs.py`, `backend/tests/engine/graph/test_seeds.py`,
  `backend/tests/apps/api/test_run_input_budget.py` (new)

**Interfaces:**
- Consumes: task 1.
- Produces:
  - `inputs.TOO_COSTLY_TO_CHECK` (the verbatim message); `reasons(schema, value)` keeps its signature, makes
    `Budget(INPUT_STEPS + STEPS_PER_VALUE * values_in(value))`, and returns `[TOO_COSTLY_TO_CHECK]` on `TooCostly`,
    as it returns `[TOO_DEEP_TO_CHECK]` on `RecursionError` today. Its three callers (`inputs.checked`,
    `apps/schedules.py`, `apps/worker/claims.py`) need no change.
  - `seeds.check(...)`: one budget for the call, sized on all its values together; on `TooCostly` the entry being
    checked gets a `SeedProblem` whose text is the `check.too_costly` message, and the others are not checked.

- [ ] **Step 1: Write the failing tests:**

```python
def test_an_input_too_costly_to_check_is_refused_with_its_reason():      # test_inputs.py
    assert reasons(TWICE_INPUT_SCHEMA, {"k": deep(30)}) == [TOO_COSTLY_TO_CHECK]
def test_the_largest_csv_is_checked_within_its_budget():
    # the trigger schema of a 40-column CSV declaration, 10,000 generated rows: reasons == [] and the steps spent
    # (count them with a Budget of your own through bounded.errors) are under half of its budget
def test_an_input_that_breaks_rules_is_told_as_before(): ...            # unchanged reasons for three ordinary cases
def test_a_seed_value_too_costly_to_check_is_a_problem_of_its_entry(): ...   # test_seeds.py
```

  and in `test_run_input_budget.py`, a workflow published directly (`seed_workflow`) with `TWICE` as a field of its
  `input_schema`: starting a run through the route in `apps/api/routes/run_requests.py` with a 30-deep value
  answers as any refused input does (`input_invalid`, with the message), and no run request row is written.

- [ ] **Step 2: Run them.** Expected: FAIL (the first hangs for seconds: use 22 levels there if 30 is too slow
  before the fix).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/apps/test_inputs.py tests/engine/graph/test_seeds.py tests/apps/api -n auto -q`.
  Expected: PASS.
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 4: A step's output type is measured before it is built

**Files:**
- Modify: `backend/src/dewpoint/engine/graph/validate.py` (every `object_schema(...)` call: `_output_schema`,
  `_shape`, `_outputs`, the loop and filter outputs), `backend/src/dewpoint/engine/graph/schemas.py` (a size helper)
- Test: `backend/tests/engine/graph/test_validate_budget.py`

**Interfaces:**
- Produces:
  - `schemas.parts(schema: Mapping[str, Any]) -> int`: every subschema position as written, `$defs` included
    (physical size, not `extent`); iterative.
  - In `_Validator`: sizes kept per built or read type, so measuring a step is a sum over what it reads, never a
    walk of types already measured. A type that would exceed `MAX_BUILT_PARTS` is not built: one
    `Diagnostic(code="step.output_too_large", node=<the step>, message=<verbatim>)`, and the step's output type is
    unknown (`None`) to the steps after it. For the workflow's declared outputs: the same code, `node=None`,
    `field="/settings/outputs"`, and the output schema is `{}`.

- [ ] **Step 1: Write the failing tests:**

```python
def doubling_steps(n): ...   # t0 reads trigger.k; t<i> = {"a": ref("steps.t<i-1>.output"), "b": same}
def test_steps_that_double_their_output_are_refused_at_the_step_that_passes_the_limit():
    codes = diagnostics(doubling_steps(24))
    assert [c for c, _ in codes].count("step.output_too_large") == 1   # the first to pass it; later ones read unknown
def test_the_work_grows_with_the_steps_not_with_what_they_write_out(monkeypatch): ...  # count `_rename_refs` calls
    # for 24 and 48 steps: at most ~2x
def test_a_step_gathering_several_large_outputs_is_not_refused(): ...  # ten reads of a 2,400-part output
def test_declared_outputs_that_double_are_refused(): ...
def test_a_refused_type_is_unknown_downstream_not_an_error_of_its_readers(): ...
```

- [ ] **Step 2: Run them.** Expected: FAIL; 24 steps is too slow before the fix, so the first run uses 18 (about
  15 s) and the test keeps 24 once it passes.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/engine tests/core/workflows -n auto -q`. Expected: PASS.
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 5: Routes, the agent's instructions and the runbook

**Files:**
- Modify: `backend/src/dewpoint/apps/api/mcp/endpoint.py` (`INSTRUCTIONS`, under 7,000 characters),
  `docs/operations/agents.md`, `docs/superpowers/plans/2026-12-25-schema-expansion-bound.md` (one line: closed by
  this plan)
- Test: `backend/tests/apps/api/test_workflow_schema_extent.py`

- [ ] **Step 1: Write the tests:** a draft with `TWICE` as a variable's type and a 30-deep default, and a draft of
  24 doubling transform steps: the validate route answers 200 with the one diagnostic, `sensitive-values` and the MCP
  `get_workflow` and `validate_draft` answer; none measures time.
- [ ] **Step 2: Run them.** Expected: PASS after tasks 2 and 4; a slow or failing one names a path that checks
  without the budget.
- [ ] **Step 3: Add to `INSTRUCTIONS`** one sentence where it states the schema limits: "A value that takes too much
  work to check against its schema is refused (`check.too_costly`), and so is a step whose output is made of too many
  parts (`step.output_too_large`): keep schemas plain and pick the fields you need." The same in a sentence in
  `docs/operations/agents.md`.
- [ ] **Step 4: Run** `uv run pytest tests/apps/api tests/engine tests/core tests/probes -n auto -q`, the four lint
  commands, and `uv run dewpoint api openapi | diff -u ../frontend/src/api/openapi.json -`.
  Expected: PASS, an empty diff.

## Not in this plan

- The worker's check of a step's output against its step type's schema.
- Cancelling a check that is running; any time limit.
- Folding the schedule check's own budget into this one.

## Changed while building task 1 (binding for tasks 2 to 5)

Reviews of the bounded check showed that counting keywords alone doesn't track the library's work, and the owner
chose (2026-12-26) to keep the meter and shrink what it has to cover.

- **What a step is** is defined in `engine/bounded.py`'s docstring: one per subschema applied, one per keyword, plus
  charges for what a keyword loops over, compares or quotes.
- **Budgets:** `VALIDATION_STEPS = 1_000_000` stands. A run input's budget is
  `min(11_000_000, 100_000 + 160 * values_in(value))`: `INPUT_STEPS = 100_000`, `STEPS_PER_VALUE = 160`,
  `MAX_INPUT_STEPS = 11_000_000`. It replaces "100,000 plus 8 for each value" everywhere above.
- **A check yields at most 100 errors** (`bounded.MAX_ERRORS`).
- **Task 2 also refuses, in a workflow's own `input_schema` and `vars_schema`,** with `settings.unsupported_keyword`:
  `uniqueItems`, `unevaluatedProperties`, `unevaluatedItems`, and a `$schema` that is nested or isn't 2020-12.
- **Task 3 also refuses a run's input holding an integer outside 64 bits,** as a non-finite number is refused today.
