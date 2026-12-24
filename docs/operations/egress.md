# Outbound network access

Workflow steps reach the network only from the `worker` service, and only through Dewpoint's egress guard. The `api`
service uses the guard too, for [agents' descriptions](#agents-descriptions) only. This page says what the guard
allows, which hosts a firewall must let the services reach, how to open a private network, and the rate limits applied
per connection.

## What the guard does

1. **It resolves the destination and checks every address.** If any address isn't a public one, the destination is
   refused, unless an allowlist entry covers that address. Not public: loopback, private, link-local, CGNAT and the
   other special-purpose ranges; multicast and reserved addresses; and the IPv6 forms that wrap an IPv4 address
   (IPv4-mapped addresses are checked as the IPv4 address they carry; IPv4-compatible, 6to4, Teredo and NAT64
   addresses are refused even when the IPv4 address is public).
2. **It connects to the address it checked,** so a later DNS change can't redirect the request. TLS is still
   verified against the host name.
3. **It ignores proxy, certificate and netrc settings** in the environment.
4. **Plain-text traffic needs an allowlist entry:** plain `http`, plain TCP and UDP go only to addresses an entry
   covers, public or not.
5. **Redirects** are followed only by steps built to, and only to the same origin.
6. **Limits:** a response is at most 10 MiB; a connection is given 5 seconds to open.

A deployment that reaches IPv4 only through NAT64 needs an allowlist entry per translated destination
(`64:ff9b::808:808/128`). An entry for the whole NAT64 prefix would reach every IPv4 address the translator reaches,
private ranges included.

## What to allow through a firewall

| Connection type | Hosts | Port |
|---|---|---|
| Mist | the cloud's `api.` host and its `api-ws.` host (for example `api.mist.com` and `api-ws.mist.com`) | 443 |
| Slack | `hooks.slack.com` | 443 |
| Teams | the host of the Teams Workflows URL (`….logic.azure.com` or `….api.powerplatform.com`) | 443 |
| Google Chat | `chat.googleapis.com` | 443 |
| Webhook | the receiver's host | the URL's port |
| Email | the SMTP server | 587 (STARTTLS) or 465 (TLS); 25 for an allowlisted relay |
| Syslog | the receiver | 6514 (TLS), 514 (UDP), or the port set |
| PagerDuty | `events.pagerduty.com` (US) or `events.eu.pagerduty.com` (EU) | 443 |
| ServiceNow | the instance's host | 443 |
| HTTP API | the base URL's host | the base URL's port (443, or 80 for `http://`, when none is written) |

## Agents' descriptions

The `api` service makes one kind of outbound request of its own. When a person [connects an AI agent](agents.md), it
fetches the agent's description (its Client ID Metadata Document) from the HTTPS address the agent gives as its
`client_id`. The request goes through the same guard, with stricter rules:

- public addresses only: no allowlist entry applies, not even one for every tenant;
- no redirect is followed;
- 5 seconds in all, and 64 KiB at most.

A description is kept in memory for as long as its cache headers say: 5 minutes when they say nothing, a day at most.

In a restricted network, let the `api` service resolve and reach the host of each agent's `client_id`, on the port of
the `client_id`: 443 unless written. The consent page shows that host as "Published by". When it can't be reached,
nobody can connect that agent; agents already connected keep working.

## Notes per connection type

**Mist.** Device utilities read a command's output over a websocket, to the `api-ws.` host of the connection's
cloud. A step can't choose the URL, and plain `ws://` isn't possible.

**Slack, Teams, Google Chat, webhook.** The webhook's URL is the connection's secret. Only `https` URLs of each
service's documented form are accepted (Slack: `https://hooks.slack.com/services/…`; Teams: a Workflows URL whose
trigger accepts "Anyone"; Google Chat: a space's webhook URL). Nothing is posted to test a connection: a wrong URL
fails at its first send. A send that may have arrived (a 429, a 5xx, no answer) ends `outcome_unknown` and is not
retried automatically.

**Email.** `starttls` requires the server to offer STARTTLS; `tls` is TLS from the first byte; `none` works only
to an allowlisted address, and never with a password. TLS is 1.2 or later, and the certificate is checked against
the server's name. Sign-in is PLAIN or LOGIN. Verifying a connection connects, secures and signs in, and sends no
mail. A message goes to 1 to 50 recipients. A session lasts at most 120 seconds.

**Syslog.** `tls` (the default), `udp` or `tcp`. UDP and TCP are plain text: the receiver needs an allowlist entry.
There are no client certificates. A message is at most 2,048 bytes over UDP and 8,192 over TCP and TLS, and is cut
to fit. Syslog has no acknowledgement: a sent message was handed over, not necessarily received.

**PagerDuty.** The connection holds the integration key of a service's Events API v2 integration. Nothing is sent
to test a connection, since any event would page someone. A retried trigger carries the same `dedup_key`, so it
joins the alert it opened.

**ServiceNow.** The connection names the instance (`https://<instance>.service-now.com` or its custom URL) and
holds a REST API key, sent as the `x-sn-apikey` header. A ServiceNow admin sets the key up:

1. activate the plugin "API Key and HMAC Authentication" (`com.glide.tokenbased_auth`);
2. create an inbound authentication profile of the API Key type whose parameter is the `x-sn-apikey` header, with
   no prefix;
3. create a REST API Key record tied to an integration user: its token is the connection's key;
4. create a REST API Access Policy for the Table API that names that profile.

The user needs the roles to create, update and resolve incidents (`itil` or `sn_incident_write`), and to read and
write an incident's `correlation_id`. Verifying the connection reads one incident and reports `invalid_key` (401),
`no_table_access` (403), `unexpected_answer`, `unexpected_status` or `unreachable`.

**HTTP API.** A general connection for an API that has no connection type of its own. It names a base URL
(`https://`, a lowercase host name or IPv4 address, an optional port and path, with no user, query or fragment) and,
optionally, one authentication header: the header's name is stored with the connection, its value is the secret.
For a bearer token, name the header `Authorization` and enter `Bearer <token>` as the value; for an API key, name
the header the API expects (`X-API-Key`) and enter the key. The name can't be a header the client sets itself
(`Host`, `Content-Length`, `Transfer-Encoding`, `Connection` and the like) nor a method-override header. A
connection with neither a header nor a value sends no credentials; one with only one of the two is refused at its
first use. A `http://` base URL works only to an address on the allowlist below. There is no verify: no request
proves an unknown API accepted the credentials, so a wrong header fails at the first step (`http.unauthorized`).
Changing the base URL asks for the header's value again, so a stored value never follows to a host its writer did
not choose; a connection without authentication stores none, and its base URL changes without one.

Two steps use it. "HTTP GET" reads: a 408, 425, 429, 5xx or a lost answer is retried. Neither step follows a
redirect (a read fails `http.redirected`): one could lead outside the base URL's path with the connection's header. "HTTP request" sends a POST, PUT, PATCH or DELETE with an optional JSON body
of at most 1 MiB: once it may have arrived it is never retried, and ends `outcome_unknown` (after a 4xx too, with
the 4xx's code). A step's path is added to the base URL's path and can't leave it. Headers written in a step are
stored with the workflow in the clear: a secret belongs in the connection's header. The step's output is the
answer's status, content type and body (parsed when the answer says it's JSON, else text); other response headers
aren't kept. An answer over 1 MiB fails the step (`http.response_too_large`). A 4xx fails with a code that names
the status (`http.not_found`, `http.unauthorized`, `http.forbidden`, …, `http.refused` for the others) and never
shows the answer's body.

## The allowlist

An allowlist entry lets plugins reach a private network. Run the commands as a database login of the
`dewpoint_admin` role (the `admin` function of [key rotation](key-rotation.md#running-the-commands) does). Every
change is audited.

```bash
dewpoint platform egress add 10.20.0.0/16 --tenant <tenant-uuid> --ports 8443 --note "internal relay"
dewpoint platform egress add fd00:1234::/32 --every-tenant --ports 8000-8100
dewpoint platform egress list
dewpoint platform egress remove <entry-id>
```

- **Scope.** An entry is for one tenant (`--tenant`) or, explicitly, for all (`--every-tenant`).
- **Network.** Written exactly, with no host bits set. It can't cover every address.
- **Ports.** `--ports` limits the entry to one port or a range. Without it the entry covers any port.
- **Effect.** The guard reads the allowlist at each connection, so a removal applies to the next one.
- `remove` exits 1 when there is no such entry.

## Rate limits

Each request through a connection takes a token from every rate scope of its connection type. Scopes are kept per
tenant, so connections that share a credential share a budget.

| Scope | Per | Burst | Then |
|---|---|---|---|
| `mist.token`, `mist.org` | Mist token, and Mist organisation | 50 | 1.25 a second |
| `mist.stream` | Mist token, for websockets opened | 50 | 0.5 a second |
| `slack.tenant` | tenant | 3 | 1 a second |
| `teams.tenant` | tenant | 5 | 20 in 300 seconds |
| `google_chat.space` | Google Chat space | 1 | 1 a second |
| `webhook.host` | receiver's host | 5 | 1 a second |
| `email.server` | SMTP server | 5 | 1 a second |
| `pagerduty.integration` | integration key | 20 | 100 a minute |
| `servicenow.key` | API key on an instance | 10 | 2 a second |
| `http.base_url` | HTTP API base URL | 5 | 1 a second |

Syslog has none.

- **No token available.** The step waits up to 10 seconds, then fails with `cooldown`, having sent nothing.
- **The provider answers with `Retry-After`.** That scope is blocked for every run of the tenant, for up to an hour.
- **Seeing a block.** `GET /api/v1/t/{tenant}/connections/{id}` lists each blocked scope and when its block ends.
