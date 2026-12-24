# MCP server, part 1: OAuth sign-in, Connected apps, and `/mcp` with one tool — implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** a real MCP client (Claude Code) pointed at `<origin>/mcp` signs in through Dewpoint's consent screen and
calls one tool, `whoami`, as the person who approved it; that person sees and ends the connection in Settings.

**Architecture:** the request path gains a `Principal`, so a request can act through an OAuth grant instead of a
browser session. Dewpoint is its own OAuth 2.1 authorization server (consent in the single-page app, opaque tokens
in the database, clients identified by a Client ID Metadata Document). `/mcp` resolves the bearer token, then calls
the existing API routes in-process with the principal held in a context variable. Part 2 (another plan) adds the
tools.

**Tech stack:** Python 3.12, FastAPI, SQLAlchemy, PostgreSQL, `mcp` 2.x (new dependency), httpx; React 19, TanStack
Router and Query, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-23-mcp-oauth-design.md` (§ numbers below are its sections)

## Global constraints

- Sign off every commit (`git commit -s`); a commit needs the owner's go: without it, leave the work in the tree
  and the lead snapshots it. New source files start with the SPDX header.
- The database changes only through the baseline: SQL in a file, then regenerate `backend/migrations/baseline.sql`
  from a scratch database (the lead's `regen_baseline.sh`). No new revision, no hand-edited dump.
  `backend/tests/core/test_baseline.py` and `test_model_schema.py` must pass.
- `ENGINE_ABI` stays 11. No background process is added.
- Scopes, exactly: `read` = `tenant.view`, `workflow.view`, `run.view`, `connection.view`, `member.view`; `draft` =
  `workflow.edit`, `connection.use`; `run` = `run.start`, `run.cancel`. `read` is part of every grant. No scope
  carries any other permission.
- Values: authorization code 60 s, used once; access token `dwpoa_` + `secrets.token_urlsafe(32)`, one hour;
  refresh token `dwpor_` + `secrets.token_urlsafe(32)`, rotated on each use, 30 days idle; a grant ends 365 days
  after its consent. Each stored as its SHA-256 digest only.
- `resource` is `<DEWPOINT_PUBLIC_ORIGIN>/mcp`; the issuer is `<DEWPOINT_PUBLIC_ORIGIN>`.
- `core/audit/service.record` refuses a details KEY containing `password`, `secret`, `token`, `code` or
  `credential`: audit keys here are `client`, `client_id`, `scopes`, `reason`, `grant_id`.
- No code, verifier, token or `Authorization` header is ever logged, stored in clear, or put in an error.
- Import rules (`uv run lint-imports`): `core` imports no `apps`; within `core` only `core.http` imports FastAPI.
- A new dependency factory used as a default argument is added to ruff's `extend-immutable-calls` in
  `backend/pyproject.toml`.
- A new or changed API route: add its router to `ROUTERS` in `apps/api/openapi.py`, then
  `cd backend && uv run dewpoint api openapi > ../frontend/src/api/openapi.json` and
  `cd frontend && npx pnpm@12.6.0 gen:api`. The OpenAPI diff must be empty before a push.
- Frontend: commands from `frontend/` as `npx pnpm@12.6.0 <script>`; UI follows
  `docs/superpowers/plans/2026-10-05-editor-ui-4-outline.md` sections 3 and 6; components from
  `frontend/src/components`; tokens only.
- Tests make their codes and tokens at run time (nothing secret-shaped in a fixture: CI scans for it).
- Backend tests: `uv run pytest -n auto <paths> -q -p no:cacheprovider`; never `tests/apps/cel_evaluator` with `-n`.

## Review focus

Each line names where its test lives.

1. A grant created while its person is being removed, or while the tenant's passkey rule is being turned on,
   survives: tests that hold one transaction open across the other, in both orders (Task 3).
2. An agent's principal reaching a session-only route in-process (sign-in, MFA, the consent and grant routes,
   platform administration, the caller's tenant list): a route-walk test over the OpenAPI document (Task 1, extended
   in Task 5).
3. A client document used against Dewpoint itself: one that redirects, exceeds the size cap, resolves to a private
   or loopback address, names another `client_id`, or lists a redirect URI Dewpoint would refuse (Task 4).
4. The consent's address round trip: a `return` address pointing off-origin, or carried through sign-in, MFA and
   enrolment, sends the person anywhere but back to the consent (Task 7).
5. A token, code or verifier in a log line, an audit entry or an error body: a test plants known values through a
   succeeding flow, a refused one and a raising handler, and searches captured logs and the audit log (Task 5).

---

### Task 1: the principal

**Files:**
- Modify: `backend/src/dewpoint/core/authz/permissions.py`, `core/http.py`, `core/db.py`,
  `apps/api/middleware.py`, `apps/api/routes/{simulations,webhooks,node_types,connections}.py`,
  `backend/pyproject.toml` (ruff list), the four tests that build `TenantContext(session=None)`
  (`tests/probes/csv_container.py`, `tests/apps/test_draft_snapshots.py`, `tests/apps/test_workflow_ops.py`,
  `tests/apps/api/test_run_requests_api.py`)
- Test: new `backend/tests/core/test_principal.py`, new `backend/tests/apps/api/test_agent_principal.py`,
  `backend/tests/core/authz/test_permissions.py`

**Interfaces — produces:**
- `permissions.SCOPES: dict[str, frozenset[P]]` (the three above, in the order read, draft, run);
  `permissions.scope_permissions(scopes: Iterable[str]) -> frozenset[P]`;
  `permissions.scopes_for(permission: P) -> list[str]` (empty when no scope carries it).
- `core.http.Principal` (frozen dataclass): `user: User`, `kind: Literal["session", "oauth"]`,
  `session: AuthSession | None = None`, `grant_id: uuid.UUID | None = None`, `tenant_id: uuid.UUID | None = None`,
  `scopes: tuple[str, ...] = ()`, `client: str = ""`.
- `core.http.agent_principal: ContextVar[Principal | None]` (default None). Only the MCP layer sets it (Task 6).
- `TenantContext`: `tenant_id`, `user`, `role`, `principal: Principal`, `permissions: frozenset[P]` (the field
  `session` is removed).
- `core.http.signed_in`: dependency returning the `Principal` of an active session or of `agent_principal`; used by
  the three catalogue reads instead of `active_session`.
- `core.db.agent_scope(session, grant_id: uuid.UUID, client: str) -> None`: sets the transaction settings
  `app.oauth_grant_id` and `app.oauth_client` (Task 2's `audit_append` reads them). `require` calls it for an agent.

- [ ] **Step 1: failing tests.**
  - `test_permissions.py`: `SCOPES` equals the table above exactly; `scopes_for(P.WORKFLOW_PUBLISH) == []`;
    `scopes_for(P.RUN_START) == ["run"]`.
  - `test_agent_principal.py` (set `agent_principal` directly around a request to the test app; a helper
    `as_agent(user, tenant_id, scopes)` context manager lives in `tests/apps/api/helpers.py`):
    - a `read` agent lists workflows of its tenant (200); another tenant's path is 404 `not_found`;
    - a `read` agent saving a draft is 403 `{"error": "forbidden", "reason": "scope", "scopes": ["draft"]}`;
    - a `read`+`draft`+`run` agent publishing is 403 with `"reason": "not_for_agents"`; the same for
      `POST …/connections` and a schedule change;
    - an agent whose person is a viewer, holding `draft`, is 403 `forbidden` without `reason` (the role refuses);
    - an agent whose person was removed from the tenant is 404;
    - the tenant's `require_passkey` doesn't refuse an agent;
    - the three catalogue reads answer an agent;
    - a `draft`+`run` agent running a writing step live is 403 `not_for_agents` (the inline `workflow.publish`
      read), and a `read` agent's dead webhook events list comes without the admin-only rows;
    - **route walk (Review focus 2):** for every route in `schema()`, an agent with all three scopes gets 401 on
      each route listed in a `SESSION_ONLY` set in the test, and the set equals the routes outside
      `/api/v1/t/{tenant_id}/…` minus the three catalogue reads; a new route outside the table fails the test;
    - **scope table:** a table in the test gives, for every tenant route, the scopes it needs or `not_for_agents`;
      each of the four possible grants (`read`; `read draft`; `read run`; all three) is tried on every route and
      the refusal (`scope` with exactly the missing scopes, or `not_for_agents`) or its absence matches the table;
    - a request from the network with `Authorization: Bearer dwpoa_x` to any `/api/` path is 401
      `unauthenticated`, with and without a valid session cookie; `Authorization: Basic …` with a session works.
  - `test_principal.py`: no file under `backend/src` other than `core/http.py` and `core/tenancy/service.py`
    contains `ROLE_PERMISSIONS[`.
- [ ] **Step 2:** run the three files. Expected: the new tests fail (names missing).
- [ ] **Step 3:** implement. `require` for an agent follows §6's five steps in order; `current_session` raises 401
  `unauthenticated` when `agent_principal` is set (that is what makes every session-only route refuse an agent);
  the four inline reads use `ctx.permissions`; `ClientHeaderMiddleware` lets an unsafe `/api/` request through
  without the client header when `agent_principal` is set, and a new check in the same middleware answers 401 to a
  network `/api/` request whose `Authorization` starts with `Bearer dwpoa_`.
- [ ] **Step 4:** `uv run pytest -n auto tests/core tests/apps/api -q -p no:cacheprovider`, `uv run mypy src`,
  `uv run lint-imports`, `uv run ruff check src tests`. Expected: pass; every existing session test unchanged.
- [ ] **Step 5:** commit `feat(auth): a request can act through a grant's principal, limited to its scopes`.

### Task 2: grants, codes, tokens, and the record

**Files:**
- Create: `backend/src/dewpoint/core/models/oauth.py`, `backend/src/dewpoint/core/auth/oauth.py`
- Modify: `backend/migrations/baseline.sql` (regenerated), `core/models/__init__.py`, `core/models/requests.py`,
  `apps/admission.py` (the request row and its audit entry), `core/runs/service.py` and
  `apps/api/responses.py` (`RunItemOut` and the run detail gain `started_with: str | None`),
  `core/retention/sweep.py` (+ its `Swept` field and the `retention_sweep_tenants` column)
- Test: new `backend/tests/core/auth/test_oauth.py`, `backend/tests/core/audit/` (the file that tests
  `audit_append`), `backend/tests/apps/test_admission.py`, `backend/tests/core/retention/`

**Interfaces — consumes:** `Principal`, `agent_scope`, `SCOPES` (Task 1).

**Interfaces — produces** (`core/auth/oauth.py`; every function takes the `AsyncSession` first):
- Tables: `oauth_grants` (tenant rows under RLS for `dewpoint_api` and `dewpoint_engine`: `id`, `tenant_id`,
  `user_id`, `client_id` text, `client_name`, `client_host`, `redirect_host`, `scopes` text[], `created_at`,
  `last_used_at`, `expires_at`, `ended_at`, `ended_by`, `end_reason`); `oauth_codes` and `oauth_tokens` (no RLS,
  as `sessions`: looked up by digest before any tenant is known; each row carries `grant_id`, `tenant_id`,
  `user_id`, `digest` unique, `expires_at`; a token row a `kind` of `access` or `refresh`; a code row
  `client_id`, `redirect_uri`, `challenge`). `run_requests.oauth_grant_id uuid NULL` and
  `run_requests.oauth_client text NULL`.
- `REASONS = ("disconnected", "member_removed", "password_set", "passkey_required", "refresh_reuse",
  "code_reuse", "expired")`.
- `async def create_grant(s, *, tenant_id, user: User, session: AuthSession, client: Client, redirect_uri: str,
  scopes: Sequence[str], challenge: str, settings) -> str` — returns the authorization code. Takes the tenant's
  row `FOR SHARE`, then `person_lock(s, user.id)`; under them re-reads the membership, that the session isn't
  revoked, and the passkey rule; raises `NotAMemberError`, `StepUpRequiredError`. Writes `oauth.grant.create`.
- `async def redeem_code(s, *, code, verifier, client_id, redirect_uri, resource, settings) -> Tokens` and
  `async def refresh(s, *, refresh_token, client_id, settings) -> Tokens`, with
  `Tokens(access: str, refresh: str, expires_in: int, scopes: tuple[str, ...])`. Both raise `InvalidGrantError`
  for every refusal; a code or an ended refresh token presented again ends the grant first.
- `async def resolve(s, access_token: str) -> Principal | None` — the grant's principal, or None for an unknown,
  expired or ended one or an inactive person; touches `last_used_at` at most once a minute.
- `async def end_grant(s, grant_id, *, by: uuid.UUID | None, reason: str) -> bool` — once only; deletes the
  grant's codes and tokens; writes `oauth.grant.revoke`; False when it had already ended.
- `async def end_grants_of(s, *, tenant_id, user_id=None, by, reason) -> int` (Task 3 uses it).
- `async def person_lock(s, user_id) -> None` — `pg_advisory_xact_lock(hashtextextended('dewpoint:oauth:' || id, 0))`.
- `async def grants(s, tenant_id, *, user_id: uuid.UUID | None) -> list[OAuthGrant]` — live ones, newest first.
- `Client` is Task 4's dataclass; until then the tests build one by hand: `Client(id: str, name: str, host: str,
  redirect_uris: tuple[str, ...])`. Define it here, in `core/auth/oauth.py`.

- [ ] **Step 1: failing tests** (`test_oauth.py`, database tests in the style of `tests/core/auth/`):
  - the round trip: `create_grant` → `redeem_code` → `resolve` gives a principal with the grant's tenant, scopes
    and client; `refresh` returns new values and the old refresh token no longer works;
  - `redeem_code` refuses: a wrong verifier (S256 of the verifier ≠ challenge), another `client_id`, another
    `redirect_uri`, a `resource` other than `<origin>/mcp`, a code older than 60 s;
  - a code redeemed twice: the second raises and the grant has ended with reason `code_reuse` (and the ending is
    still there after the caller's transaction rolls back: commit first, as `apps/api/routes/auth.py:77` does);
  - an ended refresh token presented again ends the grant with `refresh_reuse`; a refresh token unused for 30
    days and a grant 365 days old are refused and the grant ends with `expired`;
  - an access token one hour old resolves to None; `resolve` of a garbage value, and of a `dwpor_` value, is None;
  - nothing stored equals a returned value: for each table, no column holds the code or a token in clear;
  - `end_grant` twice returns True then False and leaves one audit entry;
  - `scopes` always contains `read`, whatever was asked;
  - `redeem_code` and `refresh` delete the expired code and token rows of the grant they touch, and
    `purge_expired(s, limit=500)` deletes expired codes and tokens of any grant (the token route calls it, as the
    passkey routes purge their challenges);
  - **the record:** with `agent_scope` set, an entry written by `audit.record` has
    `details.via == {"kind": "oauth", "grant_id": "…", "client": "…"}` and `dewpoint audit verify` passes; without
    it no `via` key appears; `oauth.grant.create` / `.revoke` details hold `client`, `client_id`, `scopes`,
    `reason` and no value of a code or token;
  - admission: a request admitted while `agent_principal` is set stores `oauth_grant_id` and `oauth_client`; the
    runs list and run detail return `started_with` equal to the client's name; a schedule's run has none;
  - retention: an ended grant older than 90 days is deleted by the sweep, a newer one and a live one are not.
- [ ] **Step 2:** run them. Expected: fail (module and tables missing).
- [ ] **Step 3:** SQL change file (tables, policies, grants: `dewpoint_api` SELECT/INSERT/UPDATE/DELETE on the
  three; `dewpoint_engine` SELECT/DELETE on `oauth_grants` for the sweep; the two `run_requests` columns with the
  column grant the API needs; `audit_append` re-created to add `via` from `current_setting('app.oauth_grant_id',
  true)` when it is non-empty; the `retention_sweep_tenants` column). Regenerate the baseline. Models, service.
- [ ] **Step 4:** `uv run pytest -n auto tests/core tests/apps/test_admission.py tests/apps/api -q
  -p no:cacheprovider`; mypy; lint-imports. Expected: pass.
- [ ] **Step 5:** commit `feat(auth): OAuth grants with codes and rotating tokens, named in the audit log`.

### Task 3: grants ended by something else

**Files:**
- Modify: `backend/src/dewpoint/core/tenancy/service.py` (`remove_member`; a new
  `set_require_passkey(s, tenant_id, value, actor_id)` that the route calls),
  `apps/api/routes/tenants.py` (`patch_tenant` uses it), `core/auth/users.py` (`set_password`),
  `apps/cli/main.py` (`_reset_password`), `apps/api/routes/admin_users.py`
- Test: new `backend/tests/core/auth/test_oauth_ended.py`, `backend/tests/apps/api/test_members_api.py`,
  `test_tenants_api.py`, `test_admin_users_api.py` (the existing files for those routes)

**Interfaces — consumes:** `end_grants_of`, `person_lock`, `create_grant` (Task 2).

- [ ] **Step 1: failing tests:**
  - removing a member ends that person's grants in that tenant (reason `member_removed`), not their grants in
    another tenant, and not other members'; adding them back revives nothing;
  - an administrator setting a password, and the CLI's `admin reset-password`, end all the person's grants in
    every tenant (reason `password_set`), each with its audit entry in its own tenant's chain; a person changing
    their own password ends none;
  - turning `require_passkey` on ends every grant in the tenant (`passkey_required`); turning it off, or saving
    it unchanged, ends none;
  - **races (Review focus 1),** each with two connections, one transaction held open across the other, both
    orders: `create_grant` against `remove_member`; against the admin `set_password`; against
    `set_require_passkey(True)` for a person with no grant yet. After both commit, no live grant exists, or
    `create_grant` raised.
- [ ] **Step 2:** run. Expected: fail.
- [ ] **Step 3:** implement with one lock order everywhere: the tenant's row (shared in `create_grant`, exclusive
  in a removal and in the passkey change), then `person_lock` (for the passkey case, each grant holder's in id
  order). `set_password` visits the person's tenants in id order, setting `tenant_scope` for each before ending
  and auditing; the route and the CLI restore the scope they need afterwards.
- [ ] **Step 4:** `uv run pytest -n auto tests/core tests/apps/api tests/apps/cli -q -p no:cacheprovider`.
  Expected: pass.
- [ ] **Step 5:** commit `feat(auth): a removed member, a set password and the passkey rule end grants`.

### Task 4: client documents

**Files:**
- Create: `backend/src/dewpoint/core/auth/oauth_clients.py`
- Test: new `backend/tests/core/auth/test_oauth_clients.py` (a local HTTP server, as the egress tests use)

**Interfaces — produces:**
- `async def load_client(guard: Guard, client_id: str, *, now=None) -> Client` — raises `InvalidClientError(reason)`
  with `reason` in `("not_https", "no_path", "unreachable", "too_large", "not_json", "id_mismatch", "no_name",
  "no_redirect_uris", "bad_redirect_uri")`.
- `def redirect_allowed(client: Client, redirect_uri: str) -> bool` — exact match, except that for the hosts
  `localhost`, `127.0.0.1` and `[::1]` with scheme `http` the port is ignored (path, host and scheme still match).
- `def api_guard() -> Guard` — `Guard(resolver=SystemResolver(), allowlist=<a source returning ()>)`: public
  addresses only, whatever any tenant allows. `load_client` calls `GuardedHttp(guard, uuid.UUID(int=0),
  limits=HttpLimits(connect_s=5, read_s=5, total_s=5, max_response_bytes=65536))`, `follow_same_origin=0`.
- An in-process cache keyed by `client_id`: kept for the response's `Cache-Control: max-age`, 24 hours at most,
  5 minutes when the header gives none; 256 entries at most.

- [ ] **Step 1: failing tests:** a valid document (the shape of Claude Code's: `client_id`, `client_name`,
  `redirect_uris: ["http://localhost/callback", "http://127.0.0.1/callback"]`, `token_endpoint_auth_method:
  "none"`) loads; `redirect_allowed` accepts `http://localhost:53124/callback` and `http://127.0.0.1:9/callback`,
  refuses `http://localhost:53124/other`, `https://localhost/callback`, `http://evil.example/callback`; a
  document listing `someapp://cb` or `http://example.com/cb` raises `bad_redirect_uri`; **Review focus 3:** a
  `client_id` that is `http://`, has no path, answers a redirect, answers more than 64 KiB, isn't JSON, names
  another `client_id`, or resolves to a loopback or private address each raise their reason and nothing of the
  answer is kept; a second load within `max-age` makes no request.
- [ ] **Step 2:** run. Expected: fail.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** `uv run pytest -n auto tests/core/auth tests/core/egress -q -p no:cacheprovider`; lint-imports.
- [ ] **Step 5:** commit `feat(auth): an OAuth client is read from its metadata document, through the egress guard`.

### Task 5: the HTTP surface of the authorization server

**Files:**
- Create: `backend/src/dewpoint/apps/api/routes/oauth.py` (two routers: the public one, not in the API schema;
  the session-only JSON one, in `ROUTERS`)
- Modify: `apps/api/openapi.py`, `apps/api/main.py` (state: the API's guard), `apps/api/responses.py`,
  `frontend/src/api/openapi.json`, `frontend/src/api/schema.d.ts`
- Test: new `backend/tests/apps/api/test_oauth_api.py`, `test_agent_principal.py` (the route walk's table)

**Interfaces — consumes:** Tasks 1 to 4.

**Interfaces — produces:**
- `GET /.well-known/oauth-protected-resource/mcp` and `GET /.well-known/oauth-protected-resource`: `{"resource":
  "<origin>/mcp", "authorization_servers": ["<origin>"], "scopes_supported": ["read", "draft", "run"],
  "bearer_methods_supported": ["header"]}`.
- `GET /.well-known/oauth-authorization-server`: the metadata of §7.1, exactly.
- `POST /oauth/token`: `application/x-www-form-urlencoded`, parsed with `urllib.parse.parse_qs` from the raw body
  (no new dependency); answers `{"access_token", "token_type": "Bearer", "expires_in": 3600, "refresh_token",
  "scope": "read draft"}`; refusals are 400 `{"error": "invalid_grant" | "invalid_request" |
  "unsupported_grant_type"}`. Reads no cookie.
- `POST /api/v1/oauth/authorize/check` (session only), body `AuthorizeIn`: `client_id`, `redirect_uri`,
  `response_type`, `code_challenge`, `code_challenge_method`, `resource`, `scope: str | None`, `state: str |
  None`. Answers 200 `AuthorizeCheckOut`: either `{"redirect": "<redirect_uri>?error=…&state=…&iss=…"}` (a request
  error that may go back to the client: `unsupported_response_type`, `invalid_request` for a missing or non-S256
  challenge, `invalid_target` for another resource, `invalid_scope`) or `{"client": {"name", "host"},
  "redirect_host", "loopback": bool, "scopes": [...], "tenants": [{"id", "name", "role", "scopes": [...]}],
  "second_factor": bool}`. A client or redirect failure is 400 `{"error": "invalid_client", "reason": …}` or
  `{"error": "invalid_redirect_uri"}` and never a redirect.
- `POST /api/v1/oauth/authorize` (session only), body `AuthorizeIn` + `tenant_id`, `scopes: list[str]`,
  `decision: "allow" | "deny"`. Answers `{"redirect": …}` with `code`, `state`, `iss`, or with
  `error=access_denied`. Allow re-runs every check of `check`, then `ensure_fresh_reauth` (403
  `reauth_required`), then 403 `second_factor_required` when the person has neither a confirmed TOTP nor a
  passkey, then `create_grant` (403 `step_up_required`, 404 for a tenant they aren't in). Scopes granted =
  asked ∩ chosen ∩ what the role can use, plus `read`.
- `GET /api/v1/t/{tenant_id}/oauth-grants?all=bool` (session only; `tenant.view`; `all` needs `member.manage`,
  403 otherwise) → `list[OAuthGrantOut]`: `id`, `client`, `client_host`, `scopes`, `created_at`,
  `last_used_at`, `expires_at`, `user_email` (with `all`), `mine: bool`.
- `DELETE /api/v1/t/{tenant_id}/oauth-grants/{grant_id}` (session only): one's own, or any with
  `member.manage`; 204; 404 for one that isn't there or already ended. Reason `disconnected`.
- A dependency `session_principal` in `core/http.py` that these tenant routes add beside `require`, answering 401
  to an agent.
- `app.state.oauth_clients: Callable[[str], Awaitable[Client]]`, by default `load_client` bound to `api_guard()`;
  the routes call it, and tests replace it.

- [ ] **Step 1: failing tests** (`test_oauth_api.py`), with a fake client document served by patching the app's
  loader (`app.state.oauth_clients`) and a real PKCE pair made in the test:
  - the three documents answer exactly the bodies above, without a session;
  - the whole flow: `check` → `authorize` allow (session made fresh as `admin_of` does) → `POST /oauth/token`
    with the code → `refresh`; the granted `scope` string is in read, draft, run order;
  - `check` answers each redirectable error as a `redirect`, and each client or redirect failure as 400; with no
    `scope` it shows all three; with `scope=read` it shows `read` alone;
  - allow without a fresh second factor is 403 `reauth_required`; with only a password and `mfa_required` off,
    403 `second_factor_required`; in a passkey-only tenant from a TOTP session, 403 `step_up_required`;
  - deny redirects with `error=access_denied`, `state` and `iss`, and creates nothing;
  - an operator asking for `draft` is granted `read run` only; unticking everything grants `read`;
  - `/oauth/token`: JSON instead of form data, a missing field, an unknown `grant_type`, each their error; every
    answer carries `Cache-Control: no-store`; a session cookie on the request changes nothing;
  - grants list: a member sees their own; `all=true` is 403 for an editor and lists everyone's for an admin;
    disconnecting another's grant is 404 for an editor, 204 for an admin; the token then resolves to nothing;
  - **Review focus 5:** capture logs across a succeeding flow, a refused redemption and a handler made to raise;
    none of the code, verifier, access or refresh values appears in a log line, an audit entry or an error body;
  - the route walk of Task 1 lists the four new `/api/v1/…oauth…` routes as session-only and passes.
- [ ] **Step 2:** run. Expected: fail.
- [ ] **Step 3:** implement; regenerate the API schema and client.
- [ ] **Step 4:** `uv run pytest -n auto tests/apps/api -q -p no:cacheprovider`; mypy; ruff; the OpenAPI diff
  prints nothing; `cd frontend && npx pnpm@12.6.0 check:api && npx pnpm@12.6.0 typecheck`.
- [ ] **Step 5:** commit `feat(api): OAuth discovery, consent and token routes; a tenant's connected apps`.

### Task 6: `/mcp` with `whoami`

**Files:**
- Create: `backend/src/dewpoint/apps/api/mcp/__init__.py`, `endpoint.py`, `tools.py`, `inprocess.py`
- Modify: `backend/pyproject.toml` and `backend/uv.lock` (`uv add "mcp>=2.4,<3"`), `apps/api/main.py`
- Test: new `backend/tests/apps/api/test_mcp_endpoint.py`

**Interfaces — consumes:** `oauth.resolve`, `agent_principal`, `Principal`.

**Interfaces — produces:**
- `endpoint.McpEndpoint(app: FastAPI)`: an ASGI app added in `create_app` with `app.mount("/mcp", …)`. Around
  `StreamableHTTPSessionManager(server, json_response=True, stateless=True).handle_request` it does, in order:
  405 for anything but POST; 403 for an `Origin` header other than the public origin; the bearer check (401 with
  `WWW-Authenticate: Bearer resource_metadata="<origin>/.well-known/oauth-protected-resource/mcp", scope="read
  draft run"`); for a `tools/call`, the tool's scopes against the grant's (403 with `WWW-Authenticate: Bearer
  error="insufficient_scope", scope="<the tool's scopes>", resource_metadata="…"`); then sets `agent_principal`
  for the duration of the call.
- `tools.TOOLS: dict[str, Tool]`, `Tool(name, description, scopes: tuple[str, ...], read_only: bool, schema:
  dict, run: Callable[[Api, dict], Awaitable[object]])`. Part 1 registers `whoami` only: scopes `()`, answers
  `{"email", "tenant_id", "role", "scopes", "client"}` from the principal and one membership read.
- `inprocess.Api(app)`: `get/post/put/delete(path, **kw) -> httpx.Response` over
  `httpx.ASGITransport(app=app)`, with no `Authorization` header (the context variable is the identity). Part 2's
  tools use it; part 1 has a test only.
- The session manager's `run()` is entered in the app's lifespan and by a fixture in the tests (the ASGI test
  transport skips lifespan).
- The server's `instructions` say in two sentences what Dewpoint is and that more tools are coming; part 2 writes
  the real ones.

- [ ] **Step 1: failing tests:** `GET /mcp` is 405; a POST with no token, a garbage token, an expired one and a
  `dwpor_` one are each 401 with the challenge above; an `Origin: https://evil.example` is 403; a
  `tools/list` at revision `2026-07-28` (headers `MCP-Protocol-Version`, `Mcp-Method`, and the `_meta` envelope
  the package requires) lists `whoami` with a read-only annotation; a `tools/call` of `whoami` returns the
  person, tenant, role, scopes and client; the same two calls at revision `2025-06-18` after `initialize` work
  statelessly; a tool registered in the test with `scopes=("run",)` called by a `read` grant is 403
  `insufficient_scope` naming `run`; `inprocess.Api` called inside a tool reaches `GET /api/v1/t/{tenant}/workflows`
  as the agent and `GET /api/v1/tenants` is 401; after the call `agent_principal` is unset; a session cookie on a
  `/mcp` request is ignored; the access token's value is in no captured log line.
- [ ] **Step 2:** run. Expected: fail.
- [ ] **Step 3:** implement. The lead's spike (`mcp` 2.4.1, low-level `Server` with `on_list_tools` and
  `on_call_tool`, the manager above, an `httpx.ASGITransport` round trip) is the working pattern.
- [ ] **Step 4:** `uv run pytest -n auto tests/apps/api -q -p no:cacheprovider`; mypy; lint-imports; `uv lock
  --check`; the licence check CI runs (`pip-licenses --fail-on "GPL;AGPL;LGPL;SSPL;BUSL"`) on the new packages.
- [ ] **Step 5:** commit `feat(mcp): an MCP endpoint that signs agents in with OAuth and answers whoami`.

### Task 7: the consent screen, and coming back after sign-in

**Files:**
- Create: `frontend/src/routes/OAuthAuthorize.tsx`, `frontend/src/lib/oauth.ts`, `frontend/src/lib/returnTo.ts`
- Modify: `frontend/src/router.tsx`, `frontend/src/lib/useAfterAuth.ts`, `routes/Login.tsx`, `routes/Mfa.tsx`,
  `routes/Enroll.tsx`
- Test: new `routes/OAuthAuthorize.test.tsx`, `lib/returnTo.test.ts`, `router.test.tsx`

**Interfaces — consumes:** the generated client's `authorize/check` and `authorize` operations (Task 5).

**Interfaces — produces:**
- `returnTo.safe(value: string | null): string | null` — returns the value only when it is a path on this origin
  that starts with `/oauth/authorize?`; anything else (an absolute URL, `//host`, a backslash form, another path)
  is null.
- `RequireActive` sends an unsigned visitor of `/oauth/authorize` to `/login?return=<encoded path and query>`;
  `/mfa` and `/enroll` carry the same `return`; `useAfterAuth` goes to `returnTo.safe(return) ?? "/tenants"`.
- Route `/oauth/authorize` under the app route, outside any tenant.

- [ ] **Step 1: failing tests:**
  - `returnTo.safe` (Review focus 4): accepts `/oauth/authorize?client_id=…`; refuses `https://evil.example/`,
    `//evil.example`, `/\\evil.example`, `/tenants`, `/oauth/authorize` followed by `/../`, an empty string;
  - router: an unsigned visit to `/oauth/authorize?…` lands on `/login` with `return`; after a password and a
    TOTP code the page shown is the consent with the same query; a `return` of `https://evil.example` lands on
    `/tenants`;
  - consent page: shows the client's name, "Published by <host>", "Answers to <redirect host>" (or "this
    computer" with the one-line warning when `loopback`), the tenant picker (preselected when there is one), the
    three scopes with their sentences, `read` ticked and disabled, a scope the role can't use disabled with its
    reason, and the line saying what it can't do; **Allow** posts the chosen tenant and scopes and then assigns
    `window.location` to the answer's `redirect`; **Cancel** posts `deny` and does the same; a `check` answer
    carrying `redirect` is followed at once with nothing shown; `invalid_client` and `invalid_redirect_uri` show
    their sentence and no button; `reauth_required` shows the product's existing re-authentication prompt and
    then retries; `second_factor_required` says to add one in Account security, with the link.
- [ ] **Step 2:** `npx pnpm@12.6.0 test -- OAuthAuthorize returnTo router`. Expected: fail.
- [ ] **Step 3:** implement, reusing `ReauthPrompt` and the form components.
- [ ] **Step 4:** `npx pnpm@12.6.0 lint && npx pnpm@12.6.0 typecheck && npx pnpm@12.6.0 test`. Expected: pass.
- [ ] **Step 5:** commit `feat(web): the consent screen for an agent, reached again after sign-in`.

### Task 8: Connected apps, and who started a run

**Files:**
- Create: `frontend/src/routes/ConnectedApps.tsx`
- Modify: `frontend/src/router.tsx`, `routes/Settings.tsx`, `components/CommandPalette.tsx`,
  `frontend/src/lib/oauth.ts`, `routes/runs/trigger.tsx` (and the places that render it)
- Test: new `routes/ConnectedApps.test.tsx`, the runs tests that cover `trigger.tsx`

- [ ] **Step 1: failing tests:** the page lists the person's connected apps (name, publishing host, scopes,
  connected on, last used, expires on) and an empty state in one sentence; an admin gets a "Everyone's" switch
  that adds the person's email; **Disconnect** asks in a `ConfirmDialog`, deletes, and the row leaves; a failed
  delete says so; the Settings tab and the command palette entry exist for every member; a run whose
  `started_with` is set reads "Started by ada@example.com, with Claude Code" on the run bar, the run page and the
  runs list; one without it reads as today.
- [ ] **Step 2:** run them. Expected: fail.
- [ ] **Step 3:** implement, following `routes/Retention.tsx` for the page's registration.
- [ ] **Step 4:** `npx pnpm@12.6.0 lint && npx pnpm@12.6.0 typecheck && npx pnpm@12.6.0 test`.
- [ ] **Step 5:** commit `feat(web): Connected apps in Settings; a run says which agent started it`.

### Task 9: deployment, runbook, the whole check

**Files:**
- Modify: `deploy/docker/nginx.conf`, `frontend/vite.config.ts`, `backend/tests/deploy/test_compose.py`,
  `docs/operations/egress.md`, `README.md`, `docs/superpowers/plans/2026-12-22-simplification.md` (4.4's line),
  `frontend/e2e/` (a new `agents.spec.ts` in its own Playwright project)
- Create: `docs/operations/agents.md`

- [ ] **Step 1:** failing `test_compose.py` assertions: nginx has locations `/mcp`, `/oauth/token` and
  `/.well-known/oauth-` going to the API with the three forwarded headers, and none for `/oauth/authorize`. Then
  the nginx change; the same three paths in the Vite dev proxy.
- [ ] **Step 2:** `agents.spec.ts`, against the Compose deployment: with a client document served by a small
  local server the spec starts, drive `/oauth/authorize?…` in the browser (sign in, Allow), take the code from
  the redirect, redeem it with `fetch`, call `whoami` on `/mcp`, see the app under Settings → Connected apps,
  disconnect it, and see the next `/mcp` call answer 401.
- [ ] **Step 3:** `docs/operations/agents.md`: how to connect an agent (`claude mcp add --transport http dewpoint
  <origin>/mcp`), what each scope allows and what no agent can do, that HTTPS is required beyond localhost and
  why (agents refuse to send credentials otherwise), that the API must reach the agents' document hosts (with the
  egress note), lifetimes, what ends a connection, how an agent's actions read in the audit log, that there is no
  rate limit per agent, and §8.2's warning about untrusted text with the advice on `run`. `README.md` gains two
  lines pointing to it.
- [ ] **Step 4:** the whole check. From `backend/`: `uv run ruff check . && uv run ruff format --check . &&
  uv run mypy src && uv run lint-imports`; `uv run pytest -n auto tests/core tests/apps
  --ignore=tests/apps/cel_evaluator -q`; `uv run pytest -n auto tests/deploy tests/plugins tests/sdk tests/engine
  -q`; `uv run pytest tests/apps/cel_evaluator -q`; `uv run pytest tests/probes -n auto -q`; the OpenAPI diff.
  From `frontend/`: `check:api`, `check:node-types`, `lint`, `typecheck`, `test`. Then a Compose run from a
  scratch copy: `setup.sh`, the CI job's three proofs, every Playwright project.
- [ ] **Step 5:** the owner's acceptance (not automatable): Claude Code against the Compose deployment connects
  through the consent screen and answers "who am I on Dewpoint?" from `whoami`.
- [ ] **Step 6:** commit `docs: connecting an AI agent to Dewpoint`.
