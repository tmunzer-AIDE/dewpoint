# The audit log and its anchors

Dewpoint records administrative changes (accounts, tenants, connections, workflows, keys, retention sweeps) in an
audit log. The log is a hash chain per scope: the platform's, and one per tenant. Each entry's hash covers the entry
before it, and the database refuses updates, deletes and truncation of the log.

A hash chain alone doesn't stop someone who controls the database from rewriting all of it. So the dispatcher signs
each chain's newest entry (its head) to a file outside the database: the anchors' file. A rewritten database no longer
matches the anchors.

## How it runs

The dispatcher signs the heads when it starts and then every `DEWPOINT_AUDIT_ANCHOR_INTERVAL_S`. It appends one
signed JSON line per head to the anchors' file and records the anchor in the database. A pass that fails is logged
(`audit_anchor_failed`, with the error's type) and tried again an interval later; the dispatcher keeps running.

| Setting | Default | |
|---|---|---|
| `DEWPOINT_AUDIT_SIGNING_KEY_B64` | none | The Ed25519 private key that signs anchors: 32 raw bytes in base64 (`openssl rand -base64 32`). `setup.sh` generates it. |
| `DEWPOINT_AUDIT_ANCHOR_PATH` | none | The anchors' file. In Compose: `/anchors/anchors.jsonl`, on the `anchors` volume. |
| `DEWPOINT_AUDIT_ANCHOR_INTERVAL_S` | 900 | Seconds between passes, from 10 to 1800. |

Only the dispatcher needs these settings. Without the first two it logs `audit_anchor_failed` at each pass and
anchors nothing.

## Copy the anchors off the host

An anchors' file kept beside the database proves nothing against someone who can rewrite both. Copy it regularly to
a place the database's administrators can't write: another host, or storage that keeps versions.

```bash
docker compose --project-directory deploy/compose cp dispatcher:/anchors/anchors.jsonl ./anchors.jsonl
```

The file is append-only: a later copy starts with the same lines as an earlier one. A copy that doesn't is evidence
of a rewrite.

Keep one signing key for the life of the file. `audit verify` checks every line against the configured key, so lines
signed with another key are reported as `bad anchor signature`.

## Commands

Run them where the signing key and the anchors' file are: in Compose, the `dispatcher` container.

```bash
docker compose --project-directory deploy/compose exec dispatcher dewpoint audit verify
docker compose --project-directory deploy/compose exec dispatcher dewpoint audit freshness --max-age-minutes 30
docker compose --project-directory deploy/compose exec dispatcher dewpoint audit anchor
```

| Command | What it does | Exit |
|---|---|---|
| `dewpoint audit verify` | Recomputes every chain from its first entry and checks it against every line of the anchors' file. | 0 when all match; 1 on any problem, each printed on its own line; 2 when the key or the path isn't set |
| `dewpoint audit freshness` | Checks that no audit entry older than `--max-age-minutes` (30 by default) lacks an anchor recorded in the database. It doesn't read the file. | 0 when fresh; 1 otherwise |
| `dewpoint audit anchor` | One anchoring pass by hand, the same the dispatcher makes. | 0, with the number of heads anchored; 2 when the key or the path isn't set |

`audit freshness` is the dispatcher's health check in Compose: the container is `unhealthy` when anchoring has been
stuck for 30 minutes. Alert on it.

To verify against the copy kept off the host, run `audit verify` with `DEWPOINT_AUDIT_ANCHOR_PATH` naming the copy,
the signing key, and a database login of the `dewpoint_engine` or `dewpoint_admin` role.

## What `audit verify` reports

| It prints | Meaning | What to do |
|---|---|---|
| `no external anchors found` | The file is missing or empty. | Check the path and the volume. A new deployment anchors on the dispatcher's first pass. |
| `<scope>: chain broken at seq <n>` | An entry of the log doesn't match its hash, or the one before it. | Treat it as tampering or corruption: compare with a backup and with the off-host anchors. |
| `<scope>:<seq>: bad anchor signature` | A line of the file wasn't signed by the configured key. | Check that the key is the one the file was written with. Otherwise the file was altered. |
| `<scope>:<seq>: anchored row missing` | The file anchors an entry the database no longer has. | The log was truncated or the database restored from an older backup. |
| `<scope>:<seq>: hash mismatch with external anchor` | The entry changed after it was anchored. | As for a broken chain. |
| `<scope>: rows up to seq <n> older than 1:00:00 are not anchored` | Entries older than an hour have no anchor in the file. | Anchoring is stuck: read the dispatcher's log for `audit_anchor_failed`, and check the file is writable. |

After a database restore from a backup older than the newest anchors, `anchored row missing` is expected for the
entries the restore lost. Keep the old anchors' file as the record, and start a new file.
