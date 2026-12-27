# A Workflow Schema Has a Bounded Written-Out Size: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A workflow's `input_schema` or `vars_schema` can no longer make validation take exponential time or crash:
a schema whose references multiply or chain too far is refused before anything reads it.

**Architecture:** The cost is not in Dewpoint's code. A schema of 1 KB whose definitions each refer twice to the next
describes 2^n parts once written out in full, and the JSON Schema library walks all of them for every value it checks;
so do several of our own readers. A chain of 2,000 references overflows Python's stack and the validator raises. One
linear, iterative measure of a schema (its size and depth once every reference is written out) is taken first in
`_settings`; over either limit, the schema gets one diagnostic and is treated like any other unusable schema, which
already keeps it away from the library and the readers.

**Tech Stack:** Python 3.12, jsonschema Draft 2020-12, pytest (`-n auto`).

**Spec:** none of its own. It keeps a promise the code already makes of tenant-written schemas (the comment in
`_settings`: "only resolvable local $refs, so validation can never raise") and extends the reasoning behind
`settings.unsupported_keyword` for regular expressions: bounded time on tenant input.

## Measured before the change

Schema: `properties: {k: {$ref: d0}}`, `$defs: d_i = {allOf: [{$ref: d_i+1}, {$ref: d_i+1}]}`, 1 KB at 14 levels.

| Case (14 levels) | Time | Where |
|---|---|---|
| `vars_schema`, nothing reads it | 0.17 s | the library checking the variable's default |
| `input_schema`, one step reads the field | 0.15 s | our readers |
| `vars_schema`, one step assigns the variable | 0.73 s | both |

Each level doubles it: about 12 minutes at 24 levels, on a thread that can't be cancelled. A chain
`d_i = {$ref: d_i+1}` of 2,000 definitions raises `RecursionError` out of `validate`.

## Global Constraints

- Every new source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- The measure is linear in the schema's size, iterative (no recursion on references or on nesting), never raises
  whatever JSON it is given, and stops counting once a limit is passed.
- Limits, as constants beside the measure: `MAX_PARTS = 10_000`, `MAX_DEPTH = 64` (the document's own nesting cap,
  `engine/graph/model.py`).
- A schema within both limits gets exactly the diagnostics it gets today. `ENGINE_ABI` stays 11; nothing the run time
  uses changes.
- A refused schema is unusable everywhere `settings.unsupported_keyword` makes it so: no library call on it, no
  reader, no start form check; the sensitive raw scan (`unread_schema_writes`) still runs on it.
- Tests count work or parts, never seconds. A test that would hang when the fix is absent uses a size that fails in
  under 30 s instead.
- Commits are signed off (`git commit -s`) and made only on the owner's go.
- Run only what a task touches: `uv run pytest <paths> -n auto -q` from `backend/`. Never `-n` for
  `tests/apps/cel_evaluator`.

## Planning rulings

1. **Refuse the schema; don't make the readers faster.** The library's cost can't be fixed from here, and a rule on the
   schema protects every reader at once, present and future. Cost if wrong: a legitimate schema over the limit is
   refused; the limit of 10,000 parts is far above what a form of fields needs (a 50-field schema with a shared
   20-part definition used in every field is about 1,000).
2. **One measure, the whole written-out schema**, not only what applies to one value. A doubling through `properties`
   costs the library only as much as the instance is large, but our own readers and the browser walk the schema, not
   an instance. Cost if wrong: a deep tree of shared object definitions is refused though the library would cope.
3. **A definition that refers back to one being written out counts as one part and ends the path.** Recursive types
   stay allowed; their cost is bounded by the instance.
4. **One diagnostic code, `settings.schema_too_large`,** with a message for size and one for depth.
5. **Step types' own schemas and versions already published are not measured.** The first are not written by tenants;
   the second can't exist before a first release.

## Review Focus

1. A doubling that goes through `anyOf`, `oneOf`, `properties`, `items` or `if`/`then`, not only `allOf`: refused the
   same way. Test in task 1.
2. A long chain of references, and a schema nested 64 deep in each of two chained definitions: refused, not raised.
   Test in task 1.
3. A recursive type (a tree whose children are the tree): accepted, and validation behaves as today. Test in task 1.
4. Malformed input to the measure (a `$ref` that isn't text, names nothing, or points outside `$defs`; `$defs` that
   isn't an object; boolean schemas): no exception, and the existing diagnostics for those still appear. Test in
   task 1.
5. Every route that checks a draft answers quickly for a refused schema: validate, export, `sensitive-values`, scope,
   samples, simulation start. Test in task 2.

---

### Task 1: Measure a schema written out in full, and refuse one over the limits

**Files:**
- Modify: `backend/src/dewpoint/engine/schema_refs.py` (the measure), `backend/src/dewpoint/engine/graph/validate.py`
  (`_settings`, and the list of codes that make a schema unusable in `analyze`)
- Test: `backend/tests/engine/test_schema_refs.py`, `backend/tests/engine/graph/test_validate.py`

**Interfaces:**
- Produces, in `schema_refs.py`:

```python
MAX_PARTS: Final = 10_000
MAX_DEPTH: Final = 64

@dataclass(frozen=True)
class Extent:
    parts: int   # subschemas once every local `$ref` is written out; exact up to MAX_PARTS, then MAX_PARTS + 1
    depth: int   # deepest nesting once written out; exact up to MAX_DEPTH, then MAX_DEPTH + 1

def extent(schema: Any) -> Extent:
    """The size of `schema` written out in full. Linear, iterative, never raises."""
```

- How it counts. A part is a subschema position as `subschemas()` yields them, the root included; `$defs` entries
  count only where a `$ref` reaches them. A `$ref` of the form `#/$defs/<name>` adds the parts of its target and one
  level of depth; any other `$ref` adds nothing (its own diagnostic says so). A reference to a definition already
  being written out on the same path counts 1 and goes no deeper. A value that isn't an object counts 1.
- In `_settings`, first thing for each of `input_schema` and `vars_schema`: when `extent(schema)` is over a limit, add

```python
Diagnostic(code="settings.schema_too_large", field=f"/settings/{label}", message=<one of the two below>)
```

  and do nothing else with that schema in `_settings` except the sensitive raw scan.
  - size: "Written out in full, this schema has more than 10,000 parts. Refer to each definition fewer times."
  - depth: "Written out in full, this schema nests more than 64 levels deep. Shorten its chains of references."
- `settings.schema_too_large` joins the codes that make a schema unusable (`analyze`), so `vars_usable` and
  `settings_ok` follow.

- [ ] **Step 1: Write the failing tests for the measure** in `test_schema_refs.py`:

```python
def doubling(levels: int, via: str) -> dict:   # d_i refers twice to d_i+1 through `via`
    ...  # via in: "allOf", "anyOf", "oneOf", "properties", "items+prefixItems", "if+then"

@pytest.mark.parametrize("via", ["allOf", "anyOf", "oneOf", "properties", "items+prefixItems", "if+then"])
def test_a_schema_that_doubles_at_each_level_is_over_the_limit(via):
    assert extent(doubling(40, via)).parts == MAX_PARTS + 1

def test_a_small_schema_is_counted_exactly():
    # {"type":"object","properties":{"a":{"$ref":"#/$defs/s"},"b":{"$ref":"#/$defs/s"}},"$defs":{"s":{"type":"string"}}}
    assert extent(schema) == Extent(parts=5, depth=3)   # root, a, s, b, s; root > a > s

def test_an_unused_definition_counts_nothing(): ...
def chain(n: int) -> dict:   # {"$ref": "#/$defs/d0", "$defs": {d_i: {"$ref": d_i+1}, d_n: {"type": "string"}}}
    ...

def test_a_chain_of_references_is_as_deep_as_it_is_long():   # root 1, d0 2, ..., d30 32
    assert extent(chain(30)).depth == 32 and extent(chain(5000)).depth == MAX_DEPTH + 1
def test_a_type_that_refers_to_itself_is_small():
    # tree = {"type":"object","properties":{"children":{"type":"array","items":{"$ref":"#/$defs/tree"}}}}
    assert extent(schema).parts < 10
def test_the_work_grows_with_the_schema_not_with_what_it_writes_out(monkeypatch):
    # count calls to `subschemas` for doubling(20, "allOf") and doubling(40, "allOf"): at most ~2x
@pytest.mark.parametrize("raw", [None, 1, "s", [], True, {"$ref": 3}, {"$ref": "#/$defs/gone"},
                                 {"$ref": "http://x"}, {"$defs": []}, {"$defs": {"a": True}, "$ref": "#/$defs/a"}])
def test_the_measure_takes_anything(raw):
    extent(raw)
```

- [ ] **Step 2: Run them.** `uv run pytest tests/engine/test_schema_refs.py -n auto -q`. Expected: FAIL, `extent`
  not defined.
- [ ] **Step 3: Implement `extent`.** One pass that sizes each definition once (parts and depth of its own subtree,
  plus what it refers to), in an order that needs no recursion, with back references cut as ruled.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Write the failing validator tests** in `test_validate.py`, each through `validate`:

```python
@pytest.mark.parametrize("label", ["input_schema", "vars_schema"])
def test_a_schema_too_large_written_out_is_refused(label):
    # doubling(18) under properties.k; codes == ["settings.schema_too_large"]; field == f"/settings/{label}"
def test_a_schema_that_chains_too_deep_is_refused_not_raised():      # chain(2000): the depth message
def test_two_definitions_each_nested_deep_are_refused_together(): ...  # 40 levels in d0, ref to d1 with 40 more
def test_a_refused_schema_is_never_handed_to_the_library(monkeypatch):
    # spy on Draft202012Validator.iter_errors and .check_schema: neither is called with the refused schema
def test_a_step_reading_or_assigning_through_a_refused_schema_validates_at_once(): ...
    # doubling(18) in vars_schema, a set_variables step and a transform reading vars.k: returns, same single
    # settings diagnostic plus whatever an unusable schema gives today
def test_a_typed_default_in_a_refused_schema_is_still_reported():
    # doubling(18) with a marked leaf and a default beside it: `sensitive.default` present (raw scan)
def test_a_recursive_type_validates_as_before(): ...                  # no new diagnostic
def test_a_schema_with_a_bad_reference_keeps_its_own_diagnostic(): ...  # `settings.unresolvable_ref`, no new code
```

- [ ] **Step 6: Run them.** Expected: FAIL; the 18-level cases take a few seconds each before failing.
- [ ] **Step 7: Implement** the check in `_settings` and add the code to the unusable list.
- [ ] **Step 8: Run** `uv run pytest tests/engine tests/core/workflows -n auto -q`. Expected: PASS, no other test
  changed.
- [ ] **Step 9: Run** `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run lint-imports`.
  Expected: clean.

### Task 2: Every route that checks a draft answers at once, and the agent is told the rule

**Files:**
- Modify: `backend/src/dewpoint/apps/api/mcp/endpoint.py` (`INSTRUCTIONS`), `docs/operations/agents.md`
- Test: `backend/tests/apps/api/test_workflow_schema_extent.py` (new)

**Interfaces:**
- Consumes: `settings.schema_too_large` (task 1) through `workflow_ops.check_draft`.
- Produces: no route or model change. One sentence in `INSTRUCTIONS`, where it lists what a workflow's schemas may
  not use: "References (`$ref`) may not multiply: a schema must stay under 10,000 parts and 64 levels once written
  out in full." (the instructions test caps the text at 7,000 characters). The same fact, in a sentence, in
  `docs/operations/agents.md`.

- [ ] **Step 1: Write the tests**, a draft saved with `doubling(18)` as its `input_schema` and, separately, as its
  `vars_schema`:

```python
def test_validating_a_draft_with_a_refused_schema_names_it(): ...       # 200, the diagnostic, valid is False
def test_a_draft_with_a_refused_schema_is_exported_or_refused_at_once(): ...   # whatever it answers, it answers
def test_the_sensitive_values_of_a_draft_with_a_refused_schema_are_listed(): ...
def test_the_scope_and_samples_of_a_step_in_such_a_draft_answer(): ...
def test_a_simulation_of_such_a_draft_is_refused(): ...                 # the draft doesn't validate
def test_an_agent_reads_and_validates_such_a_draft(): ...               # MCP get_workflow and validate_draft
```

  Each asserts the status and the diagnostic code or error where one is returned; none measures time.
- [ ] **Step 2: Run them.** `uv run pytest tests/apps/api/test_workflow_schema_extent.py -n auto -q`.
  Expected: PASS if task 1 covers every path; a test that hangs for seconds or fails names a path that reads the
  schema without going through `_settings` first. Fix that path by checking the draft first, and say which it was.
- [ ] **Step 3: Confirm by reading** `apps/api/routes/simulations.py` (the `parse_graph(wf.draft)` call near line
  338), `apps/forms.py`, `apps/inputs.py`, `apps/admission.py` and `apps/schedule_checks.py`: each either works on a
  published version, or reaches the draft's schemas only after `check_draft` found no error on them. List what each
  does in the report.
- [ ] **Step 4: Add the sentence** to `INSTRUCTIONS` and to `docs/operations/agents.md`.
- [ ] **Step 5: Run** `uv run pytest tests/apps/api tests/engine tests/core tests/probes -n auto -q`, the four lint
  commands, and `uv run dewpoint api openapi | diff -u ../frontend/src/api/openapi.json -`.
  Expected: PASS, an empty diff.

## Not in this plan

- Time that grows with schema size times input size (thousands of `allOf` branches checked against a large array):
  polynomial, bounded by the 1 MiB request limit.
- Cancelling a validation that is already running on a worker thread.
- The same measure for step types' schemas.

## As built, and what the review found

- **Every definition is measured**, used or not, and the largest one is the schema's extent: the reference checker
  walks all of `$defs`, so an unreferenced chain crashed it.
- **Planning ruling 3 doesn't hold for every recursive type.** A type that applies itself twice to the same data
  (`A = {allOf: [{properties: {x: A}}, {properties: {x: A}}]}`) is accepted and costs time that doubles with each
  level of the data checked against it (6 s at 18 levels). The same goes for `{items: A, contains: A}`.
- **Two more shapes are still slow, and this change doesn't touch them:**
  - `unevaluatedProperties` or `unevaluatedItems` beside nested `allOf`, with no reference at all (20 s at 16 levels):
    the library checks each branch again to find what was evaluated.
  - Transform steps that each read the previous step's output twice build a type of 2^n parts (15 s at 18 steps), with
    no workflow schema involved.
- A fix for those three needs a design of its own: a step budget on every check of a value against a tenant's schema
  (`apps/schedule_checks.py` already has one), and a cap on the types that steps build.

Those three are closed by `2026-12-26-own-schema-check.md`: the type applied twice by a budget on Dewpoint's own check,
the `unevaluated` keywords by refusing them, and the transform steps by the limit on built types.
