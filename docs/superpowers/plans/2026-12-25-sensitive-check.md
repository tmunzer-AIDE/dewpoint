# Sensitive-Value Check That Never Skips: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A value typed into a field marked sensitive is always found, whatever else is wrong with the workflow, so
that neither an agent's `get_workflow` (draft or published version) nor the browser's export ever hands one over.

**Architecture:** Today the validator finds such values as a side effect of validating: it stops looking wherever it
stops validating. This plan moves the per-step check into one function that needs only the step, its type's schema and
the two schemas a step can write into (variables, a child workflow's input), and calls it in both cases: from the
validator when the graph is sound, and directly when it isn't. Where a schema or a value can't be read at all, the check
fails closed: it reports the place as holding a typed value. `get_workflow` then asks a small route of its own instead
of borrowing the export's refusal.

**Tech Stack:** Python 3.12, FastAPI, jsonschema Draft 2020-12, pytest (`-n auto`).

**Spec:** `docs/superpowers/specs/2026-09-29-engine-2b-design.md` §3.8 (sensitive literals are refused) and
`docs/superpowers/specs/2026-12-23-mcp-oauth-design.md` (an agent is never handed a secret). No new spec: this closes
the limit stated in PR #165 and in `docs/operations/agents.md`.

## Global Constraints

- Every new source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- No diagnostic, error, audit entry or log line ever carries the value: a place is named by step id and field only.
- Tests make secret-shaped values at run time (`secrets.token_hex(12)`); CI scans for secret shapes.
- The diagnostic codes stay `sensitive.literal` and `sensitive.default`; the export's reason stays `sensitive_literal`.
- `ENGINE_ABI` stays 11: no graph that publishes today validates differently. The replay goldens must pass unchanged.
- A workflow with no problem gets exactly the diagnostics it gets today. Within one step, their order may change; an
  existing test may be changed only to follow that order.
- Fail closed: where the check can't read a schema or a value, it reports; it never answers "nothing found".
- Commits are signed off (`git commit -s`) and made only on the owner's go.
- Run only what a task touches: `uv run pytest <paths> -n auto -q` from `backend/`. Never `-n` for
  `tests/apps/cel_evaluator`.

## Planning rulings

1. **What no schema marks isn't sensitive.** A step whose type isn't installed has no schema, and neither has the
   input of a workflow that doesn't exist or has no published version. Nothing says which of their fields is
   sensitive, so their values are not reported. The expected-failure test for "an unknown workflow's input" becomes a
   test that pins this, and the runbook says it. Cost if wrong: a value typed for a child workflow that was later
   deleted or never published is shown to an agent. The alternative, refusing every literal written to an unknown
   workflow, would stop an agent reading its own draft whenever it names a workflow nobody has published yet.
2. **An unreadable place is reported with the same code and its own message.** No new code, so the export, the editor
   and the agent tool need no new case.
3. **`get_workflow` gets its own route**, `GET /t/{tenant_id}/workflows/{workflow_id}/sensitive-values`, taking an
   optional `version_id`. The export refuses for reasons that have nothing to do with secrets, and has no form for a
   published version. Cost: one more route in the OpenAPI document; the frontend doesn't call it.
4. **A published version is checked against today's step types and child workflows**, not those pinned when it was
   published. The question is only whether a value is typed where a schema marks it.

## Review Focus

1. A value envelope refused for another reason (literal-only place, kind not allowed) at a sensitive position: still
   reported. Test in task 1.
2. A property named `default`, `enum`, `const` or `examples` beside a sensitive field in an unreadable schema: not
   reported (no false refusal). Test in task 3.
3. Two steps sharing an id, each holding a typed value: both reported. Test in task 2.
4. An assignment to a variable when the variables schema can't be read and holds a mark: reported. Test in task 2.
5. The draft changing between the check and the read in `get_workflow`: the draft returned is the one checked. Test in
   task 4.

---

### Task 1: One function finds what a step writes, before any other refusal

**Files:**
- Create: `backend/src/dewpoint/engine/graph/sensitive_writes.py`
- Modify: `backend/src/dewpoint/engine/graph/validate.py` (`_cel_writes`, `_writes_sensitive`, `_sensitive_literals`
  move out; `_check_literals`, `_node` and `_value` call the new function)
- Test: `backend/tests/engine/graph/test_sensitive_writes.py`, `backend/tests/engine/graph/test_validate_sensitive.py`

**Interfaces:**
- Produces, in `sensitive_writes.py`:

```python
UNREADABLE: Final = object()  # a schema that can't be read and holds a mark: all written into it counts

def node_writes(
    n: GraphNode,
    spec: NodeTypeSpec,
    vars_root: Mapping[str, Any] | object,      # the variables schema, or UNREADABLE
    child_input: Mapping[str, Any] | None,      # a run_workflow step's child input schema; None when unknown
) -> list[Diagnostic]:
    """Every `sensitive.literal` of one step: literals in place and value envelopes, in config order."""
```

- The messages `_SENSITIVE_LITERAL` (unchanged text) and a new
  `SENSITIVE_UNREADABLE = "This field is marked sensitive and its value can't be read, so it is treated as typed in."`
  with `fix="Correct the value, or replace it with a reference."`.

What it decides, beyond what the validator does today:
- An envelope is checked first, whatever else is refused about it. Today `value.literal_only`,
  `value.kind_not_allowed` and a top-level envelope at a whole-literal field return before the check.
- A malformed envelope (`ValueSyntaxError`) where `may_hold_marked(root, pointer)`: reported, `SENSITIVE_UNREADABLE`.
- A CEL expression that doesn't parse where `may_hold_marked(root, pointer)`: reported, `SENSITIVE_UNREADABLE`
  (`_cel_writes` answers False today).
- With `vars_root is UNREADABLE`, every assignment of a `flow.set_variables` step is reported at `/assignments/<name>`.
- A loop's `collect` keeps having no schema, so nothing to report.

- [ ] **Step 1: Write the failing tests** in `test_sensitive_writes.py`, built like `test_validate_sensitive.py`
  (`SEND = "testkit.ambiguous_send@1"`, whose `token` is marked), calling `validate` and asserting
  `("sensitive.literal", "/token") in diagnostics(g)` for each `token`:

```python
@pytest.mark.parametrize("token", [
    cel("'tok' +"),                                              # a formula that can't be read
    {"$value": {"kind": "literal", "value": "tok", "more": 1}},  # a malformed value
    {"$value": {"kind": "nope"}},
])
def test_a_value_that_cant_be_read_at_a_sensitive_position_is_reported(token): ...

def test_a_value_refused_for_its_kind_at_a_sensitive_position_is_still_reported(): ...
# a field that is both sensitive and literal-only (or kinds without "literal") in a test step type: an envelope
# literal there gives both `value.literal_only` (or `value.kind_not_allowed`) and `sensitive.literal`

def test_a_formula_that_cant_be_read_where_nothing_is_marked_is_not_reported(): ...
# ("sensitive.literal", ...) absent; `cel.invalid` present

def test_every_assignment_is_reported_when_the_variables_schema_cant_be_read():
    # node_writes(n, spec, UNREADABLE, None) for a set_variables step assigning a and b
    # -> fields == ["/assignments/a", "/assignments/b"]
```

  If no test step type has a sensitive literal-only field, add one to `tests/support/plugins/testkit`.

- [ ] **Step 2: Run them.** `uv run pytest tests/engine/graph/test_sensitive_writes.py -n auto -q`.
  Expected: FAIL (import error, then the listed cases).
- [ ] **Step 3: Implement `node_writes`** by moving `_cel_writes`, `_writes_sensitive` and `_sensitive_literals` and
  the static part of `_value_root` into the new module, with the four decisions above. `_Validator._check_literals`
  appends `node_writes(...)`; `_value` no longer reports `sensitive.literal` for a step's config (its other callers
  pass `root=None` and never did).
- [ ] **Step 4: Run** `uv run pytest tests/engine tests/core/workflows -n auto -q`.
  Expected: PASS, the 35 tests of `test_validate_sensitive.py` unchanged or changed only by order; replay goldens pass.
- [ ] **Step 5: Run** `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run lint-imports`.
  Expected: clean.

### Task 2: The check runs when the graph's structure stops validation

**Files:**
- Modify: `backend/src/dewpoint/engine/graph/sensitive_writes.py`, `backend/src/dewpoint/engine/graph/validate.py`
  (`analyze`, `validate`, `_Validator.__init__`)
- Test: `backend/tests/engine/graph/test_sensitive_writes.py`

**Interfaces:**
- Consumes: `node_writes`, `UNREADABLE` (task 1); `holds_mark` (below).
- Produces:

```python
def holds_mark(raw: Any) -> bool:
    """Whether raw JSON holds `x-sensitive: true` anywhere. Never raises, whatever it is given."""

def graph_writes(graph: Graph, ctx: ValidationContext, vars_usable: bool) -> list[Diagnostic]:
    """`node_writes` for every step of `graph.nodes` whose type the catalogue holds, in list order: no structure."""
```

- `analyze` calls `graph_writes` when `analyze_structure` returns no structure; `validate` returns those diagnostics
  after the structural ones. `Analysis` gains `writes: tuple[Diagnostic, ...] = ()`.
- The variables schema given to `node_writes`, in both paths: the schema's own root when it is usable; `UNREADABLE`
  when it isn't and `holds_mark(vars_schema)`; else a root with no properties (today's behaviour).

- [ ] **Step 1: Write the failing tests**, each asserting `("sensitive.literal", "/token") in diagnostics(g)` for a
  graph of the step `send` holding a typed `token`, plus:

```python
@pytest.mark.parametrize("broken", [
    "another step's key", "another step's id", "a cycle", "beside an unknown type",
    "an edge to a missing step", "an edge from an unknown port",
])
def test_a_typed_value_is_found_in_a_graph_whose_structure_is_broken(broken): ...

def test_two_steps_sharing_an_id_are_both_reported(): ...          # two diagnostics, one per step
def test_a_step_of_an_unknown_type_reports_nothing(): ...           # ruling 1
def test_an_unknown_workflows_input_reports_nothing(): ...          # ruling 1; `subflow.unknown` present
def test_an_assignment_is_reported_when_the_variables_schema_cant_be_read():
    # vars_schema = {"type": "object", "properties": {"k": {"type": "string", "x-sensitive": True, "pattern": "^a"}}}
    # a set_variables step assigning k = "tok" -> ("sensitive.literal", "/assignments/k"), sound and broken graph both
def test_an_unreadable_variables_schema_without_a_mark_reports_no_assignment(): ...
def test_a_sound_graph_gets_each_diagnostic_once(): ...             # no duplicate from the two paths
```

- [ ] **Step 2: Run them.** Expected: FAIL on every broken-structure case.
- [ ] **Step 3: Implement** `holds_mark`, `graph_writes` and the two call sites.
- [ ] **Step 4: Run** `uv run pytest tests/engine tests/core/workflows -n auto -q`. Expected: PASS.
- [ ] **Step 5: Run** the four lint commands of task 1. Expected: clean.

### Task 3: A settings schema that can't be read is scanned as raw JSON

**Files:**
- Modify: `backend/src/dewpoint/engine/graph/sensitive_writes.py`, `backend/src/dewpoint/engine/graph/validate.py`
  (`_settings`)
- Test: `backend/tests/engine/graph/test_sensitive_writes.py`

**Interfaces:**
- Produces:

```python
def unread_schema_writes(label: str, schema: Any) -> list[Diagnostic]:
    """For `input_schema` or `vars_schema` that has `settings.invalid_schema`, `settings.unresolvable_ref` or
    `settings.unsupported_keyword`: the literals it writes that a mark may cover, found without reading it as a
    schema. Never raises and never runs a regular expression."""
```

- A literal keyword (`default`, `enum`, `const`, `examples`) on a JSON object is reported when that object, one of
  its ancestors or one of its descendants holds `x-sensitive: true`, or when the schema holds both a mark and a
  `$ref` anywhere. The keys of `properties`, `patternProperties`, `$defs` and `dependentSchemas` are names, not
  keywords.
- Reported as `_sensitive_schema_literals` reports: `sensitive.default` at `/settings/<label><pointer>` for a
  `default`, `sensitive.literal` at `/settings/<label><pointer>/<keyword>` otherwise.
- `_settings` calls it for a schema it skips today, and keeps `_sensitive_schema_literals` for the others.

- [ ] **Step 1: Write the failing tests:**

```python
def secret(**kw): return {"type": "object", "properties": {"token": {"type": "string", "x-sensitive": True, **kw}}}

@pytest.mark.parametrize("schema,field", [
    (secret(default="tok", pattern="^a"), "/settings/input_schema/properties/token"),
    (secret(enum=["tok"], pattern="^a"), "/settings/input_schema/properties/token/enum"),
    (secret(default="tok", type="strin"), "/settings/input_schema/properties/token"),          # not a valid schema
    ({**secret(), "default": {"token": "tok"}, "patternProperties": {}}, "/settings/input_schema"),  # a descendant marked
    ({"properties": {"t": {"$ref": "#/$defs/gone", "default": "tok"}, "s": {"x-sensitive": True}}},
     "/settings/input_schema/properties/t"),                                                   # a mark and a $ref
])
def test_a_literal_in_a_schema_that_cant_be_read_is_reported(schema, field): ...

def test_a_property_named_default_beside_a_sensitive_field_is_not_reported():
    # {"properties": {"default": {"type": "string"}, "token": {"x-sensitive": True, "pattern": "^a"}}} -> none
def test_a_default_beside_a_sensitive_field_is_not_reported():
    # {"properties": {"n": {"default": 1}, "token": {"x-sensitive": True, "pattern": "^a"}}} -> none
def test_the_scan_takes_anything(): ...   # unread_schema_writes("input_schema", x) for x in (None, 1, [], [{}], "s")
```

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement** `unread_schema_writes` and its call in `_settings`.
- [ ] **Step 4: Run** `uv run pytest tests/engine tests/core/workflows -n auto -q`. Expected: PASS.
- [ ] **Step 5: Run** the four lint commands. Expected: clean.

### Task 4: `get_workflow` asks a route of its own, for a draft and for a version

**Files:**
- Modify: `backend/src/dewpoint/apps/api/routes/workflows.py`, `backend/src/dewpoint/apps/api/responses.py`,
  `backend/src/dewpoint/apps/api/mcp/workflows.py`,
  `frontend/src/api/openapi.json`, `frontend/src/api/schema.d.ts`, `docs/operations/agents.md`
- Test: `backend/tests/apps/api/test_workflow_sensitive_values.py` (new), `backend/tests/apps/api/mcp/test_workflows.py`,
  `backend/tests/apps/api/test_workflow_portable.py`

**Interfaces:**
- Consumes: the diagnostics of tasks 1 to 3, through `workflow_ops.check_draft` and `portable.sensitive_problems`.
- Produces: `GET /t/{tenant_id}/workflows/{workflow_id}/sensitive-values`, query `version_id: uuid | None`,
  permission `P.WORKFLOW_VIEW`, answering `SensitiveValuesOut`:

```python
class SensitiveValueOut(BaseModel):
    node: str | None      # the step's id; None for the settings
    field: str | None

class SensitiveValuesOut(BaseModel):
    draft_revision: int | None      # None when a version was asked
    fields: list[SensitiveValueOut]
```

  404 `not_found` for an unknown workflow or version; 422 `{"error": "invalid"}` when the graph can't be parsed
  (`checked.graph is None`): never an empty list for a graph that wasn't checked.
- `get_workflow` in `mcp/workflows.py`:
  - draft: up to `MAX_READS` times, ask the route, raise `sensitive_value` if `fields`, read the workflow, return it
    if its `draft_revision` equals the route's; then `draft_changing`. Any answer but 200 goes through `answer()`.
  - version: ask the route with `version_id`; on `fields`, `ToolError("sensitive_value", "This version holds a value
    typed into a field marked sensitive, so an agent can't read it.", {"fields": [...]})`; then read the version.
  - `fields` stay `[{"step": ..., "field": ...}]`. The export is no longer called.
- The tool's description loses the sentence beginning "Dewpoint can fully check only a draft"; nothing replaces it.
- `docs/operations/agents.md`: the paragraph on the limit is replaced by what stays true (ruling 1): a value written
  for a step type that isn't installed, or for a workflow that doesn't exist or has no published version, can't be
  known to be sensitive.

- [ ] **Step 1: Write the failing route tests** in `test_workflow_sensitive_values.py`: a clean draft
  (`fields == []`, its `draft_revision`); a typed `token` (`[{"node": <id>, "field": "/token"}]`, the value absent
  from the response text); a settings default (`node is None`); a published version by `version_id`
  (`draft_revision is None`); an unknown version (404); another tenant's workflow (404); a viewer may call it, a
  person without `workflow.view` may not (403).
- [ ] **Step 2: Run them.** Expected: FAIL with 404 for the route.
- [ ] **Step 3: Implement the route** beside `export`.
- [ ] **Step 4: Change the MCP tests.** In `tests/apps/api/mcp/test_workflows.py`:
  - remove both `xfail` markers; drop "an unknown workflow's input" from the parametrised list and add
    `test_a_value_written_for_an_unknown_workflow_is_read` asserting the draft is returned (ruling 1);
  - add to the list: an edge to a missing step; a value refused for its kind; an assignment under an unreadable
    variables schema;
  - `test_a_draft_export_refuses_for_another_reason_is_still_read` becomes a test that the export is never called;
  - `test_a_draft_that_cant_be_checked_is_not_handed_over` answers from the new route instead of the export;
  - new: `test_a_version_holding_a_sensitive_value_is_never_handed_to_an_agent` (a version row written directly with
    a typed value, as no publish allows one) and `test_a_draft_changed_between_check_and_read_is_checked_again`
    (the route's answer recorded at revision n, a save in between, the tool returns revision n+1 after a second check).
- [ ] **Step 5: Run** `uv run pytest tests/apps/api/mcp -n auto -q`. Expected: FAIL on the new and un-xfailed cases
  that depend on the tool.
- [ ] **Step 6: Implement** the `get_workflow` change, its description, and delete `_sensitive_fields`.
- [ ] **Step 7: Add export tests** to `test_workflow_portable.py`: the export answers 422 `not_portable` with a
  `sensitive_literal` problem for a typed value beside a duplicate key, and for a formula that can't be read.
- [ ] **Step 8: Regenerate the API document.** From `backend/`:
  `uv run dewpoint api openapi > ../frontend/src/api/openapi.json`, then from `frontend/`:
  `npx pnpm@12.6.0 gen:api` and `npx pnpm@12.6.0 check:api`. Expected: the only change is the new route and its two
  models.
- [ ] **Step 9: Update `docs/operations/agents.md`** as above.
- [ ] **Step 10: Run** `uv run pytest tests/apps/api tests/engine tests/core tests/probes -n auto -q`, the four lint
  commands, and `uv run dewpoint api openapi | diff -u ../frontend/src/api/openapi.json -`.
  Expected: PASS, no xfail left in `tests/apps/api/mcp`, an empty diff.

## Not in this plan

- Auditing an agent's draft save, and the browser's wording when an export is refused for a settings default: both
  await the owner's ruling.
- The 30 s recovery of a Temporal-cancelled start.
- Falling back to a child workflow's draft schema when it has no published version (ruling 1).

## As built

Reviews during the build changed these points of the plan:

- **Messages never quote what was typed.** At a place the check reports, every other diagnostic whose message can
  quote input gets a fixed message, and its field is cut to the reported place.
- **A child workflow's id is read through a literal value too.** When the id can't be read, or no workflow is chosen,
  anything written under `input` other than plain references is reported at `/input`.
- **A variable marked outside `properties`** (through `allOf`, or at the schema's root) is found when assigned.
- **A sensitive mark the engine doesn't read is refused** (`settings.unsupported_keyword`): under `if`, `then`,
  `else`, `not`, `contains`, `contentSchema`, `dependentSchemas`, `unevaluatedItems`, `unevaluatedProperties`, the
  draft-07 names `dependencies`, `definitions`, `additionalItems`, or nested deeper than the reader goes.
- **Task 3's rule is replaced.** An unreadable schema that holds a mark has every `default`, `enum`, `const` and
  `examples` reported, with a message of its own. A readable schema is scanned by position: a literal is reported
  where the run-time reader treats its position as marked, wherever in the schema the mark is written. The old
  recursive walk is removed.
- **`get_workflow` lists at most 50 places**, with a count of the others. The export refuses a draft that can't be
  parsed.
