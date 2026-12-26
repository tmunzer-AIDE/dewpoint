# A Step Budget on Every Check Against a Tenant's Schema: Design

Status: approved by the owner on 2026-12-26; the built type's limit was raised from 10,000 to 100,000 parts while
planning (see section 4). Follows `docs/superpowers/plans/2026-12-25-schema-expansion-bound.md`.

## Why

A small draft, or a small run input, can still keep a worker busy for minutes. #167 refuses a schema whose references
multiply, but three shapes remain, measured by its review:

| Shape | Cost | Size |
|---|---|---|
| A type that applies itself twice to the same data | 6 s at 18 levels of data, doubling per level | 324 bytes |
| `unevaluatedProperties` beside nested `allOf` | 20 s at 16 levels | 794 bytes |
| Transform steps that each read the previous output twice | 15 s at 18 steps | 7 KB draft |

A fourth is polynomial but large: thousands of `allOf` branches checked against thousands of items (25 s measured).

The first two and the fourth are the JSON Schema library doing more work than the size of what it is given. No rule
on the schema's shape catches them, because the cost depends on the data. The third has no schema in it at all.
Anyone who can save and validate a draft can trigger them, an agent included; so can anyone who can start a run of a
published workflow whose schema is costly.

## Goals

- No check of a value against a schema runs unbounded: each stops after a known amount of work and says so.
- The bound counts work, not time, so the same input always gets the same answer.
- An ordinary draft and an ordinary input never meet the bound.

Not goals: cancelling a check that is running; a time limit; bounding the worker's check of a step's output against
its step type's schema (not tenant-written, and the data comes from the system the step called).

What would make this a failure: a legitimate run refused as too costly, or a draft that validates differently from one
day to the next.

## Approaches

- **A. A step budget on every check.** Chosen by the owner. One wrapper around the library counts each keyword it
  evaluates and stops at a budget. It covers the shapes above and whatever shape is found next.
- **B. Refuse the bad shapes in the schema.** Cheaper, but it doesn't cover large schema times large input, it needs
  position analysis (which already produced false refusals in #166), and each new shape reopens it.
- **C. A time limit in a process that can be killed.** Bounds everything, but is heavy, and the same input could pass
  or fail with the machine's load.

## Design

### 1. One bounded check

A new module `backend/src/dewpoint/engine/bounded.py`:

```python
class TooCostly(Exception): ...

class Budget:
    def __init__(self, steps: int) -> None: ...
    def spend(self) -> None: ...          # raises TooCostly once the steps are gone

def errors(schema, value, budget: Budget) -> Iterator[ValidationError]: ...   # the library's, each keyword a step
def fits(schema, value, budget: Budget) -> bool: ...
```

The validator is the library's Draft 2020-12 one, extended so that every keyword spends a step before it is evaluated,
as `apps/schedule_checks.py` already does for its own check. Nothing else about validation changes: same errors, same
order. The schedule check keeps its own narrower validator and budget.

Measured: about half a million steps a second; a 50-field form costs 103 steps, 10,000 rows of 10 columns 240,005.

### 2. Validating a draft

One budget of **1,000,000 steps for one validation**, shared by every check it makes: a variable's default, a step's
config against its type's schema, an assignment against the variables schema, a child workflow's input, a reference's
default against its type, and a draft step's seed values. An ordinary draft spends a few thousand.

When the steps run out:

- one error, `check.too_costly`, at the place being checked: "Checking this value against its schema takes too much
  work. Simplify the schema, or the value.";
- every later check of that validation is skipped, since it would stop at once, and the draft is invalid, so nothing
  is published or simulated;
- the scan for typed sensitive values is not one of these checks and still runs in full.

### 3. Starting a run

The input's check (`apps/inputs.py`, `reasons`) gets a budget of **100,000 steps plus 8 for each value in the input**
(each number, text, list and object counts as one). An ordinary check costs 1 to 3 steps a value; the largest CSV the
caps allow (5 MiB, about 870,000 cells) costs about 2.5 million and gets 7 million.

When the steps run out the start is refused, like an input nested too deep is today: reason `input_invalid`, with
"The run's input takes too much work to check against the workflow's input schema." The same function serves a
schedule's stored input and a child workflow's input, so both answer the same way: the schedule isn't saved, the step
that runs the child fails with that reason.

### 4. The type a step builds

Steps that read earlier outputs build their own output type from them; reading one twice doubles it. A step's output
type, and the workflow's declared outputs, are measured before they are built: the size of each type read is kept
beside it, so the measure is a sum. Over **100,000 parts**, the step gets one error, `step.output_too_large` ("This
step's output is made of too many parts to describe. Read fewer whole outputs, or pick the fields you need."), and its
output has no known type for the steps after it.

The limit is ten times a workflow schema's, because the largest step type installed (a Mist site's settings) already
describes its output in 2,358 parts, and a step may honestly gather several of those. Doubling still meets the limit
within six steps of one such output.

### What stays

- #167's rule on a schema's written-out size: it is cheap, and its message tells the person what to change.
- `ENGINE_ABI` 11: a workflow within the bounds validates and runs exactly as before. The checks at run time are in
  the API and in worker activities, not in replayed workflow code.

## Decisions already made by the owner

- Approach A.
- A run whose input is too costly to check is refused, not started unchecked.

## Calls I made, to confirm when reading

1. The three numbers: 1,000,000 steps per validation; 100,000 + 8 per value per input; 100,000 parts per built type.
2. One budget per validation, not per check: a draft has up to 2,000 values, and a budget each would allow 2,000
   times the work.
3. After the steps run out in a validation, the remaining checks are skipped, not run with a fresh budget.
4. The schedule check keeps its own budget and validator.
5. The worker's check of a step's output against its step type's schema is left unbounded.

## Left to the builder

- Where each of the six checks takes its budget from, and the exact field each `check.too_costly` names.
- How a type's size is kept beside it.
- Tests: each shape above, counted in steps, never in seconds; an ordinary draft and the largest CSV stay well under
  their budgets; the same input twice gives the same answer.
