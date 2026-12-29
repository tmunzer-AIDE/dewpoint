# Connecting an AI agent

Dewpoint serves an MCP endpoint at `<public origin>/mcp`, so an AI agent such as Claude Code can work in a tenant. A
person connects the agent through an OAuth sign-in; from then on it acts as that person, within what they allowed.

The agent can find step types, write a workflow's draft, validate it, simulate it, and start a workflow that a person
published. The endpoint tells it how to build a draft: it needs no other documentation. A person reviews and publishes.

## Connect one

Give the agent the address shown under **Settings → Connected apps**. With Claude Code:

```bash
claude mcp add --transport http dewpoint https://<host>/mcp
claude mcp login dewpoint
```

The agent opens Dewpoint in the browser. The person signs in and sees who is asking: the app's name, the host that
published its description and the host that receives the answer. They pick the tenant, untick the scopes they don't
want to give, and choose **Allow**. A connection is for one tenant, and consent is asked every time an app connects.

The app's name is its own claim, and anyone can publish a description. Check the two hosts, not the name. An answer
that goes to "this computer" could be received by any program on it.

## What an agent can do

An agent has the permissions of its scopes that the person's role also has. A change of role applies to its next
request.

| Scope | Permissions | What it allows | Role needed |
|---|---|---|---|
| `read` | `tenant.view`, `workflow.view`, `run.view`, `connection.view`, `member.view` | read workflows, runs and connections (never their secrets) | any |
| `draft` | `workflow.edit`, `connection.use` | create workflows, change and validate drafts, use a connection to list a step's choices | editor |
| `run` | `run.start`, `run.cancel` | start and cancel published workflows | operator |

`read` is part of every connection.

### The tools

| Scopes | Tools | What the agent does with them |
|---|---|---|
| any | `whoami`, `list_step_types`, `get_step_type` | sees whom it acts as, and which steps a workflow can have |
| `read` | `list_workflows`, `get_workflow`, `list_connections` | reads workflows, their drafts and published versions, and the connections' names and settings |
| `read` | `list_runs`, `get_run`, `get_step_attempts`, `get_simulation` | reads what ran, step by step, redacted as on the run page |
| `draft` | `create_workflow`, `save_draft`, `validate_draft` | creates a workflow, replaces its draft, and reads what is wrong with it |
| `draft` | `list_options` | lists a field's choices through a connection: Mist sites, Slack channels |
| `draft` and `run` | `get_step_inputs`, `simulate` | simulates a draft, or one of its steps: nothing is sent |
| `draft` and `run` | `run_step_live` | runs one reading step of a draft for real |
| `run` | `start_run`, `cancel_run` | starts a published workflow, which can write to real systems; cancels a run |

A live reading step puts real data from Mist, or from another system a connection opens, in front of the agent, and so
of the service that runs its model. It is redacted as on the run page. Leave `draft` or `run` unticked to prevent live
steps.

A draft that holds a value typed into a field marked sensitive isn't shown to an agent (`sensitive_value`), whatever
else is wrong with the draft. Remove the value, or replace it with a reference, in the editor first.

A published version that holds one isn't shown either, and stays refused: a version never changes. Correct the draft and
publish it as a new version, which the agent can read.

Two kinds of draft are held back because Dewpoint can't tell which of the values written in them are sensitive:

- Its input or variables schema can't be read and marks a field sensitive. Correct the schema.
  A schema can't be read, among other reasons, when its `$ref`s multiply: written out in full it may have at most
  10,000 parts and 64 levels, so that no schema can keep the server busy. Validation names it
  (`settings.schema_too_large`).
- One of its steps runs a workflow, no workflow is chosen yet, and the step's input holds a typed value. Choose the
  workflow, or use only references in the input.

Dewpoint knows a field is sensitive only from the schema that marks it. It can't tell for a value written for a step type
that isn't installed, or for a workflow that doesn't exist or has no published version: an agent is shown such a value.
Never type a secret into a draft: put it in a connection.

An agent gives each simulation, live step and run a `request_key`. Asking again with the same key, after a lost answer,
starts nothing twice. The key belongs to the connection: once the agent has been connected again, the same key starts
a new run. Look at the workflow's runs before letting it retry what it asked for earlier.

### What no agent can do

Whatever its person's role, an agent can't:

- publish a workflow, or run a writing step of a draft live;
- change connections, or read their secrets;
- change schedules or webhook endpoints;
- manage people or the tenant, or read the audit log.

An agent's token works at `/mcp` only: sent to `/api/`, it is refused.

### What an agent reads can try to steer it

Run results, Mist data and webhook payloads can hold text written by someone else to give the agent orders. Dewpoint
can't stop an agent from following it; the scopes limit what it can then do. It can't publish, change a connection,
read a secret or run a writing step live. With `run`, it can start any workflow that a person published, writing steps
included. Leave `run` unticked for an agent that reads data you don't trust.

## What it needs

- **HTTPS**, except on `localhost`. Claude Code sends its credentials only to an HTTPS address or to `localhost`.
  Dewpoint doesn't terminate TLS: put a proxy in front of `web` ([README](../../README.md#beyond-localhost)).
- **The right public origin.** `DEWPOINT_PUBLIC_ORIGIN` must be the address agents use: tokens are issued for
  `<public origin>/mcp` and nothing else.
- **No other sign-in in front of `/mcp`.** The agent's token travels in the `Authorization` header, so a proxy that
  asks for its own credentials there locks agents out.
- **A second factor on the person's account**, proven in the last 5 minutes: the consent page asks for it again when
  needed. In a tenant that requires a passkey, the person must have signed in with one. With
  `DEWPOINT_MFA_REQUIRED=false`, a person who has no second factor can't add one, so they can't connect an agent.
- **Outbound HTTPS from the `api` service** to the hosts that publish the agents' descriptions
  ([outbound network access](egress.md#agents-descriptions)).
- **A Dewpoint reachable from the internet, for a hosted agent.** One that runs in its vendor's cloud calls `/mcp`
  from there.

### Which agents can connect

Those that identify themselves with a Client ID Metadata Document: their `client_id` is the HTTPS address of a JSON
document with their name and redirect addresses. Claude Code does. Dewpoint has no dynamic client registration and no
client secrets, and it requires PKCE (S256). A redirect address must be HTTPS, or HTTP to `localhost`, `127.0.0.1` or
`[::1]`: a custom scheme (`someapp://`) is refused.

## How long a connection lasts

| | Good for |
|---|---|
| Authorization code | 60 seconds, once |
| Access token | 1 hour |
| Refresh token | 30 days, once: each use gives a new one |
| Connection | 1 year from the consent, whatever its use |

So an agent left unused for 30 days has to connect again. Codes and tokens are stored as digests only.

## What ends a connection

Each of these takes effect at once: the agent's next call to `/mcp` is answered 401, and its tokens can't be renewed.

| What happens | Reason in the audit log |
|---|---|
| Someone chooses **Disconnect** under **Settings → Connected apps**: the person, or an admin or owner for anyone's (**Everyone's**) | `disconnected` |
| The person is removed from the tenant. Adding them back doesn't restore it | `member_removed` |
| An administrator sets the person's password, in the web app or with `dewpoint admin reset-password`: all their connections, in every tenant | `password_set` |
| The tenant starts requiring a passkey (`require_passkey`): every connection in it | `passkey_required` |
| A refresh token or an authorization code is used a second time, which can mean that it was stolen | `refresh_reuse`, `code_reuse` |
| Its time runs out | `expired` |

A person who changes their own password keeps their connections. An agent that loses the answer to a refresh and tries
again with the same token is disconnected as `refresh_reuse`: connect it again.

## What is recorded

- **The audit log** has `oauth.grant.create` and `oauth.grant.revoke`, with the app's name, its `client_id` and the
  scopes; a revocation has its reason too. `expired` is written when an agent presents an expired refresh token, or
  when a consent's code was never used; a connection that nobody uses again lapses without an entry.
- **Every entry an agent's request writes** names the person, and in its details the agent:
  `"via": {"kind": "oauth", "grant_id": "…", "client": "…"}`.
- **Creating a workflow, simulating, running a step live, starting a run and cancelling one** each write an entry.
- **An agent's draft save** writes `workflow.draft.save` with the new revision and the draft's hash, never the
  draft. The hash is the one a publish records, so an entry tells whether a published version is the draft an agent
  saved. A save that is refused writes none, and neither does a person's save in the editor, which saves after each
  edit.
- **A run an agent started** shows "with" and the app's name beside the person who started it.
- **Reads aren't audited.** "Last used" under **Connected apps** is their only trace.

An ended connection leaves **Connected apps** at once; the [retention](retention.md) sweep deletes it 90 days later.
The audit log keeps its entries.

## Limits

- There is no rate limit per agent. A tenant's [run slots](runs.md#slots) and each connection's
  [rate limits](egress.md#rate-limits) apply to an agent's runs as to any other.
- A person's consent requests are limited to 30 in 15 minutes. Opening the page counts as one, and so does each
  **Allow** or **Cancel**.

## What a workflow's schemas may hold

These rules apply to a person in the editor as much as to an agent.

A workflow's input and variables schemas may use: `type`, `enum`, `const`, `properties`, `required`,
`additionalProperties`, `propertyNames`, `items`, `prefixItems`, `contains`, `minContains`, `maxContains`, `minItems`,
`maxItems`, `minLength`, `maxLength`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf`,
`minProperties`, `maxProperties`, `allOf`, `anyOf`, `oneOf`, `not`, `if`, `then`, `else`, `dependentRequired`,
`dependentSchemas`, and `$ref` to the schema's own `$defs`. They may also describe fields with `title`, `description`,
`default`, `examples`, `deprecated`, `readOnly`, `writeOnly`, `$comment`, `format` and keys starting with `x-`. `format`
is a hint only: it isn't checked. `$schema` may stand at the root and name JSON Schema 2020-12.

Everything else is refused. That includes `pattern`, `patternProperties`, `uniqueItems`, `unevaluatedProperties`,
`unevaluatedItems`, `$id`, `$anchor`, `$dynamicRef`, a `$schema` below the root or naming another dialect, the keywords
of older drafts (`dependencies`, `definitions`, `additionalItems`) and any keyword Dewpoint doesn't know.

Dewpoint also limits the work a check may take. These are the refusals, and what to do.

| What is refused | What to do |
|---|---|
| `settings.unsupported_keyword`: a keyword that isn't supported | Remove it from the schema. `x-sensitive` under a keyword that doesn't read it: put it on the field where it is declared; don't remove it. |
| `settings.invalid_schema`: a keyword written in the wrong form | Write it as JSON Schema does. |
| `graph.format`, "A name can be at most 256 characters long.": a name in the workflow (a key of a step's settings, of a schema or of the outputs) is longer. It names the place that holds it, and the draft isn't saved | Shorten the name. A text value has no such limit, only a name. |
| `settings.schema_too_large`: written out in full, the schema has more than 10,000 parts or 64 levels | Use fewer `$ref`s to the same definitions, or nest less. |
| `check.too_costly`: checking a value, or reading a reference into a type with very many alternatives, takes too much work. It names the place | Simplify the schema or the value there. Only one is reported, and no later value is checked in that validation, so correcting it can reveal more. |
| `sensitive.too_costly`: looking for values typed into sensitive fields takes too much work. It names the step's field, or the schema | Simplify the schema there, or shorten the value. The draft is invalid until then, and what else is wrong with it is told without details, since they could quote a sensitive value. An agent can't read such a draft: `get_workflow` answers `too_costly`. |
| An export refused with `sensitive_unchecked`: the same draft could hold a sensitive value that wasn't found | Correct what `sensitive.too_costly` names, then export again. |
| A run refused with "The run's input takes too much work to check against the workflow's input schema.", for an input that is small | The input may hold very many sensitive values under long names: the places Dewpoint keeps as sensitive for one run may take 1 MiB of text at most (a CSV's rows don't count). Shorten the names, or send fewer sensitive values in one run. A schedule's input is refused the same way when it is saved. |
| `step.output_too_large`: a step's output, or the workflow's outputs, would be too large to describe (100,000 parts or 64 levels for one, 1,000,000 parts for all of a workflow's together) | Read fewer whole outputs: pick the fields you need. For a step that runs a workflow, simplify that workflow's outputs. When the workflow's steps together describe too many parts, read fewer whole outputs across the workflow. |
| `check.unreadable_schema`: a step runs a workflow that was published with a schema Dewpoint no longer reads | Correct that workflow's schema and publish it again. If it runs other workflows, publish those first. |
| A step's value shown whole as `[redacted]` on a run's page, though only part of it, or none, is sensitive | Finding its sensitive parts takes too much work (250,000 steps at most for one value), so none of it is shown. The run itself used the real value. A large value with very many small parts can reach the limit under any type with several alternatives, a plugin step's output included; such a value would have shown as `[truncated]` anyway. Where the type is yours, simplify it: the workflow's variables, or the output of the workflow it runs. |
| A run start: "The workflow's input schema can't be read; publish the workflow again." | Correct the schema and publish the workflow again. |
| A run start or a schedule's stored input: "The run's input takes too much work to check against the workflow's input schema." Finding its sensitive values counts too. | Send a smaller input, or simplify the input schema and publish again. |
| A run start or a schedule's stored input: "The run's input holds a whole number outside the range a workflow can use." | Keep whole numbers within 64 bits, or send a larger one as text, which works only if the input schema declares that field as a string. |

## When an agent can't connect

| What the person or the agent sees | Cause |
|---|---|
| "Dewpoint couldn't fetch the app's description from its publisher" | The `api` service can't reach the publisher's host, or it isn't a public address ([outbound network access](egress.md#agents-descriptions)). |
| "The app's published description isn't valid" | The description breaks a rule above; the word in brackets says which. |
| "This request asks for its answer at an address the app didn't list" | The redirect address isn't in the app's description. |
| "Too many attempts" | The limit above. Wait 15 minutes. |
| 403 `forbidden` from `/mcp` | The request's `Origin` header isn't `DEWPOINT_PUBLIC_ORIGIN`. |
| 401 `unauthenticated` from `/mcp` | No token, or its connection expired or was ended: connect again. |
