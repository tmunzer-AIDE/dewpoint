# Dewpoint's Own Check of a Value Against a Schema: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every check of a value against a schema at validation and at run start is done by Dewpoint's own code, in
steps that are its work, within a budget; and no type a step builds grows past a limit.

**Architecture:** One module holds the keywords Dewpoint's schemas use: a function that says whether a schema is one
it reads, and a check whose problems are a place and a rule, never text. The validator and the run-input check call it
with a budget; out of steps is one clear error for a draft and a refusal for a run. The JSON Schema library stays only
as the reference the new check is tested against, and for the worker's check of a step's output.

**Tech Stack:** Python 3.12, pytest (`-n auto`), jsonschema 4.x as the test reference.

**Spec:** `docs/superpowers/specs/2026-12-26-own-schema-check-design.md`, with sections 2 to 4 of
`docs/superpowers/specs/2026-12-26-check-step-budget-design.md` (budgets, refusal of a costly run input, the limit on
a built type).

## Global Constraints

- Every new source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- **Agreement:** for every schema the new function reads, the check and `Draft202012Validator` agree on whether a
  value fits, and on the set of (place, keyword) pairs, except where this plan lists a difference.
- **Cost:** the check builds no text, keeps nothing from a failed branch unless asked (ruling 1), never calls the
  JSON Schema library, and counts its own depth. One step for each schema applied to a value, one for each keyword,
  one for each element a keyword walks or compares.
- **Wording:** every sentence shown to a person today for a problem is unchanged.
- Supported, ignored and unsupported keywords are exactly those of the design's section 1. A workflow's own schema
  (`own=True`) also refuses `pattern` and `uniqueItems`.
- Numbers, each a named constant: `VALIDATION_STEPS = 1_000_000`; `MAX_ERRORS = 100`; `MAX_DEPTH = 256` (schema
  applications nested on one path); `MAX_BUILT_PARTS = 100_000`; the run-input budget's three figures are set in
  task 2 from measurement.
- Messages, verbatim:
  - `check.too_costly`: "Checking this value against its schema takes too much work. Simplify the schema, or the
    value."
  - run input: "The run's input takes too much work to check against the workflow's input schema."
  - run input, a number: "The run's input holds a whole number outside the range a workflow can use."
  - `step.output_too_large`: "This step's output is made of too many parts to describe. Read fewer whole outputs, or
    pick the fields you need."
- No message, diagnostic or log line carries a value. The scan for typed sensitive values is not a budgeted check.
- `ENGINE_ABI` stays 11: a workflow within the bounds validates and runs as before.
- Tests count steps or parts, never seconds; the machine is loaded. A test that is slow before a fix uses a size that
  fails in under 30 s.
- Commits are signed off (`git commit -s`) and made only on the owner's go.
- Run only what a task touches: `uv run pytest <paths> -n auto -q` from `backend/`. Never `-n` for
  `tests/apps/cel_evaluator`.

## Planning rulings

1. **A choice keeps its branches' problems only when asked.** The seed check (`engine/graph/seeds.py`, `_excused`)
   decides whether a choice passes by reading why each branch failed. `errors(..., branches=True)` gives a failing
   `anyOf`/`oneOf` its branches' problems, each a place and a rule, at most `MAX_KEPT = 1_000` kept in one check
   (past it: too costly). Every other caller leaves it off. Cost if wrong: none for cost; the design's sentence is
   corrected.
2. **A problem is our own type**, with the fields callers read, and the wording code reads those fields. No object
   pretending to be the library's error.
3. **`_settings` stops calling the library's check of a schema** for a workflow's own schemas; step types' schemas
   keep it at registration (once, at start, trusted) and gain the new function beside it.
4. **The run-input budget is `min(cap, base + per_value * values_in(value))`**, with `base = 100_000`; task 2 sets
   `per_value` and `cap` so the largest ordinary inputs spend at most half: a CSV at the caps (10,000 rows by 87
   texts; the same with 200-value enums), 5,000 rows against a 20-way `oneOf`, a 1 MB text field, a list of 150,000
   numbers. Cost if wrong: an ordinary input refused; the table in the test names what was measured.
5. **Order of problems:** by place, then in the order the schema's keywords are written, as the library does. The
   agreement test compares sets per place; the wording callers sort by place themselves.

## Review Focus

1. A schema the function reads on which the check and the library disagree. Test in task 2 (generated, fixed seed).
2. JSON Schema's own equality: `1` equals `1.0`, `true` doesn't equal `1`, in `const`, `enum`, `uniqueItems`, and
   `type: integer` taking `1.0`. Test in task 2.
3. A check out of steps, or too deep, never reads as "fits". Tests in tasks 2 and 3.
4. A schema with a keyword outside the list is refused by name and never checked against. Tests in tasks 1 and 3.
5. The costly shapes found so far, each stopped within its budget, in steps: a type applied twice to the same data;
   nested `allOf`; thousands of branches times thousands of items; a choice of 100 `false` over a 1 MB text; a
   4,300-digit integer under `not`; a 60-deep chain of references over 68,000 objects; `const`/`enum` of thousands of
   entries over thousands of values. Tests in task 2.

---

### Task 1: Which schemas the check reads

**Files:**
- Create: `backend/src/dewpoint/engine/schema_check.py`
- Test: `backend/tests/engine/test_schema_check_reads.py`

**Interfaces:**
- Produces:

```python
SUPPORTED: Final[frozenset[str]]   # the design's keywords that are checked
IGNORED: Final[frozenset[str]]     # annotations; any key starting with "x-" is ignored too
OWN_REFUSED: Final = frozenset({"pattern", "uniqueItems"})

@dataclass(frozen=True)
class Unread:
    pointer: str      # JSON pointer of the subschema holding the keyword
    keyword: str
    why: Literal["unsupported", "malformed"]

def unread(schema: Any, *, own: bool = False) -> list[Unread]:
    """Why `schema` is not one the check reads: each keyword outside the supported and ignored sets (with `own`, also
    `pattern` and `uniqueItems`), and each supported keyword whose value has the wrong form. Empty: it is read.
    Linear, iterative, takes any JSON, builds no text from the schema's values."""
```

- Well-formed means, per keyword, what the check will rely on: `type` a known type name or a non-empty list of
  distinct ones; `properties`, `$defs`, `dependentSchemas` objects of schemas; `required` a list of texts;
  `dependentRequired` an object of lists of texts; `items`, `additionalProperties`, `propertyNames`, `contains`,
  `not`, `if`, `then`, `else` a schema (an object or a boolean); `allOf`, `anyOf`, `oneOf` non-empty lists of
  schemas; `prefixItems` a list of schemas; `enum` a list; the `min*`/`max*` counts non-negative whole numbers;
  `minimum`, `maximum`, `exclusive*` numbers; `multipleOf` a number above zero; `pattern` a text that compiles;
  `uniqueItems` a boolean; `$ref` a text; `$schema` only at the root and only the 2020-12 URI. A schema is an object
  or a boolean. Names under `properties`, `$defs`, `dependentSchemas`, `dependentRequired` are names, not keywords.
- Whether a `$ref` resolves stays `schema_refs.ref_problems`' business.

- [ ] **Step 1: Write the failing tests:** each supported keyword well-formed reads (`unread(...) == []`); each
  unsupported one is named at its place (`unevaluatedProperties`, `unevaluatedItems`, `patternProperties`, `$id`,
  `$anchor`, `$dynamicRef`, `dependencies`, `definitions`, `additionalItems`, `extends`, a made-up name, a nested
  `$schema`, a root `$schema` of draft-07); `own=True` also names `pattern` and `uniqueItems`, at any depth; one
  malformed value per keyword; a property named `pattern` or `uniqueItems` is not a keyword; every installed step
  type's `config_schema` and `output_schema` reads (flow, mist, http, email, syslog, webhook, testkit: build the list
  as `tests/support/catalog.py` does); a 2,000-deep and a 100,000-wide schema return without recursion error; nine
  kinds of non-schema JSON (`None`, `1`, `"s"`, `[]`, ...) return a finding or nothing, never raise.
- [ ] **Step 2: Run them.** `uv run pytest tests/engine/test_schema_check_reads.py -n auto -q`. Expected: FAIL, no
  module.
- [ ] **Step 3: Implement** the keyword tables and `unread`.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Run** `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run lint-imports`.
  Expected: clean.

### Task 2: The check, its agreement with the library, and its cost

**Files:**
- Modify: `backend/src/dewpoint/engine/schema_check.py`
- Test: `backend/tests/engine/test_schema_check.py`, `backend/tests/engine/test_schema_check_agrees.py`,
  `backend/tests/engine/test_schema_check_cost.py`

**Interfaces:**
- Consumes: task 1's tables.
- Produces:

```python
class TooCostly(Exception): ...            # out of steps, too deep, or too much kept: what is left isn't checked

class Budget:
    def __init__(self, steps: int) -> None: ...
    left: int
    def spend(self, steps: int = 1) -> None: ...     # raises TooCostly

@dataclass(frozen=True, slots=True)
class Problem:
    path: tuple[str | int, ...]      # the place in the value
    keyword: str
    rule: Any                        # the keyword's own value in the schema
    instance: Any                    # the value at the place, by reference
    schema: Mapping[str, Any] | bool # the schema holding the keyword
    in_names: bool = False           # found while checking a property's name (`propertyNames`)
    matched: int = 0                 # `oneOf`: how many branches fit (0 or at least 2)
    branches: tuple[tuple["Problem", ...], ...] = ()   # only with `branches=True`: each failing branch's problems

def values_in(value: Any) -> int: ...   # every object, list, text, number, boolean and null; iterative

def errors(schema: Mapping[str, Any] | bool, value: Any, budget: Budget, *,
           limit: int = MAX_ERRORS, branches: bool = False) -> Iterator[Problem]: ...
def fits(schema: Mapping[str, Any] | bool, value: Any, budget: Budget) -> bool: ...

INPUT_STEPS: Final = 100_000
STEPS_PER_VALUE: Final[int]        # set in this task from the table (ruling 4)
MAX_INPUT_STEPS: Final[int]        # twice what the largest ordinary input spends, rounded up to a million
def input_budget(value: Any) -> Budget: ...
```

- `errors` assumes `unread(schema) == []` and local `$ref`s that resolve; given anything else it raises `ValueError`
  naming the keyword, never guesses.
- A `$ref` is looked up in the root schema's `$defs`. Choices, `not`, `if`, `contains` and `propertyNames` branches
  run in "does it fit" mode: stop at the first problem, keep nothing (unless `branches=True`, for `anyOf`/`oneOf`).
- `pattern` uses `re.search` and spends `len(text) // 64 + 1`.
- Differences from the library, all listed in the agreement test: no branch problems unless asked; at most `limit`
  problems; `format` never asserted.

- [ ] **Step 1: Write the failing tests.**
  - `test_schema_check.py`: per keyword, fits and doesn't, with the problem's `path`, `keyword`, `rule`; the equality
    cases of Review Focus 2; `oneOf` with none and with two fitting (`matched`); `branches=True` gives each failing
    branch's problems and `False` gives none; `limit`; a value 300 levels deep against a recursive type raises
    `TooCostly`, not `RecursionError`; a check nested `MAX_DEPTH` deep completes with 300 frames already on the
    stack (so the depth counter, not Python's limit, is what stops a check); an unread schema raises `ValueError`.
  - `test_schema_check_agrees.py`: fixed seed, at least 5,000 generated pairs over every supported keyword (adapt
    `/private/tmp/claude-501/s/575630950207/scratchpad/budget-rev1/fuzz.py`; it must not be imported from there):
    `fits` equals `Draft202012Validator(schema).is_valid(value)`, and the set of `(path, keyword)` equals the
    library's `(tuple(e.absolute_path), e.validator)` for top-level errors; plus every installed step type's
    `config_schema` against three generated configs each.
  - `test_schema_check_cost.py`: the costly shapes of Review Focus 5, each raising `TooCostly` within
    `input_budget(value)` or `Budget(VALIDATION_STEPS)`; the ordinary inputs of ruling 4, each at most half of
    `input_budget(value)`, with the steps of each in the test as a comment table; a property test that the check's
    Python call count (`sys.setprofile`) is at most `40 * steps + 200` on the generated pairs; `tracemalloc` peak for
    the 1 MB text under a choice of 100 `false` stays under 8 MB above the input.
- [ ] **Step 2: Run them.** Expected: FAIL, names not defined.
- [ ] **Step 3: Implement** the check, then set `STEPS_PER_VALUE` and `MAX_INPUT_STEPS` from the measured table.
- [ ] **Step 4: Run them.** Expected: PASS. Report the table (steps, percent of budget) and the worst microseconds
  per step seen, for the record only.
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 3: Validation uses the check, within one budget

**Files:**
- Modify: `backend/src/dewpoint/engine/graph/validate.py` (`_settings`, `_regex_keywords`, `_Validator.__init__`'s
  `unset`, `_schema_errors`, `_check_instance`, `_ref_value`, `analyze`, `validate`),
  `backend/src/dewpoint/engine/graph/schema_messages.py` (`problems`, `explain`, `_extra`, `_names_check`),
  `backend/src/dewpoint/engine/graph/schemas.py` (`widen`, `_fits`),
  `backend/src/dewpoint/engine/registry/catalog.py` (`_schema_problems`), other callers of `problems`/`widen`/
  `explain` (`grep`)
- Test: `backend/tests/engine/graph/test_validate_budget.py` (new), `backend/tests/engine/graph/test_schema_messages.py`

**Interfaces:**
- Consumes: `unread`, `errors`, `fits`, `Budget`, `TooCostly`, `Problem` (tasks 1 and 2).
- Produces:
  - `_settings`: for each of `input_schema` and `vars_schema`, after the size rule (`extent`), `unread(schema,
    own=True)` replaces `Draft202012Validator.check_schema` and `_regex_keywords`. An unsupported keyword is
    `settings.unsupported_keyword` at `/settings/<label><pointer>/<keyword>`; a malformed one is
    `settings.invalid_schema` at the same kind of place, message "`<keyword>` isn't written as JSON Schema expects."
    The existing message for the regular-expression keywords is kept for `pattern` and `patternProperties`; the
    others say "`<keyword>` isn't supported in a workflow's schemas."
  - `problems(schema, instance, budget)`, `widen(schema, default, budget)`, `explain(problem: Problem)`.
  - `validate(graph, ctx, *, steps: int = VALIDATION_STEPS)`; `ValidationResult.steps_spent`.
  - `TooCostly` in a check: one `Diagnostic(code="check.too_costly", node=<step or None>, field=<the place>)`, once;
    later checks of that validation are skipped; the rest of the validation goes on.
  - `catalog._schema_problems` also reports `unread(schema)` findings, so a step type with a keyword outside the list
    is refused at registration.

- [ ] **Step 1: Write the failing tests:** an ordinary draft spends under 1% of the budget and gets today's
  diagnostics; for each of a variable's default, an assignment, a child's input, a step's config and a reference's
  default, a costly value gives exactly one `check.too_costly` at its place and no half-done `config.invalid`; later
  checks skipped without noise; a typed sensitive value still reported when the steps ran out; the rest of the
  validation goes on; each newly refused keyword in a workflow's own schema (`uniqueItems`, `unevaluatedProperties`,
  `unevaluatedItems`, nested `$schema`, `dependencies`) is `settings.unsupported_keyword` at its place and the schema
  is unusable (no check runs against it); a malformed keyword is `settings.invalid_schema` without quoting its value;
  every existing wording test still passes with problems built by the check.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** No `jsonschema` import remains in `validate.py`, `schema_messages.py` or `schemas.py`.
- [ ] **Step 4: Run** `uv run pytest tests/engine tests/core/workflows -n auto -q`. Expected: PASS. An existing test
  may change only: to pass a budget; to build a `Problem` instead of a library error; or because it asserted a
  refusal that now has a new code or message for a keyword this plan refuses (list each).
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 4: A run's input, a schedule's and a simulation's seeds

**Files:**
- Modify: `backend/src/dewpoint/apps/inputs.py` (`reasons`, `checked`), `backend/src/dewpoint/engine/graph/seeds.py`
  (`_schema_problem`, `_excused`, `check`)
- Test: `backend/tests/apps/test_inputs.py`, `backend/tests/engine/graph/test_seeds.py`,
  `backend/tests/apps/api/test_run_input_budget.py` (new)

**Interfaces:**
- Consumes: tasks 1 and 2.
- Produces:
  - `inputs.TOO_COSTLY_TO_CHECK`, `inputs.NOT_INT64` (the verbatim messages). `reasons(schema, value)` keeps its
    signature and its sentences, checks with `input_budget(value)`, and answers `[TOO_COSTLY_TO_CHECK]` on
    `TooCostly`. `checked` refuses an input holding a whole number outside `-(2**63) .. 2**63 - 1` with `[NOT_INT64]`,
    before the schema check, where it refuses a non-finite number today.
  - `seeds.check`: one `input_budget` for the call, on all its values; `_excused` reads `Problem.branches`
    (`errors(..., branches=True)`); on `TooCostly` the entry being checked gets a problem with the `check.too_costly`
    sentence and the rest are not checked.

- [ ] **Step 1: Write the failing tests:** a costly input is refused with its reason; an input with `2**63` is
  refused with `NOT_INT64` and one with `2**63 - 1` isn't; the largest CSV is checked within half its budget; three
  ordinary refusals read as before; a seed value too costly to check is a problem of its entry; the seed check's
  existing cases about choices pass unchanged; and, through the run-start route with a workflow published directly,
  a costly value answers as any refused input does and no run request row is written.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/apps/test_inputs.py tests/engine/graph/test_seeds.py tests/apps/api -n auto -q`.
  Expected: PASS.
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 5: A step's output type is measured before it is built

**Files:**
- Modify: `backend/src/dewpoint/engine/graph/validate.py` (every `object_schema(...)` call),
  `backend/src/dewpoint/engine/graph/schemas.py` (a size helper)
- Test: `backend/tests/engine/graph/test_validate_budget.py`

**Interfaces:**
- Produces: `schemas.parts(schema) -> int` (every subschema position as written, `$defs` included; iterative). In
  `_Validator`, sizes kept per type read or built, so measuring a step is a sum. A type that would pass
  `MAX_BUILT_PARTS` is not built: one `Diagnostic(code="step.output_too_large", node=<the step>)`, and the step's
  output has no known type afterwards; for the workflow's declared outputs, the same code at `/settings/outputs`.

- [ ] **Step 1: Write the failing tests:** 24 transform steps each reading the previous output twice give exactly one
  `step.output_too_large`, at the first step past the limit; the work (calls to `_rename_refs`) for 24 and 48 steps
  differs by at most about 2x; ten reads of a 2,400-part output are not refused; declared outputs that double are
  refused; a refused type is unknown downstream, not an error of its readers.
- [ ] **Step 2: Run them.** Expected: FAIL (run with 18 steps first: about 15 s before the fix).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/engine tests/core/workflows -n auto -q`. Expected: PASS.
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 6: Routes, the agent's instructions, the runbook, and the meter's removal

**Files:**
- Delete: `backend/src/dewpoint/engine/bounded.py`, `backend/tests/engine/test_bounded.py` (untracked, never
  committed)
- Modify: `backend/src/dewpoint/apps/api/mcp/endpoint.py` (`INSTRUCTIONS`, under 7,000 characters),
  `docs/operations/agents.md`, `docs/superpowers/plans/2026-12-25-schema-expansion-bound.md` (one line: its three
  open shapes are closed here)
- Test: `backend/tests/apps/api/test_workflow_schema_extent.py`

- [ ] **Step 1: Write the tests:** a draft whose variable has a type applied twice to itself and a 30-deep default,
  and a draft of 24 doubling transform steps: the validate route answers 200 with the one diagnostic, and
  `sensitive-values`, the MCP `get_workflow` and `validate_draft` answer.
- [ ] **Step 2: Run them.** Expected: PASS after tasks 3 and 5.
- [ ] **Step 3: Update `INSTRUCTIONS` and `docs/operations/agents.md`:** the keywords a workflow's schemas may use
  (one sentence naming what is refused: regular expressions, `uniqueItems`, the `unevaluated` keywords, other
  dialects), and the two refusals (`check.too_costly`, `step.output_too_large`).
- [ ] **Step 4: Delete the meter and its tests.** `grep -rn "bounded" backend/src backend/tests` finds nothing.
- [ ] **Step 5: Run** `uv run pytest tests/apps/api tests/engine tests/core tests/probes -n auto -q`, the four lint
  commands, and `uv run dewpoint api openapi | diff -u ../frontend/src/api/openapi.json -`.
  Expected: PASS, an empty diff.

## Not in this plan

- The worker's check of a step's output against its step type's schema (stays on the library).
- The schedule check's own narrower check and budget.
- Asserting `format`. Cancelling a check that is running.

## Added while building (2026-12-26)

### Task 3b: The readers of sensitive marks don't multiply with the data's depth

Found by task 3's implementer: with a type applied twice to the same data
(`A = {"allOf": [{"properties": {"x": {"$ref": A}}}, {"properties": {"x": {"$ref": A}}}]}`), the readers in
`engine/sensitive.py` carry, at each level of the value, one copy of a schema per path that leads to it, so their
work doubles with each level. At 30 levels a validation never finished. They run at validation (the scan for typed
sensitive values) and when a run's input is prepared, on tenants' schemas and values, with no budget.

**Files:**
- Modify: `backend/src/dewpoint/engine/sensitive.py`
- Test: `backend/tests/engine/test_sensitive.py`

**Interfaces:**
- No signature changes. Wherever a reader gathers the schemas that apply at one place of the value (`expand`,
  `children`, `elements`, `map_values`, `all_elements`, `_values`, `_nested`, `_step`, `_schemas_at` and what they
  feed), each schema object is kept once, by identity, in the order of its first appearance.
- Every reader's answer is unchanged for every schema and value: the same positions, the same strings, the same
  reduced schema, in the same order.
- `ENGINE_ABI` stays 11: the replay goldens (`tests/engine/replay`) pass unchanged.

- [ ] **Step 1: Write the failing tests** in `test_sensitive.py`: for the type above with a mark at the leaf, count
  the calls to `expand` (or the schemas carried at each level) for values 10, 20 and 40 levels deep: the count grows
  by at most a constant per level, where today it doubles; `marked_positions`, `is_marked`, `may_hold_marked`,
  `marked_positions_at`, `marked_strings` and `marking` each answer for a 60-level value; the same for a doubling
  through `items`/`prefixItems`, through `additionalProperties` and through `anyOf` of two references.
- [ ] **Step 2: Run them.** Expected: FAIL (use 16 levels for the first run so it ends).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: A differential test with a fixed seed:** keep a copy of today's functions in the test file (the
  version before your change, verbatim) and compare each reader's answer with the new one on a few thousand generated
  schemas and values, including marks under `properties`, `additionalProperties`, `patternProperties`, `items`,
  `prefixItems`, `propertyNames`, unions and `$ref`s: identical answers, in order.
- [ ] **Step 5: Run** `uv run pytest tests/engine tests/core/workflows tests/apps/test_inputs.py -n auto -q` and the
  four lint commands. Expected: PASS, replay goldens unchanged.

## As built (2026-12-26)

The whole-branch review found that the readers of sensitive marks had no work limit, so the owner decided to close
that too, at `ENGINE_ABI` 12. What was built beyond the six tasks above:

- **Task 3b and 3c:** the readers of sensitive marks keep each schema once per place, share one read between sibling
  values through a memo capped in memory, and name places through a shared walk.
- **Task 5, extended:** a built type is also limited in depth (64 levels) and one validation in total
  (1,000,000 parts); a built type carries only the definitions it reaches, so stored output schemas are smaller;
  reading into a wide type is remembered per validation and spent from the validation's budget.
- **The fix wave:** every reader of sensitive marks takes a budget. Out of it, a run's input is refused, a draft gets
  `sensitive.too_costly` and is refused to an agent and to an export, and a value in a run's preview is shown fully
  redacted (the change to replayed code: `ENGINE_ABI` 12, new replay histories recorded beside the old). Input and
  seed checks run in a thread.
- **Figures:** `STEPS_PER_VALUE = 80`, `MAX_INPUT_STEPS = 11_000_000`, `SCAN_STEPS = 1_000_000`,
  `PREVIEW_STEPS = 100_000 + 80` per value, `MAX_BUILT_PARTS = 100_000`, `MAX_BUILT_DEPTH = 64`,
  `MAX_BUILT_TOTAL = 1_000_000`.

### Not closed by this change

All older than it, and all the same fault (a path written as text for every value):

- `engine/graph/model.py` `_admission_problems` (the draft format check, in `parse_graph`): peak memory is name
  length times values; a 140 KB draft peaked at 806 MB. On the API's event loop for a draft check, and again in
  workflow code when a program is built. The most serious.
- `engine/graph/sensitive_writes.py` `node_writes`: a place written and hashed per value once one is found (9.6 s for
  a 500 KB draft with one typed secret).
- `engine/split.py` `fit` (workflow code), for a value that doesn't fit a command.
- A large marks record: 60 MB of pointers for an 800 KB input of 100,000 marked strings under a long name.

  The four above are closed by `docs/superpowers/plans/2026-12-28-path-text.md`, which also limits a name in a
  workflow document to 256 characters. Still open:
- `apps/schedule_checks.py` words places without a budget.
- `preview`'s budget has no cap: a 64 KiB value can spend about 2.7 million steps, near Temporal's workflow-task
  deadline on a slow machine.

### Rulings made while building

Each as the lead recorded it: what was decided, why, and what it costs if wrong.

- (accepted from an implementer) findings stop at MAX_UNREAD = 100 — one long name with many bad keywords was quadratic — cost if wrong: a schema with more than 100 problems shows the first 100.
- findings also stop once their pointers total more than 65,536 characters — a 1 MB property name under 200 bad keywords made 98 MB of pointer text — cost if wrong: a schema with very long names shows fewer than 100 problems.
- multipleOf follows the library's float arithmetic and is exact only where the library raises — exact arithmetic would refuse 0.5 as a multiple of 0.1, accepted today — cost if wrong: none; it is today's answer.
- an enum's entries are keyed once per check (a set of canonical keys, built on first use and paid for then), so membership costs the value's own key, not the list's length — a CSV whose columns are 200-value enums set the cap at 30 million steps (6-15 s) — cost if wrong: a little memory per enum per check. Budget figures to be re-measured.
- uniqueItems refusing [[1],[true],[1]] where the library accepts stands — the library only compares sorted neighbours and is wrong; no installed schema has uniqueItems over such values — cost if wrong: a step type relying on the library's leniency sees a config refused.
- MAX_DEPTH = 256 is kept knowingly — it refuses some recursive types within 64 levels of data (4+ schema applications a level) that the library answers — cost if wrong: such a type's deep values are told "too costly".
- accepted limits: a oneOf of 40+ variants over thousands of rows, and a text of several MB against an enum, pass half or all of their budget.
- test_a_refused_schema_is_never_handed_to_the_library (both labels) is deleted — it asserts calls to a library validation no longer makes; the new file has its equivalent for the check — cost if wrong: none.
- check.unreadable_schema (a child workflow published with a keyword now refused, when a parent's input reaches it) is accepted — without it validate would raise — cost if wrong: a parent fails validation until its child is republished.
- the three existing tests that lost cases asserting now-refused keywords are accepted (the plan's third allowed reason).
- the older TypeError (a variable declared `true` beside $defs, once assigned) is fixed in this task — validate must never raise on tenant input.
- schema_check gets a dedicated NotRead(ValueError); only it is caught, and _fits no longer swallows it — a built schema the check can't read is our bug, not a child workflow's — cost if wrong: a bug in a composer raises in tests instead of silently widening a type.
- M4 accepted (the 100 limit counts problems before identical sentences merge).
- expand and all_elements keep returning duplicates (the implementer's choice): validate._some_of writes their list into a filter step's stored redaction schema, which must not change; the readers use a new _applying instead — cost if wrong: none; the brief's "expand keeps each once" is replaced.
- the same fix is extended to engine/runtime/projection.py (location: still doubling, 1.9M reads at 16 levels, reachable through run input errors, schedules and the worker; _walk: quadratic) and sensitive_writes._outermost (quadratic), answers unchanged and proven by a differential test — cost if wrong: run-time code is touched; the replay goldens and the differential test are the guard.
- a child workflow's stored schemas are decided at the door: nested $schema dropped from the copy used; if unread() or ref_problems() still finds something, the step that runs the child gets one check.unreadable_schema at /workflow_id ("published with a schema Dewpoint doesn't read; publish it again"), its input isn't checked and its output has no known type — nothing unreadable can then reach a built or stored type — cost if wrong: a parent of an old child with a refused keyword loses type checking of that step until the child is republished.
- task 3c, same implementer: within one call the readers remember what a set of schemas gives for a kind of child (so sibling values share one read), and return at once when the schema holds no mark at all; answers unchanged, proven as before — the product is polynomial but reaches an hour within the size limits — cost if wrong: run-time code touched again; guarded by the differential tests and the replay goldens.
- test_a_dialect_declared_inside_is_budgeted_through_validate changes to expect the refusal (settings.unsupported_keyword) and no schedule check — the plan's third allowed reason; a nested dialect can no longer reach the schedule check through a draft — cost if wrong: none.
- (accepted from an implementer) the new sentence "The workflow's input schema can't be read; publish the workflow again."; TOO_DEEP_TO_CHECK kept for a costly value nested past 64 levels; a child's input isn't checked for 64-bit whole numbers (its values are computed by the parent's run, where whole numbers are 64-bit already).
- no budget on the marks readers now — what remains is p declared names x b branches per set of schemas (bounded by the 10,000-part rule) — cost if wrong: a schema built so each path meets a new set of schemas could still make their work follow the number of values; recorded as a limit for the owner.
- accept that with no mark a value nested deeper than 992 returns [] where HEAD raised RecursionError (inputs are capped at 64 levels) — the new answer is the right one — cost if wrong: none known.
- location gains optional `places` (a per-call memo shared between problems) and `spend`; reasons and the seed check use both and answer "too costly" when wording runs out — the budget must cover the whole refusal, not only the check — cost if wrong: a refusal whose wording is costly is told "too much work" instead of its places.
- one validation builds at most MAX_BUILT_TOTAL = 1,000,000 parts in all; past it a step that would build more gets step.output_too_large with a message of its own — the per-type limit alone lets 500 steps each read a 98,302-part type whole (extrapolated 4 minutes and 9 GB) — cost if wrong: a workflow whose steps together copy more than a million parts of type (about 424 steps each keeping the largest installed output whole) is refused.
- (accepted from an implementer) the "24 vs 48 steps" work test compares whole cycles (9 vs 18 with a lowered limit), since counting restarts after each refusal.
- (accepted from an implementer) a step that reads nothing marked sensitive builds no redaction schema (nothing was stored for it before either) — otherwise every transform counted twice.
- what a reference learns from the whole type it names (its alternatives, whether it holds marks) is remembered per type within one validation — 2,000 references each reading a ~100,000-part type extrapolate to 4-6 minutes — cost if wrong: a little memory per large type.
- a built type carries only the definitions it can reach, always — the alternative (prune only near a limit) keeps stored bytes but leaves two shapes of output and the 15 MB output schemas the old code stored — cost if wrong: stored output schemas of newly published versions differ in bytes (smaller) from what the old code stored; meaning unchanged, proven by a differential test; redaction schemas byte-identical.
- navigate's JSON keys are remembered per schema object within a validation and its work is spent from the validation's budget (check.too_costly at the reference when it runs out) — cost if wrong: a draft with very wide unions read through many paths is told "too much work" instead of resolving.
- in reasons, each worded place spends len(place) // 64 and a told place is cut at 300 characters — a 15,000-character property name made a 4.65 MB refusal and 98 MB peak for 15,930 steps, past Temporal's 2 MiB payload limit on the child-input path — cost if wrong: a place longer than 300 characters is shown cut.
- when validation's scan runs out, the diagnostic is sensitive.too_costly (its own code), every other message of that validation that can quote input is hidden, the export refuses with reason sensitive_unchecked, sensitive-values answers 422 too_costly — an unfinished scan means any message might quote a typed value — cost if wrong: a draft with a too-costly scan shows only generic messages until it is simplified.
- preview's budget is 100,000 + 80 per value; out of it the whole value is shown redacted — the owner decided the semantics (ABI 12); the figure mirrors the input budget — cost if wrong: an ordinary large value shown fully redacted (the implementer measures the largest installed output with marks and stops if it passes half).
- readers called on step types' own schemas in the worker stay unbudgeted (trusted schemas; design non-goal).
- the frontend's notPortable gains a clause for sensitive_unchecked and a whole sentence when no clause matches — "it has " with nothing after is a visible fault — cost if wrong: one sentence of UI text.
- (accepted from an implementer) an ordinary 58-step draft with 580 references spends 3.9% of SCAN_STEPS (the brief's "well under 1%" was a guess); a schedule's fixed input uses the same budget in a thread; when the scan stops, step diagnostics keep only their top-level field.
- a second, small pass is made although the process allows one fix wave — the owner decided "close all", the $ref gap sits in workflow code and must land before ABI 12 ships — cost if wrong: one more round of work.
- each $ref's target is remembered per call (no change to preview's count); pointers are written only where reported; preview's budget becomes min(1,000,000, 50,000 + 40 per value) and the abi12 histories are re-recorded — ordinary previews cost at most 20 a value and a 64 KiB value could spend 2.7M steps near Temporal's task deadline — cost if wrong: an ordinary large value shown fully redacted (the fixer stops if any ordinary case passes half).
- G3 is withdrawn; preview's budget stays as reviewed (100,000 + 80 per value, no cap) — my halving was not grounded in measurement; the reviewed budget keeps every ordinary case at 13.1% or less and is deterministic; the abi12 histories stay as recorded — cost if wrong: a 64 KiB value can spend about 2.7 million steps in one preview, near Temporal's workflow-task deadline on a slow machine; noted for the owner.
- engine/split.py by_size gets the same pointer fix as G2, answers unchanged — the 1 MB long-key input still takes 5.2 s there — cost if wrong: run-time code touched; guarded by a differential test.
- (accepted from an implementer) a reported place costs a step per 8 characters (a long name over many marked values could otherwise give a huge answer); CSV columns are named by index from 0 in the export sentence.
