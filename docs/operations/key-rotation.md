# Key rotation

Dewpoint encrypts stored secrets in two layers:

- **Data keys.** One per tenant, plus one platform key for users' TOTP secrets. A tenant's data key encrypts its
  connections' secrets (such as Mist API tokens), every payload its runs exchange with Temporal, and the run values
  stored for it. A tenant gets its key when it is created.
- **The key-encryption key (KEK)** wraps every data key. It comes from `DEWPOINT_KEK_B64`, with its id in
  `DEWPOINT_KEK_ID`, and is never stored in the database. The `api`, `worker` and `dispatcher` services hold it.

Two more keys:

- **the ingress key** (`DEWPOINT_INGRESS_KEY_B64`) seals webhook endpoints' secrets, for the `api` and `ingress`
  services;
- **each tenant's inbound keypair**, to which ingress seals the webhook events it stores.

Losing the KEK makes every stored secret unreadable. Keep `deploy/compose/.env` in a safe place.

## Running the commands

Key commands need a database login of the `dewpoint_admin` role, and the keys. With Compose, this shell function
runs a command in a one-off `api` container as that login:

```bash
cd deploy/compose
admin() (
  . ./.env
  export DEWPOINT_DATABASE_URL="postgresql+asyncpg://dewpoint_admin_login:${DEWPOINT_ADMIN_DB_PASSWORD}@postgres/dewpoint"
  docker compose run --rm -e DEWPOINT_DATABASE_URL -e DEWPOINT_TEMPORAL_ADDRESS=temporal:7233 api "$@"
)
admin dewpoint keys status
```

The examples below use it. After editing `.env`, run `./deploy/compose/setup.sh` again: it restarts the services
whose settings changed.

## Rotating the KEK

A rollout in four phases. Finish each one on every process that holds the KEK before starting the next.

| Phase | In `.env` | Why |
|---|---|---|
| **A. Distribute** | `DEWPOINT_KEK_B64`/`_ID` = old; `DEWPOINT_KEK_PREVIOUS_B64`/`_ID` = new | Every process can read what the new key wraps before any process writes with it. |
| **B. Switch** | `DEWPOINT_KEK_B64`/`_ID` = new; `DEWPOINT_KEK_PREVIOUS_B64`/`_ID` = old | New data keys are wrapped with the new key; older ones stay readable. |
| **C. Rewrap** | as B; run `dewpoint keys rewrap` | Moves every data key to the new KEK, in committed batches. Run it again until it prints `rewrapped 0`. |
| **D. Retire** | `DEWPOINT_KEK_B64`/`_ID` = new; no previous key | Only after `dewpoint keys status` shows no line for the old id and exits 0. |

```bash
openssl rand -base64 32                     # the new key; give it an id never used before, such as env-2
admin dewpoint keys status                  # before: env-1=42
admin dewpoint keys rewrap --batch-size 100 # phase C
admin dewpoint keys status                  # after: env-2=42, exit 0
```

`dewpoint keys status` prints the number of data keys per KEK id. It exits 3 when a data key is wrapped by a KEK
the configuration lacks: those keys can't be read. Never reach phase D in that state.

`dewpoint keys rewrap` refuses (exit 2) unless a previous key is configured.

To roll back during A or B, put the previous phase's settings back. After C, run the phases again with the two keys
exchanged.

## Rotating a data key

```bash
admin dewpoint keys rotate-dek --tenant <tenant-uuid>
admin dewpoint keys rotate-dek --platform
```

New writes use the new version. What the older versions encrypted stays readable: they are kept. Processes cache a
tenant's key for up to 5 minutes, so they switch to the new version within that time.

### Re-encrypting and retiring an older version

```bash
admin dewpoint keys reencrypt --tenant <tenant-uuid>                      # or --all, or --platform
admin dewpoint keys retire --tenant <tenant-uuid> --version 1             # a dry run: prints every check
admin dewpoint keys retire --tenant <tenant-uuid> --version 1 --confirm   # deletes the version if all pass
```

`keys reencrypt` seals every stored record under an older version again under the active one: connection secrets,
run inputs and stored step values, CSV uploads and mappings, schedule inputs, inbound keypairs' private keys
(`--platform`: users' TOTP secrets). Wait 5 minutes after the rotation, then run it until every count is 0.

`keys retire` prints each check as `yes` or `no`, and deletes the version, audited as `keys.retire`, only with
`--confirm` and when all pass:

| Check | Passes when |
|---|---|
| `not_active` | it isn't the active version |
| `payload_floor` | enough time has passed since the next version was made for Temporal to have dropped every payload sealed under this one: 5 minutes, plus twice the longest `DEWPOINT_MAX_RUN_DURATION_DAYS` the dispatcher ever ran with, plus the Temporal namespace's retention |
| `open_runs` | no run that started before the next version reached every process is still running |
| `records` | no stored record names it (`keys reencrypt` is done) |
| `digests` | no run request's or CSV upload's idempotency digest was made with it; these go with retention |
| `schedule_actions` | every schedule is synced to Temporal and none still names it |
| `legacy_ticks` | the version was made after the database was created: always, on a database created by this release |

A platform key version checks `not_active` and `records` only.

| Exit | |
|---|---|
| 0 | retired, or a dry run in which every check passes |
| 1 | a dry run found a check failing |
| 4 | `--confirm` found a check failing; nothing was deleted |
| 2 | wrong arguments, or the configured Temporal namespace isn't the one this deployment recorded |

Retiring a tenant's version reads the namespace's retention from Temporal, so the command must reach it
(`DEWPOINT_TEMPORAL_ADDRESS`). When it can't, `payload_floor` fails.

## Rotating a tenant's inbound keypair

Webhook events are stored sealed to the tenant's keypair. Its private key is sealed under the tenant's data key.

```bash
admin dewpoint keys rotate-event-key --tenant <tenant-uuid>   # events received from now on are sealed to the new one
admin dewpoint keys retire-event-keys --all                   # or --tenant <tenant-uuid>
```

`retire-event-keys` deletes the older keypairs no stored event names, once a newer one has existed for 10 minutes.
The newest is never deleted. An older keypair therefore goes once retention has deleted the events sealed to it.

A delivery that arrives sealed to a keypair retired a moment before is answered 503 `key_retired` with
`Retry-After: 1`; the sender's retry is sealed to the newest.

## Rotating the ingress key

The same four phases as the KEK, on the `api` and `ingress` services:

| Phase | In `.env` | |
|---|---|---|
| **A. Distribute** | `DEWPOINT_INGRESS_KEY_B64`/`_ID` = old; `DEWPOINT_INGRESS_KEY_PREVIOUS_B64`/`_ID` = new | Both services can open secrets sealed under the new key. |
| **B. Switch** | current = new; previous = old | New secrets are sealed under the new key. |
| **C. Reseal** | as B; run `dewpoint keys reseal-ingress` | Seals every endpoint's secrets again under the new key. Signatures keep verifying. Run it again until it reports 0. |
| **D. Retire** | current = new; no previous key | Only after `dewpoint keys ingress-status` shows no line for the old id and exits 0. |

```bash
admin dewpoint keys reseal-ingress
admin dewpoint keys ingress-status
```

`keys ingress-status` exits 3 while any secret is sealed under a key the configuration lacks. `keys reseal-ingress`
refuses (exit 2) unless a previous key is configured.

## Backups

A database backup can only be read with the KEK that wrapped its data keys when it was taken. Keep a retired KEK,
with its id, for as long as you keep backups from its time.
