# An Agent's Draft Save Is Audited: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every draft an agent saves leaves an audit entry that names the person, the agent, the workflow and the
revision it made.

**Architecture:** The route `PUT /t/{tenant_id}/workflows/{workflow_id}/draft` writes one audit entry after the
compare-and-swap, in the same transaction, when the caller is an OAuth grant (`ctx.principal.kind == "oauth"`). The
database function `audit_append` already adds `via` (grant and client) to every entry an agent's transaction writes.
A person's save in the editor writes no entry, as today.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy async, PostgreSQL, pytest.

**Spec:** none; this closes the open item "an agent's draft save is unaudited" left by
`docs/superpowers/plans/2026-12-24-mcp-oauth-2-tools.md`. Rulings made without a spec are listed below for the owner.

## Global Constraints

- No audit entry carries a value: the entry never holds the draft or any part of it. A place is named by id only.
- `core/audit/service.py` refuses a details key matching `password|secret|token|code|credential`; the keys used here
  are `draft_revision` and `graph_hash`.
- The entry commits with the save or not at all (same session, no second transaction).
- No migration, no API change (the OpenAPI document stays byte for byte), no frontend change: the audit page shows
  any action and its details as text.
- `ENGINE_ABI` stays 12; nothing in `engine/` changes.
- New source files start with `# SPDX-License-Identifier: Apache-2.0`. Commits are signed off (`git commit -s`).
- Branch: `fix/agent-draft-audit`, from `main` at `6001d290` (rename the local `work/after-170`).

## Decisions in this plan (for the owner)

1. **Only an agent's save is audited.** The editor saves after each edit, so a person's session would write hundreds
   of entries into a log that is never trimmed and whose writers take turns per tenant. An agent's save is one
   deliberate tool call. What is lost: the log does not show which person last changed a draft in the editor
   (`updated_at` shows when; publish names who published).
2. **The action is `workflow.draft.save`**, target the workflow, details `{"draft_revision": <new>, "graph_hash":
   <hash or null>}`. The hash is the one a publish records, so an auditor can tell whether the published version is
   the draft an agent saved. The draft itself is not kept: an earlier revision cannot be read back from the log.
3. **A refused save writes no entry** (stale revision, bad format, no permission): nothing changed.

## Review Focus

- A save that conflicts (409) leaves no entry, including when the same agent retries and succeeds: exactly one entry.
- A person's browser save leaves no entry, also when the same person has an agent connected.
- The entry of a draft that holds a value typed into a sensitive field carries no part of that value.
- The audit entry and the draft commit together: a failure writing the entry leaves the draft at its old revision.
- The answer of the save (`draft_revision`, `graph_hash`, `unpublished_changes`) is unchanged for agent and person.

---

### Task 1: The route writes the entry

**Files:**
- Modify: `backend/src/dewpoint/apps/api/routes/workflows.py` (`put_draft`, about line 199)
- Modify: `backend/src/dewpoint/core/workflows/service.py` (new `record_draft_save`)
- Test: `backend/tests/apps/api/mcp/test_workflows.py`

**Interfaces:**
- Produces: `async def record_draft_save(s: AsyncSession, ctx: TenantContext, wf: Workflow, *, revision: int,
  graph_hash: str | None) -> None` in `core/workflows/service.py`: one `record(...)` with action
  `workflow.draft.save`, `target_type="workflow"`, `target_id=str(wf.id)`, `actor_id=ctx.user.id`,
  `details={"draft_revision": revision, "graph_hash": graph_hash}`.
- Consumes: `ctx.principal.kind` (`"session"` or `"oauth"`), `workflow_summary.hash_now(draft)` already computed in
  `put_draft` as `saved`.

- [ ] **Step 1: Write the failing tests** in `tests/apps/api/mcp/test_workflows.py`, with the file's helpers
  (`created`, `saved`, `call`, `member_client`, `only_grant`). A local helper `_entries(admin, tenant, workflow_id)`
  returns the audit entries whose `target_id` is the workflow, oldest first.

```python
async def test_an_agents_draft_save_is_audited_with_its_revision_and_hash(...):
    workflow = await created(served, token)
    answer = await saved(served, token, workflow["id"], 1, GRAPH)
    create, save = await _entries(admin, person.tenant, workflow["id"])
    assert (create["action"], save["action"]) == ("workflow.create", "workflow.draft.save")
    assert save["actor_id"] == str(person.user.id)  # as the file's other tests name the person
    assert {k: v for k, v in save["details"].items() if k != "via"} == {
        "draft_revision": 2, "graph_hash": answer["graph_hash"]}
    assert save["details"]["via"]["grant_id"] == str((await only_grant(owner_sessionmaker)).id)

async def test_a_refused_draft_save_is_not_audited(...):
    # stale revision, then a draft that is not a graph: {"nodes": "x"}
    failed, _ = await call(served, token, "save_draft", workflow_id=workflow["id"], revision=7, draft=EMPTY)
    failed2, _ = await call(served, token, "save_draft", workflow_id=workflow["id"], revision=1, draft={"nodes": "x"})
    assert (failed, failed2) == (True, True)
    assert [e["action"] for e in await _entries(...)] == ["workflow.create"]
    await saved(served, token, workflow["id"], 1, GRAPH)  # the retry that succeeds
    assert [e["action"] for e in await _entries(...)] == ["workflow.create", "workflow.draft.save"]

async def test_a_persons_draft_save_is_not_audited(...):
    # an editor's browser session (member_client(..., "editor")) creates and PUTs a draft with If-Match "1",
    # while the same tenant has an agent connected (token = await signed_in())
    assert [e["action"] for e in await _entries(...)] == ["workflow.create"]

async def test_the_entry_of_a_draft_with_a_sensitive_value_holds_no_part_of_it(...):
    value = "v" + uuid.uuid4().hex  # made at run time
    await saved(served, token, workflow["id"], 1, leaking(value))
    *_, save = await _entries(...)
    assert value not in json.dumps(save)
```

  Update `test_an_agents_change_is_audited_with_via`: it saves a draft and expects one entry; it now takes the first
  of two, and its comment "a saved draft writes no entry, whoever saves it" becomes "a person's save writes none".

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/apps/api/mcp/test_workflows.py -n 4 -q -k "audited or holds_no_part"`
Expected: the first and second fail (one entry where two are expected), `test_an_agents_change_is_audited_with_via`
still passes until it is updated; the third and fourth pass already and stay as guards (say so in the ledger).

- [ ] **Step 3: Implement** `record_draft_save` in the service and call it in `put_draft` after
  `locked_active_version` and `hash_now`, only when `ctx.principal.kind == "oauth"`. `save_draft` itself is unchanged.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/apps/api/mcp tests/apps/api/test_workflows.py -n auto -q`
Expected: all pass. A test elsewhere that counts a tenant's audit entries after an agent's save is updated to expect
the new entry, never loosened to ignore it.

- [ ] **Step 5: The entry and the draft commit together**

```python
async def test_a_save_whose_entry_cannot_be_written_changes_nothing(..., monkeypatch):
    # service.record_draft_save raises RuntimeError
    ... save_draft tool call fails; get_workflow answers draft_revision 1 and the first draft
```

Run: `uv run pytest tests/apps/api/mcp/test_workflows.py -n 4 -q -k cannot_be_written`
Expected: PASS (the session rolls back); if it fails, the route commits too early and that is the finding.

- [ ] **Step 6: Commit** (only on the owner's go)

### Task 2: The runbook and the agent's instructions

**Files:**
- Modify: `docs/operations/agents.md` ("What is recorded")

- [ ] **Step 1:** Replace "Saving a draft writes none, whoever saves it, an agent or a person in the editor." with:
  "An agent's draft save writes `workflow.draft.save` with the new revision and the draft's hash, never the draft. A
  person's save in the editor writes none." Add `saving a draft` nowhere in the MCP `INSTRUCTIONS` (the limit is
  7,000 characters and it stands at 6,998).
- [ ] **Step 2:** Run `uv run pytest tests/apps/api/mcp -n auto -q` and the
  checks before a push: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src`,
  `uv run lint-imports`, `uv run pytest tests/probes -n auto -q`,
  `uv run dewpoint api openapi | diff -u ../frontend/src/api/openapi.json -` (expected: no output).
- [ ] **Step 3: Commit** (only on the owner's go)

---

## As built (2026-12-29)

Built inline as planned: `record_draft_save` in `core/workflows/service.py`, called by `put_draft` for an OAuth
principal; five tests in `tests/apps/api/mcp/test_workflows.py`; the runbook's "What is recorded". No migration, no
API change. One whole-branch review: no Critical or Important finding. It confirmed by reading that `put_draft` is
the only writer of a draft besides creation (audited as `workflow.create`), that only the MCP endpoint makes an OAuth
principal reach a route, and that no writer takes the workflow row and the audit lock in the other order.

## Deferred minors

- An agent has no rate limit, so a looping agent writes one entry per save into a log that is never trimmed, each
  taking the tenant's audit lock while it holds the workflow's row.
- The entry's hash covers the whole graph, a typed sensitive value included, and outlives the draft. It is the hash
  a publish already records and the save already answers.
- The test of a person's save uses another member of the tenant, not the person whose agent is connected.
