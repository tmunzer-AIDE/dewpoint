# Webhook ingress

A sender posts a webhook to `/hooks/<endpoint id>`. The `ingress` service authenticates it, splits it into events
and stores each one, sealed to its tenant's key. The dispatcher then matches each event to the endpoint's bindings
and queues one run per matching workflow. From there a run starts like any other ([runs](runs.md)).

## How it runs

`ingress` is its own process (`dewpoint ingress`), with a database login of its own, `dewpoint_ingress_login`. That
login can read or write no table: it works only through three database functions. Ingress never holds the KEK and
refuses to start with `DEWPOINT_KEK_B64` or `DEWPOINT_KEK_PREVIOUS_B64` in its environment. It also refuses to
start before the `migrate` step has recorded the deployment.

In Compose it publishes no port. `web` (nginx) proxies `/hooks/` to it on a network of their own, `hooks`. nginx
streams each body as it arrives, so ingress's limits apply through it. While ingress is down, `/hooks/` answers 502.

Its settings come from its environment only, never from a `.env` file read by the process:

| Setting | Default | |
|---|---|---|
| `DEWPOINT_DATABASE_URL` | none | The ingress login's URL. |
| `DEWPOINT_INGRESS_KEY_B64` | none | The ingress key: 32 bytes in base64. The `api` service holds the same key. |
| `DEWPOINT_INGRESS_KEY_ID` | `ingress-1` | Its id. |
| `DEWPOINT_INGRESS_KEY_PREVIOUS_B64`, `DEWPOINT_INGRESS_KEY_PREVIOUS_ID` | none | Set only while the key rotates ([key rotation](key-rotation.md#rotating-the-ingress-key)). |
| `DEWPOINT_INGRESS_TRUSTED_PROXIES` | none | The proxies whose `X-Forwarded-For` ingress believes: addresses or networks. |
| `DEWPOINT_INGRESS_MAX_IN_FLIGHT` | 32 | Requests handled at once; more are answered 503 `busy`. |
| `DEWPOINT_INGRESS_ADDRESS_FAILURES` | 30 | Failed requests per address (an IPv6 /64) per minute before the address is answered 429. |
| `DEWPOINT_INGRESS_BODY_CAP` | 5 MiB | The largest body, in bytes; at most 5 MiB. |
| `DEWPOINT_INGRESS_BODY_DEADLINE_S` | 10 | Seconds a sender has to send the whole body. |

In Compose, `DEWPOINT_HOOKS_SUBNET` (in `.env`; `172.31.255.248/29` by default) is the `hooks` network's range,
which Compose gives to ingress as its trusted proxies. Change it if it overlaps one of the host's networks.

### Client addresses behind a proxy

An endpoint's allowlist and the per-address failure limit both need the sender's real address. Ingress takes it
from `X-Forwarded-For` only when the request comes from a trusted proxy.

- With Compose, `web` is that proxy, and it is already trusted. If another proxy sits in front of `web`, set
  `DEWPOINT_TRUSTED_PROXIES` in `.env` to that proxy's address, so `web` recovers the client's address from it.
- Running ingress behind a proxy of your own, set `DEWPOINT_INGRESS_TRUSTED_PROXIES` to exactly that proxy. Left
  empty, every sender appears as the proxy: allowlists stop working, and one sender's failures block all of them.
  Set wider than the proxy, a sender can choose its own address.

## Endpoints

A tenant's editors make endpoints in the web app, or through the API under `/api/v1/t/{tenant}`:

| | |
|---|---|
| `POST /webhook-endpoints` | Makes one. The answer holds its path and its secret, shown this once. |
| `GET /webhook-endpoints`, `GET /webhook-endpoints/{id}` | Settings and counters, never a secret. |
| `PATCH /webhook-endpoints/{id}` | Name, `enabled`, allowlist, tolerance, body limit, HMAC header names. |
| `POST /webhook-endpoints/{id}/secret` | A new secret, shown this once. |

How an endpoint authenticates and where its events' ids are never change: make another endpoint instead. Making an
endpoint needs the ingress key on the `api` service (503 `ingress_key_missing` without it).

### Authentication

- **Bearer** (the default): `Authorization: Bearer <token>`. Dewpoint makes the token and keeps only its digest.
- **HMAC**: the sender signs `<timestamp>.<raw body>` with HMAC-SHA256 under the secret. It sends the timestamp
  (Unix seconds) in `x-dewpoint-timestamp` and the hex signature in `x-dewpoint-signature`; both header names can
  be changed. A timestamp further than the tolerance (300 seconds by default, 60 to 900) from ingress's clock is
  refused.

Every authentication failure gets the same 401 with no body: an unknown or disabled endpoint, an address outside
the allowlist, a wrong token or signature.

**Mist.** A Mist webhook's own signature has no timestamp, so it can't use the HMAC scheme. Use a bearer endpoint
and give the Mist webhook the custom header `Authorization: Bearer <token>`. This has not yet been confirmed with a
delivery from a real Mist organisation.

### Events and their ids

The body is one JSON object, or, when the endpoint has an events pointer (such as `/events`), the array of objects
there: 1 to 500 events. A body is refused whole (400 `malformed`) when it isn't valid JSON of that shape, nests
deeper than 64 levels, repeats a key, or holds an event without a valid id.

Deduplication follows the endpoint's id source:

- `pointer`: each event's own id, at a JSON pointer;
- `header`: one id for the request, in a header;
- `none`: nothing is deduplicated. A sender that retries after losing the answer stores its events twice.

A repeated id with the same content is acknowledged and stored once. A repeated id with other content refuses the
whole request (409 `event_id_reused`).

### Responses

| Status | When | Sender should |
|---|---|---|
| 200 `{"accepted": n, "duplicates": d}` | stored | |
| 400 `malformed` | the body, as above | fix the body |
| 401, no body | authentication failed | fix the credentials or the allowlist |
| 408 | the body took longer than the deadline | retry |
| 409 `event_id_reused` | an id reused for other content | not retry |
| 413 `too_large` | past the endpoint's body limit (1 MiB by default, at most 5 MiB) | send less |
| 429 `rate_limited`, `Retry-After` | over a rate limit, or too many failures from this address | retry after the delay |
| 429 `quota_exceeded`, `Retry-After: 30` | the endpoint's or the tenant's pending events are at their limit | retry later |
| 429 `retained_full` | the stored events are at their limit, until retention deletes ended ones | retry much later |
| 503 `busy`, `Retry-After: 1` | too many requests in flight | retry |
| 503 `key_retired`, `Retry-After: 1` | the tenant's keypair was retired during the request | retry |
| 503 `unavailable` | the database is unavailable | retry |

A refused delivery leaves nothing in Dewpoint, and nothing replays it later: retrying is the sender's part. Check
how your sender retries before relying on it.

## Bindings

A binding ties an endpoint to a workflow of the same tenant: once per endpoint and workflow, at most 20 per
endpoint. Its filter is at most 8 clauses such as `{"pointer": "/type", "value": "ap_down"}`, all of which must hold
(equality on a string, an integer, a boolean or null). No filter matches every event.

Each matching binding queues one run, with the event as its input. An event the workflow's input schema refuses
becomes a `refused` run request.

## What becomes of an event

The dispatcher matches pending events, each tenant's oldest first, 50 a cycle. An event ends as:

- **`matched`**, with the number of runs it queued, or **`unmatched`** when no binding's filter held;
- **`dead`**, when it can never be matched (it doesn't decrypt, or isn't a JSON object), or after 5 failed
  attempts. Each is audited and logged as `inbound_event_dead`;
- **`cancelled`**, by a tenant admin.

Failures that aren't the event's own leave it pending:

- the tenant's key can't be read: retried after a minute, logged as `event_key_unavailable`;
- matching fails unexpectedly: retried after 1, 2, 4, 8, 16, then 30 minutes. The 7th failure in a row holds the
  event and logs `match_held`. See [items that keep failing](runs.md#items-that-keep-failing).

Tenant admins see and cancel events through the API, under `/api/v1/t/{tenant}`: `GET /webhook-endpoints/{id}/events`,
`GET /inbound-events/dead`, `POST /inbound-events/{id}/cancel`, `POST /webhook-endpoints/{id}/cancel-pending`.
`GET /inbound-usage` shows the tenant's pending and stored events against their limits.

## Limits

| Limit | Value |
|---|---|
| Events per request | 500 |
| Body | 1 MiB per endpoint by default, 5 MiB at most; 10 seconds to arrive |
| Per endpoint, rates | 20 requests a second (burst 100); 10 events a second (burst 1,000); 2 MiB a second (burst 10 MiB) |
| Per tenant, rates | 10 events a second (burst 5,000); 10 MiB a second (burst 50 MiB) |
| Pending events | 10,000 and 64 MiB per endpoint; 50,000 and 256 MiB per tenant |
| Stored events | 100,000 and 512 MiB per endpoint; 250,000 and 1 GiB per tenant |
| Bindings per endpoint | 20 |

The rates and limits are column defaults on `webhook_endpoints` and `tenant_event_counters`; there is no command
to change them.

The pending limits are backpressure, not a promise of throughput: one dispatcher matches at most 50 events a cycle,
and starts each tenant's runs within that tenant's slots ([runs](runs.md#the-dispatcher)). A sender faster than
that is held back by 429 answers.
