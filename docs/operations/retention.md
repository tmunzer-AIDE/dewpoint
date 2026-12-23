# Retention

Each tenant keeps its runs, run requests and webhook events for its retention period. Past the cutoff, the data
leaves every read of the API at once, and the retention sweep deletes it within the next passes.

## A tenant's retention

`runs_days` is 30 unless the tenant's admins set it, from 1 to 365 days. It is set in the web app under Settings →
Data retention, or through the API:

| | |
|---|---|
| `GET /api/v1/t/{tenant}/retention` | `{"runs_days": n, "min_days": 1, "max_days": 365, "default_days": 30}`, with the `tenant.view` permission |
| `PUT /api/v1/t/{tenant}/retention` | `{"runs_days": n}`, with `tenant.manage`; audited as `tenant.retention.update`; 422 outside 1 to 365 |

The cutoff is reckoned on the database's clock:

- a run and its sub-runs are past it `runs_days` after the root run ended;
- a request that ended without starting (cancelled, refused, dead), `runs_days` after it ended;
- a webhook event that ended (matched, unmatched, cancelled, dead), `runs_days` after it ended.

Nothing that hasn't ended is ever past the cutoff: a running run, a queued or starting request, a pending event.

## What the API stops showing

At the cutoff, whether or not the data is deleted yet:

- the runs list leaves out runs and requests past it;
- a run's, a sub-run's or a request's detail answers 404, with its steps and its CSV record;
- a re-run with the original input answers 410 `input_not_retained`; a re-run with new input still works;
- an endpoint's events and the dead events list leave out events past it.

A longer retention shows again whatever the sweep hasn't deleted yet.

An idempotency key lives as long as its request is stored. A retry of a start under its key admits nothing new
while the request is stored; past the cutoff it answers 410 `request_not_retained`. Once the sweep deletes the
request, the key is free and a retry under it admits a new run. Don't retry under a key older than the tenant's
retention.

## The sweep

The dispatcher sweeps when it starts and then every `DEWPOINT_RETENTION_INTERVAL_S`. A sweep that fails is logged
(`retention_failed`, with the error's type) and tried again an interval later.

| Setting | Default | |
|---|---|---|
| `DEWPOINT_RETENTION_INTERVAL_S` | 3600 | Seconds between sweeps, from 60 to 21,600. |
| `DEWPOINT_RETENTION_BATCH` | 100 | Rows, or run trees, deleted per transaction, from 1 to 10,000. |

One sweep runs at a time, under a database lock. It takes each tenant in turn, in batches that each commit, so a
sweep that stops resumes where it left. It deletes:

- a run tree past the cutoff, whole: its runs and their steps, its stored step values, and its request with its
  input;
- a request that ended without starting, with its input;
- a webhook event that ended, which frees its endpoint's and its tenant's retained-event counters;
- a draft snapshot no request or run names any more;
- an uploaded CSV once it expires, whether a start used it or not;
- a deleted schedule's record, once the dispatcher has removed its Temporal schedule.

Each tenant gets one audit entry per sweep, `retention.sweep`, with counts only. Each sweep is recorded in the
`retention_sweeps` table: its start and end, whether it succeeded, and its lag (how far past its cutoff the oldest
data still stored is). A sweep in which one tenant fails still sweeps the others and is recorded as unsuccessful.
Sweep records are deleted after 30 days.

To sweep by hand, in Compose:

```bash
docker compose --project-directory deploy/compose exec dispatcher dewpoint retention
```

It exits 0 if the sweep succeeded, and 1 if it failed or another sweep is running.

## What to watch

- The dispatcher's log for `retention_failed`.
- The newest row of `retention_sweeps`: alert when it is older than a few intervals, when `succeeded` is false, or
  when `lag_s` approaches a day.

## What retention doesn't reach

- **Temporal** keeps run histories (encrypted payloads, and ids) for its namespace's retention: 7 days as Compose
  creates the namespace. A tenant whose retention is shorter has histories that outlive its data.
- **The audit log** is never deleted.
- **Backups** keep deleted data until they expire.
