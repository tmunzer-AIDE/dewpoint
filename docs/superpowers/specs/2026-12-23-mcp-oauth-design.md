# An MCP server in Dewpoint, with OAuth sign-in (design)

Status: draft for the owner's approval, 2026-12-23. A fresh reviewer read it as the builder and checked it against
the code; §14 lists what that changed. It replaces the API-token design
(`2026-12-22-api-tokens-design.md`): the owner ruled "OAuth only" on 2026-12-23. That design's scopes, its rules on
what a credential may never do, and its request-path work are reused here; its token table, its Settings screen and
its `dwpat_` tokens are not built.

Sources: the conversation of 2026-12-23; the MCP specification, revision 2026-07-28 (authorization, client
registration, security considerations, Streamable HTTP), read that day; the code as it is (`core/http.py`,
`core/authz/permissions.py`, `apps/api/middleware.py`, `core/audit/service.py`, `core/egress`, `deploy/docker/nginx.conf`).

## 1. Intent

The owner wants to sit in front of any AI agent that speaks MCP, point it at their Dewpoint, and ask it to create
workflows, test them and fix them. The agent acts as the person who approved it, and can never see a credential.

In the owner's words: "an MCP server … so external agent can read/write/update the workflows
design/configuration/logs but cannot access the credentials"; "the MCP server MUST run on the server side, not the
client! We MUST support http transport mode"; OAuth "authorization flow to keep user context". The in-app AI comes
later and is not part of this.

## 2. Goals, non-goals, anti-goals

**Goals**
- An MCP endpoint served by Dewpoint itself over HTTP, at `<public origin>/mcp`.
- Sign-in by the OAuth 2.1 authorization-code flow with PKCE, with Dewpoint as its own authorization server: no
  secret is pasted anywhere.
- Tools that let an agent find step types, read and write workflow drafts, validate, simulate, read results and
  runs, and start or cancel a published workflow.
- A person sees what they have connected and takes it back; an admin sees and takes back everyone's.
- Every change made through an agent says so in the audit log and on the run's page.

**Non-goals**
- Personal API tokens for scripts; service accounts (a credential with no person behind it).
- Dynamic Client Registration (deprecated in the 2026-07-28 revision). Added only if an agent the owner uses needs it.
- A local (stdio) MCP program.
- MCP resources, prompts, server-sent streams or notifications: tools only.
- OpenID Connect (no ID tokens, no user-info endpoint); a token revocation endpoint; a per-agent rate limit.
- The in-app assistant and an agent step inside workflows.

**Anti-goals** (a failure even if everything works)
- A connected agent doing something its person can't, or anything outside its scopes.
- An agent still working after its person was removed from the tenant.
- Any secret in a tool result, a log line or an error: a connection's secret, an access or refresh token, an
  authorization code.
- A change in the audit log that doesn't name the agent.
- An agent's token opening a route meant for a signed-in browser (sign-in, MFA, users, the consent itself).
- A consent given without the person seeing who asks and where the answer is sent; a consent that is skipped.
- An agent publishing a workflow, changing a connection or a trigger, or running a writing step of a draft live.

## 3. How things are today

- The only way in is a browser session: `current_session` reads a cookie, `require(*permissions)` reads the
  caller's role in the path's tenant and returns a `TenantContext` holding the session.
- `ClientHeaderMiddleware` refuses any unsafe `/api/` request without `X-Dewpoint-Client: web`.
- Four places read `ROLE_PERMISSIONS[ctx.role]` inline instead of going through `require`:
  `apps/api/routes/node_types.py` (`connection.use`), `webhooks.py` (`tenant.manage`), and `simulations.py` twice
  (`connection.use` and `workflow.publish`).
- `TenantContext.session` is set and read nowhere: routes that need a session take it as their own dependency.
- After sign-in the app always lands on `/tenants`: `RequireActive` redirects to `/login` without the address it
  came from, and `useAfterAuth` doesn't know one.
- nginx (`deploy/docker/nginx.conf`) sends `/api/` and `/health/` to the API, `/hooks/` to ingress, everything else
  to the single-page app.
- Outbound requests made for a tenant go through `core/egress`: public addresses only and no redirect by default;
  a tenant's allowlist can open private addresses. The guard needs a tenant, and only the worker builds one today.
- No route returns a connection's secret to anyone.

## 4. Approaches

- **A. The endpoint in Dewpoint, signed in with a pasted API token.** Smallest. But the protocol's standard for a
  network server is the OAuth flow, and agents that only offer it couldn't connect.
- **B. A local program the agent launches**, holding a token. Rejected by the owner: the server must be on the
  server side, over HTTP.
- **C. The endpoint in Dewpoint, with OAuth sign-in.** Dewpoint becomes an authorization server as well: more
  security-sensitive code, but it is what agents expect, nothing is pasted, tokens are short-lived, and each agent
  acts as the person who approved it.

**Chosen: C**, by the owner, and **OAuth only**: no pasted tokens beside it.

Within C, calls made here (not the owner's):
- **Dewpoint is its own authorization server.** It has its own accounts, passkeys and second factors, and no
  external identity provider to delegate to.
- **Opaque tokens looked up in the database**, not signed JWTs: revoking takes effect on the next request, and
  there is no signing key to manage.
- **The tools call the existing API routes in-process.** Permissions, tenant isolation, redaction and audit then
  apply unchanged, and no second path to the data exists.
- **The official `mcp` Python SDK**, hash-pinned like every dependency, rather than a hand-written protocol layer:
  it follows the protocol's revisions. See §10 for what the builder must verify first.

## 5. The three parts

1. **The principal.** A request can act through a credential other than a browser session.
2. **The authorization server.** Consent, codes, tokens, the two discovery documents, "Connected apps".
3. **The MCP endpoint and its tools.**

### 5.1 Scopes

The three scopes of the earlier design, unchanged. They are the OAuth scope values.

| Scope | Permissions | What it allows |
|---|---|---|
| `read` | `tenant.view`, `workflow.view`, `run.view`, `connection.view`, `member.view` | list and read workflows, versions, runs and their steps, connections (never their secrets) |
| `draft` | `workflow.edit`, `connection.use` | create a workflow, save and validate a draft, import, fill a step's pickers through a connection |
| `run` | `run.start`, `run.cancel` | simulate a draft (with `draft`), run a reading step live (with `draft`), start, cancel and re-run a published workflow |

The set is closed. No scope carries `workflow.publish`, `connection.manage`,
`trigger.manage`, `member.manage`, `tenant.manage`, `audit.view`, `approval.decide` or `agent.grant`, whatever the
person's role. So an agent can't publish and can't run a writing step live (that needs `workflow.publish`).

`read` is part of every grant: without it an agent can't read the draft it edits or the result of what it ran.

## 6. The principal

`core/http.py` gains a `Principal`: the user, how they authenticated (`session` or `oauth`), and for `oauth` the
grant's id, its tenant and its permissions (the union of its scopes'). `TenantContext` carries the principal and a
`permissions` set: the role's set for a session; the role's set intersected with the grant's for an agent.

`require(*permissions)`, for an agent's request:
1. the path's tenant must be the grant's tenant, else 404 `not_found`;
2. the person's membership and role are read as today; none, 404. A change of role applies on the next request;
3. every permission must be in the role's set, else 403 `forbidden`;
4. every permission must be in the grant's set, else 403 `forbidden` with `"reason": "scope"` when some scope
   carries it, and `"reason": "not_for_agents"` when none does (publish, a connection change): a client told to ask
   for a scope that doesn't exist would loop;
5. the tenant's `require_passkey` is not asked again: it was asked at consent (§7.3), and turning it on ends the
   grants made before (§7.6).

For a session, `require` behaves exactly as today.

- **Inline checks** use `ctx.permissions`. A test fails when `ROLE_PERMISSIONS[` appears outside `core/http.py` and
  `core/tenancy/service.py`.
- **Which routes accept an agent:** tenant routes that go through `require`, and the three catalogue reads (node
  types, trigger types, connection types). Everything else stays session-only: sign-in, MFA, passkeys, platform
  administration, the list of the caller's tenants, and every route of §7.
- **An agent's token is accepted only through `/mcp`.** The MCP layer resolves the token, then calls routes
  in-process with the resolved principal held in a context variable (not a header, so it can't be sent from the
  network). A request from the network to `/api/…`
  that carries `Authorization: Bearer dwpoa_…` is refused 401 on every route, even with a valid session cookie: one
  request never has two identities. Any other `Authorization` header (a proxy's Basic auth) is ignored as today.
  This is also what makes the token's audience true: it was issued for `<origin>/mcp` and works nowhere else.
- The in-process call is exempt from `ClientHeaderMiddleware` by the same mark.
- **Routes that need a session** (re-authentication, passkey step-up, §7's own) take it as their own dependency
  today and stay that way: an agent can't reach them.

## 7. The authorization server

### 7.1 What is served

| Address | Served by | What |
|---|---|---|
| `GET /.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-protected-resource` | API | RFC 9728: `resource` (`<origin>/mcp`), `authorization_servers` (`[<origin>]`), `scopes_supported`, `bearer_methods_supported: ["header"]` |
| `GET /.well-known/oauth-authorization-server` | API | RFC 8414 metadata (below) |
| `GET /oauth/authorize` | the single-page app | the consent screen (§7.3) |
| `POST /oauth/token` | API | `authorization_code` and `refresh_token` grants |

The issuer is `DEWPOINT_PUBLIC_ORIGIN`. Metadata: `issuer`, `authorization_endpoint`, `token_endpoint`,
`response_types_supported: ["code"]`, `grant_types_supported: ["authorization_code", "refresh_token"]`,
`code_challenge_methods_supported: ["S256"]`, `token_endpoint_auth_methods_supported: ["none"]`,
`client_id_metadata_document_supported: true`, `scopes_supported: ["read", "draft", "run"]`,
`authorization_response_iss_parameter_supported: true`. No `registration_endpoint`.

nginx gains three locations that go to the API (`/mcp`, `/oauth/token`, `/.well-known/oauth-`); `/oauth/authorize`
falls to the app as any page does. `ClientHeaderMiddleware` leaves `/mcp` and `/oauth/token` alone: neither reads a
cookie, so there is nothing for a cross-site form to ride on. Both ignore cookies entirely.

The specification requires HTTPS for these endpoints except on localhost. Dewpoint doesn't terminate TLS: the
README already says to serve HTTPS in front of `web` beyond localhost, and the runbook repeats it here.

### 7.2 Clients

Public clients only: no client secret exists. PKCE with S256 is required on every authorization.

A client identifies itself with a **Client ID Metadata Document**: its `client_id` is an HTTPS URL with a path.
Dewpoint fetches it through an egress guard built in the API with an empty allowlist and no tenant (public addresses
only, whatever a tenant allows; no redirect, a 5 s timeout, a 64 KiB cap), and
requires: valid JSON; `client_id` equal to the URL exactly; a `client_name`; `redirect_uris`. The request's
`redirect_uri` must match one of them exactly, except that for a loopback address (`localhost`, `127.0.0.1`,
`[::1]`) the port is ignored, as OAuth 2.1 allows for native apps. A redirect URI must be HTTPS or loopback HTTP: a
custom scheme (`someapp://…`) is refused.
The document is cached as its HTTP cache headers say, for a day at most.

A deployment whose outbound traffic is restricted must let the API reach the agents' document hosts;
`docs/operations/egress.md` says so. A document that can't be fetched or doesn't validate shows an error page and
redirects nowhere.

The client's name comes from a document anyone can publish, so the consent screen always shows the host that
published it and the host the answer goes to.

### 7.3 Consent

`/oauth/authorize?response_type=code&client_id=…&redirect_uri=…&code_challenge=…&code_challenge_method=S256&resource=…&scope=…&state=…`
opens the app. A person who isn't signed in signs in and comes back to the same address. That return doesn't
exist today (§3): the address must survive sign-in, the second factor, enrolment and recovery codes, and only an
address on this origin is ever returned to.

```
Claude Code wants to use Dewpoint as you
  Published by: claude.ai        Answers to: this computer (localhost)      Tenant: [ Acme ▾ ]

  [x] Read    workflows, versions, runs and their steps, connections (never secrets)
  [x] Draft   create workflows, save and validate drafts
  [x] Run     simulate a draft; start and cancel published workflows

  It can't publish, change connections or triggers, or manage people.

                                                            [ Cancel ]   [ Allow ]
```

- The app calls two session-only routes: one that checks the request and returns what to show (the client's name
  and hosts, the scopes asked, the person's tenants); one that records the decision and returns the address to go
  to.
- **Checked before anything is shown:** the client document (§7.2), the redirect URI, `response_type=code`,
  `code_challenge_method=S256` with a challenge, and `resource` equal to `<origin>/mcp`. A failure of the client or
  the redirect URI is shown on the page; any other failure goes back to the redirect URI as an OAuth error.
- **Scopes.** The boxes are the scopes asked for (all three when none is named), ticked. `read` is always granted
  and can't be unticked; the person can untick the others. A scope the person's role can't use at all is shown
  disabled with the reason. The token response says what was granted.
- **Tenant.** One grant is for one tenant; a person in several picks one.
- **Consent is never skipped,** including for a client the person approved before.
- **Allow needs a recently proven second factor** (`ensure_fresh_reauth`, as adding a passkey does), and, when the
  tenant requires a passkey, a session that signed in with one (`step_up_required` otherwise). The page asks for
  the factor again when the five-minute window has passed. A person with no second factor enrolled can't connect an
  agent: the page says to add one in Settings first.
- **Allow** creates the grant and a code and sends the browser to the redirect URI with `code`, `state` and `iss`.
  **Cancel** sends `error=access_denied`, `state` and `iss`.
- A localhost redirect is named "this computer" and warned about in one line: any program on this computer could
  receive the answer.

### 7.4 Codes and tokens

- **Authorization code:** 256 random bits, stored as its SHA-256 digest, good for 60 seconds and once. Bound to
  the client, the redirect URI, the challenge, the resource and the grant. A code presented twice ends its grant.
  (Ending a grant while answering an error is committed before the error is raised, as a failed login's count is.)
- **Token request:** `code`, `code_verifier`, `client_id`, `redirect_uri`, `resource`, each compared with what the
  code was bound to.
- **Access token:** `dwpoa_` and 256 random bits, stored as a digest, good for one hour.
- **Refresh token:** `dwpor_` and 256 random bits, stored as a digest. Each use returns a new one and ends the old.
  An ended refresh token presented again ends the whole grant (the person connects again). Unused for 30 days, it
  expires; a grant ends a year after its consent whatever its use.
- The prefixes let a leaked value be told apart and matched by secret scanners.
- Responses carry `Cache-Control: no-store`. Errors are OAuth's (`invalid_grant`, `invalid_request`, …), the same
  for an unknown, expired or ended value.

### 7.5 The grant, and "Connected apps"

A grant is one consent: the person, the tenant, the client (id, name, publishing host), the redirect host, the
scopes, when it was made and last used, and how it ended. Tables: grants, codes, tokens; their shape is the
builder's. Tenant rows are under row-level security like every tenant table.

Settings → **Connected apps**:
- a person sees their own grants in the tenant: the app's name and publishing host, scopes, connected on, last
  used; **Disconnect** ends one;
- an admin or owner sees everyone's in the tenant, with the person, and can disconnect any;
- an ended grant leaves the list; the audit log keeps it.

### 7.6 Grants ended by something else

Carried over from the earlier design, with its ordering:
- removing a member ends that person's grants in the tenant, in the same transaction;
- an administrator (or the CLI) setting someone's password ends all that person's grants, tenant by tenant in id
  order, each with its audit entry written under that tenant;
- turning on the tenant's "require a passkey" ends every grant in the tenant; people connect again from a passkey
  session;
- a person changing their own password ends nothing.
- **One lock.** Creating a grant and each of these take the same advisory lock keyed by the person, after the
  tenant's row (shared for creation, exclusive for the passkey rule and a removal). Creation reads the membership,
  the session and the passkey rule again under the lock. Either the grant exists when the revocation looks, or
  creation sees the change and refuses.
- No code deactivates an account today. The request path refuses a grant whose person is inactive; whoever adds
  deactivation must end the person's grants there.

## 8. The MCP endpoint

- `POST <origin>/mcp` only. JSON answers; no event stream, no session, no server-initiated message. `GET` and
  `DELETE` answer 405.
- **Origin.** A request with an `Origin` header other than the public origin is refused 403.
- **No or bad token:** 401 with `WWW-Authenticate: Bearer resource_metadata="<origin>/.well-known/oauth-protected-resource/mcp", scope="read draft run"`.
- **A scope missing for a tool:** 403 with `error="insufficient_scope"`, the scopes the tool needs, and the same
  `resource_metadata`. The endpoint decides this before the tool runs, from the table of §8.1; a test keeps that
  table in step with what the routes each tool calls require. The routes stay the authority: the table only lets
  the answer be an HTTP challenge.
- **Each tool** makes the API call a browser would, in-process, as the grant's principal (§6), and reads no table
  itself. `whoami` is the exception: it answers from the principal the token check already loaded.
- **Not for agents.** A refusal with `not_for_agents` comes back as a tool error with a sentence ("An agent can't
  publish: a person does that in Dewpoint"), never as a scope challenge.
- **Results** are the API's JSON, so already redacted as the run page is. A long list is cut at a stated size with
  a line saying how to get the rest.
- **Errors** are returned as tool errors carrying the API's code and its sentences: validation diagnostics and
  refusals are what the agent fixes from.
- **Tool annotations** mark each tool read-only or not, so a client can ask its person before a change.
- The body limit applies as to any request.

### 8.1 Tools

| Tool | Scopes | Does |
|---|---|---|
| `whoami` | any | the person, tenant, role and granted scopes |
| `list_step_types`, `get_step_type` | any | search the catalogue; one type's settings schema, ports and side effect |
| `list_connections` | read | name, type, non-secret settings, last check |
| `list_options` | draft | a picker's values through a connection (a Mist site, a Slack channel) |
| `list_workflows`, `get_workflow` | read | workflows; one's draft (with its revision) or a published version |
| `create_workflow` | draft | a new workflow with an empty draft |
| `save_draft` | draft | replace the draft, given the revision it was read at; a stale revision is refused |
| `validate_draft` | draft | diagnostics, each with its step and field |
| `get_step_inputs` | read | the values one step reads and their types, to simulate it alone |
| `simulate` | draft + run | simulate the draft, or one step, with given values; nothing is sent |
| `run_step_live` | draft + run | run one reading step for real; a writing step is refused with a sentence saying why |
| `get_simulation` | read | a simulation's status and its steps' results |
| `list_runs`, `get_run`, `get_step_attempts` | read | runs; one run with its steps; one step's attempts |
| `start_run`, `cancel_run` | run | start a published workflow with input; cancel a run |

- Every scope column includes `read`, which every grant has.
- **Retries.** `simulate`, `run_step_live` and `start_run` take a required `request_key`: a string the agent makes
  up per intended action and repeats to retry. It is sent as the `Idempotency-Key`, so a retry after a lost answer
  starts nothing twice. `start_run` also takes the version the agent read, optionally, and is refused if another
  was published since.
- No tool re-runs a run or imports a file: `start_run` and `save_draft` cover what an agent needs.
- `run_step_live` is its own tool, not a flag of `simulate`, so a client can treat a real call differently.
- A live reading step puts real data from Mist in front of the agent, redacted as on the run page. This is the
  author's call; removing the tool removes it.
- The server's `instructions` and the tool descriptions must be enough for an agent to build a valid draft without
  other documentation: the graph's shape, how a step refers to a connection and to another step's output, and the
  loop (find step types, build, validate, simulate, read, fix). Their wording is the builder's; §11 says how it is
  judged.

### 8.2 What an agent reads is not trusted text

Run results, Mist data and webhook payloads returned by a tool may carry text written to steer an agent. Dewpoint
can't stop an agent from following it. What bounds the damage is what a grant can do: it can't publish, change a
connection, read a secret, or run a writing step live; with `run` it can start a workflow a person published. The
runbook says this plainly, with the advice to leave `run` unticked for an agent that reads untrusted data.

## 9. The record

- `oauth.grant.create` and `oauth.grant.revoke` audit entries: the client's name and id, the scopes, and for a
  revocation its reason (`disconnected`, `member_removed`, `password_set`, `passkey_required`, `refresh_reuse`,
  `code_reuse`, `expired`). Never a code or a token, nor its digest.
- **Every audit entry written by an agent's request names it.** The request sets a transaction setting beside
  `app.tenant_id`; `audit_append` adds `"via": {"kind": "oauth", "grant_id": "…", "client": "…"}` to the details
  before hashing. Call sites of `audit.record` don't change. `actor_id` stays the person.
- **A run or a simulation started by an agent** keeps the grant's id and the client's name on its request row (a
  run can outlive its grant's row); the run's page says "Started by ada@example.com, with Claude Code". Every way a
  run starts through the API records it.
- Reads aren't audited, as today; the grant's "last used" is the only trace of an agent that only reads.
- The `Authorization` header, codes, verifiers and tokens are never logged. Ended grants and their rows are deleted
  by the retention loop 90 days after their end; expired codes and tokens sooner.

## 10. Constraints

- The 2026-07-28 revision of the MCP specification is the reference. Before planning the endpoint, the builder
  confirms in the installed `mcp` package (not from documentation) that it serves this revision statelessly inside
  an ASGI app, lets the application do its own token check and challenge headers, and which earlier revisions it
  still answers. If it can't, the fallback is a small hand-written handler for `initialize`, `tools/list` and
  `tools/call`; say so before building it.
- Before planning the client rules, the builder reads the actual metadata document of Claude Code (and of one
  other agent) and checks its redirect URIs against §7.2's loopback rule.
- The database changes only through the baseline (`backend/migrations/baseline.sql`, regenerated).
- `ENGINE_ABI` stays 11: nothing here touches the engine.
- The frontend follows the editor UI outline's sections 3 and 6.
- No background process is added; sweeping uses the existing retention loop.

## 11. Required tests and "done when"

- A test client completes the whole flow (discovery documents, authorize, consent, token, a tool call, refresh).
- Refused, each with a test: a wrong `code_verifier`; a code used twice (and its grant ends); a redirect URI not in
  the client's document; a `resource` other than `<origin>/mcp`; an ended refresh token used again (and the grant
  ends); a client document that redirects, is too large, points at a private address, or names another `client_id`.
- An agent's token: refused on `/api/…` from the network, with and without a session cookie; a tool whose scope
  is missing answers `insufficient_scope`; at the principal's level, publish and a connection change answer
  `not_for_agents`; a writing step is never run live.
- Removing the person, an admin setting their password, turning on the passkey rule, disconnecting, or expiry each
  make the next call answer 401; adding the person back doesn't revive the grant. A grant created while its person
  is being removed doesn't survive (a test holding one transaction open across the other).
- A route-walk test: every route in the OpenAPI document, with a grant of each combination of scopes, against a
  table in the test that says which scopes each route needs.
- No tool result, log line or error contains a connection secret, a code or a token: a test plants known values
  and searches.
- Every audit entry from an agent's request has `via`; `dewpoint audit verify` passes over them.
- A browser session works exactly as before, including behind a proxy that adds `Authorization: Basic`.
- **Accepted by the owner** in a real session: Claude Code, pointed at a Compose deployment, connects through the
  consent screen, creates a workflow from one sentence, validates it, simulates it, and fixes a diagnostic,
  without other documentation.

## 12. Left to the builder

- Table shapes, module layout (`core/auth/oauth*.py` and `apps/api/mcp/` are natural), the caching of client
  documents, how the API builds its tenant-less egress guard.
- The wording of the consent screen, of Connected apps and of the tool descriptions, in the product's voice.
- How many plans. Suggested: (1) the principal, the authorization server, Connected apps, and `/mcp` with `whoami`
  alone, which proves the flow end to end with a real agent; (2) the tools.

## 13. Calls made here, not by the owner

1. Opaque tokens in the database, not JWTs.
2. An agent's token works only through `/mcp`, never on `/api/…` directly.
3. Client ID Metadata Documents only; no Dynamic Client Registration.
4. Consent every time; never remembered.
5. All three scopes are asked for by default and ticked; the person unticks. (The sketch shown in the conversation
   had `run` unticked; simulation needs it, so it is ticked here.)
6. Access one hour; refresh rotating, 30 days idle, one year at most.
7. A reused refresh token or code ends the grant. A client that retries a refresh after losing the answer has to
   connect again.
8. `run_step_live` exists, for reading steps.
9. No token revocation endpoint: disconnecting is done in Dewpoint.
10. Tools only: no MCP resources or prompts.
11. `read` is part of every grant.
12. Connecting an agent needs an enrolled second factor.
13. Retries are the agent's: a required `request_key` on the three tools that start something.
14. No tool for re-run or import.

## 14. Changed after the builder's read

- **Checked on 2026-12-23, before planning (§10):** `mcp` 2.4.1 serves revision 2026-07-28 and the earlier ones
  statelessly with JSON answers from inside an ASGI app, with the token check left to the application (a round
  trip was run in a scratch environment). Claude Code's client document names `http://localhost/callback` and
  `http://127.0.0.1/callback`, is a public client (`token_endpoint_auth_method: none`), and uses a port that
  varies: §7.2's loopback rule fits. Claude Code sends its credentials only to an HTTPS address or `localhost`; the
  hosted Claude apps call back through `https://claude.ai/…`, so they reach only a Dewpoint on the internet.
- **Corrected about today's code:** the inline permission reads (four, in three files; no `workflow.declassify`
  exists); nothing reads `ctx.session`; the egress guard's defaults and its need for a tenant; the app doesn't
  return to an address after sign-in.
- **Settled:** a missing scope is an HTTP challenge decided before the tool runs (§8); what no scope allows
  answers `not_for_agents` (§6, §8); `request_key` and the version on `start_run` (§8.1); `get_step_inputs` added;
  `whoami` answers from the principal; the client's name is kept on the request row (§9); grant-ending errors
  commit first (§7.4); a set password ends grants tenant by tenant (§7.6); the in-process call's exemption from the
  client-header check (§6); custom-scheme redirects refused (§7.2); items 11 to 14 of §13.
