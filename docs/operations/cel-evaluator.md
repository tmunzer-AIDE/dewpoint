# The CEL evaluator

The `cel-evaluator` service evaluates the CEL expressions a workflow doesn't evaluate itself ("Runs as a separate
step" in the editor). It holds no secrets and has no network: the worker reaches it through a Unix socket on a
volume only the two mount.

An expression goes to the evaluator when publishing finds it too costly to run inline, or when, at run time, its
inputs pass the inline caps: a list or map over 200 entries, a string over 16 KiB, or more than 64 KiB of JSON. A
`filter` over more than 1,000 items goes there too, 1,000 at a time. Workflows over large lists therefore depend on
the evaluator.

The socket only works between containers on one host, so the evaluator runs with Docker Compose only.

## Settings

The evaluator reads only these, and refuses to start with any other variable beyond those the OS, the container
runtime and the Python base image set (`PATH`, `HOME`, `HOSTNAME`, `LANG`, …). Never pass it database, Temporal or
key settings.

| Setting | Default | |
|---|---|---|
| `DEWPOINT_CEL_SOCKET` | `/run/dewpoint-cel/cel.sock` | The socket it listens on. |
| `DEWPOINT_CEL_MAX_SLOTS` | none | Lowers the number of slots; never raises it. |
| `DEWPOINT_CEL_CGROUP` | `/sys/fs/cgroup` | Where it reads its limits. |
| `DEWPOINT_CEL_PROFILE` | none | When set, the profile the image must have: a start with another is refused. |

The worker has two:

| Setting | Default | |
|---|---|---|
| `DEWPOINT_CEL_SOCKET` | none | The evaluator's socket. A worker without it serves no evaluations. |
| `DEWPOINT_CEL_MAX_CONCURRENT` | 2 | Evaluations the worker sends at once: set it to the evaluator's number of slots. |

## What it refuses at start

It exits with status 2 and says why when:

- its environment holds an unexpected variable;
- its cgroup has no memory limit, or the limits leave less than one slot;
- it isn't on Linux (it relies on rlimits and cgroup v2);
- `DEWPOINT_CEL_PROFILE` is set and differs from the image's profile.

## Sizing

The evaluator reads its cgroup limits at start and derives its number of slots:

**N = min(CPUs, ⌊(memory limit − 256 MiB) / 264.25 MiB⌋)**, lowered by `pids.max − 8` and by
`DEWPOINT_CEL_MAX_SLOTS`.

- Each slot is one child process with 256 MiB of address space, 5 s of CPU, a 5 s wall-clock limit, 16 file
  descriptors and no file writes.
- At most N children run, with N more requests queued. Beyond that the answer is `busy`, which the worker retries.

Compose gives it 2 GiB, 2 CPUs and 14 pids: N = 2. For more concurrency give it more CPUs (up to 6 at 2 GiB), keep
`pids_limit` at N + 8 or more, and set the worker's `DEWPOINT_CEL_MAX_CONCURRENT` to N.

## Health

```bash
docker compose --project-directory deploy/compose exec cel-evaluator python -m dewpoint.apps.cel_evaluator --health
```

It exits 0 when the evaluator answers with this image's profile. Compose uses it as the health check, and the worker
starts only once it passes.

## Profiles

A profile names the CEL runtime build: currently `cel-cpp-0.1.3+dewpoint.1/fn-1/cls-1`, a patched `cel-expr-python`
0.1.3 built from `deploy/cel-runtime/`. One evaluator serves one profile. A request for another profile is refused
(`profile_mismatch`), and the step fails with `cel_profile_unavailable`. So does a step whose evaluation finds no
evaluator for `DEWPOINT_CEL_SCHEDULE_TO_START_S` (600 seconds by default, a worker setting).

## Outcomes

An evaluation ends in a value or in a recorded outcome, which fails the step and is never retried: `timeout`,
`cpu_limit`, `memory_limit`, `iteration_budget_exceeded`, `type_mismatch`, `evaluation_error`, `non_json_value`,
`output_too_large`, `input_too_large` or `evaluation_crashed`.

Only infrastructure failures are retried: the socket is unreachable, the connection drops, or the answer is `busy`.

Two outcomes come from the workflow, before anything is sent:

- `input_too_large`: the values an expression reads are over 1.75 MiB, Temporal's payload limit with a margin;
- `history_too_large`: a step's requests would take the run's history past 32 MiB (Temporal ends a run at 50 MiB).
