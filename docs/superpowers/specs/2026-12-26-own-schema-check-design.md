# Dewpoint's Own Check of a Value Against a Schema: Design

Status: approved by the owner on 2026-12-26. One point changed while planning: section 3's "nothing is kept from
a failed branch" has an exception for the seed check (see the plan's ruling 1). It replaces section 1 ("One bounded check") of
`2026-12-26-check-step-budget-design.md`; that document's sections 2 to 4 (one budget per validation, a budget per
run input, a limit on the type a step builds) stand.

## Why

The step budget was first built as a meter around the JSON Schema library. Three reviews in a row found work the
meter didn't see, each with the same root: the library writes every error as a full message that quotes the value,
keeps the messages of every failing branch of a choice, and sorts or compares whole values in native code.

| Review | Small input | Effect |
|---|---|---|
| 1 | 665-byte schema | 8 s on 0.6% of its budget |
| 2 | 1 KB schema, 34 KB value | 48 s and 873 MB of message text |
| 3 | 734-byte schema, one 1 MB text | 819 MB held in 0.17 s |

Dewpoint never shows those messages, because they quote values. Every caller reads only where a rule broke and which
rule. So the cost being metered is work that is thrown away.

## Goals

- Checking a value against a schema costs time and memory in proportion to steps, by reading the code: no message
  text, nothing kept from a failed branch.
- One check for every schema Dewpoint checks values against at validation and at run start: a workflow's own schemas,
  a child workflow's, and installed step types'.
- For every schema it accepts, it answers as the JSON Schema library does: the same places, the same rules.

Not goals: a general JSON Schema implementation; checking a step's output in the worker (stays on the library);
asserting `format` (not asserted today at these sites).

What would make this a failure: a value that the library accepts is refused, or the reverse, for a schema both read.

## Approaches

- **A. Keep metering the library.** Tried: five rounds of charges and three reviews, without converging.
- **B. Our own check for the keywords Dewpoint's schemas use.** Chosen by the owner for design. An error is a place
  and a rule. Each keyword is a few lines whose cost is visible.
- **C. The library's traversal with our own keyword functions.** Fewer lines than B, but the library still builds
  validators, resolvers and error objects with paths per level, which is where two of the costs came from. B is not
  much larger and has no hidden part.

## Design

### 1. What a schema may hold

Measured on the 300-odd installed step types and on the schemas Dewpoint generates (a start form, a CSV's rows), the
keywords in use are:

`type`, `enum`, `const`, `properties`, `required`, `additionalProperties`, `propertyNames`, `items`, `minItems`,
`maxItems`, `uniqueItems`, `minLength`, `maxLength`, `pattern`, `minimum`, `maximum`, `minProperties`,
`maxProperties`, `allOf`, `anyOf`, `oneOf`, `not`, `$ref`, `$defs`.

The check supports those, plus the ones a workflow author is likely to write and that cost nothing special:
`prefixItems`, `contains`, `minContains`, `maxContains`, `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf`,
`if`, `then`, `else`, `dependentRequired`, `dependentSchemas`.

Read and ignored, as annotations: `title`, `description`, `default`, `examples`, `deprecated`, `readOnly`,
`writeOnly`, `$comment`, `format`, `$schema` at the root when it names 2020-12, and any `x-` key.

Everything else is unsupported: `unevaluatedProperties`, `unevaluatedItems`, `patternProperties`, `$id`, `$anchor`,
`$dynamicRef`, a nested `$schema`, keywords of older drafts, and names the check doesn't know.

A workflow's own schema is further limited, as today and as decided: no `pattern` (a regular expression can take
exponential time) and no `uniqueItems`.

### 2. Is this schema one the check reads

One linear function answers for a schema: each unsupported keyword, by place, and each supported keyword whose value
has the wrong form (a `required` that isn't a list of names, a `type` that names no type). It replaces, for a
workflow's own schemas, the library's own check of the schema, which has the costs listed above when the schema is
the value being checked. Its findings are the existing diagnostics `settings.unsupported_keyword` and
`settings.invalid_schema`, by place and keyword, never quoting a value.

An installed step type's schema is checked the same way when the step type is registered, in addition to today's
checks. If one uses a keyword outside the list, registration says so; none does today.

### 3. Checking a value

`errors(schema, value, budget, limit=100)` yields problems, each with what callers read today and nothing else: the
place in the value, the keyword, the keyword's own value, and the value at that place by reference. No text is built.

- A choice (`anyOf`, `oneOf`), `not`, `if` and `contains` only ask whether a branch fits. A branch stops at its first
  problem and nothing is kept from it. `oneOf` stops at the second branch that fits.
- `uniqueItems` gives each item a canonical key and uses a set: linear, where the library compares pairs.
- Equality (`const`, `enum`, `uniqueItems`) follows JSON Schema: `1` equals `1.0`, `true` doesn't equal `1`.
- Depth is counted, not left to Python's stack: past a fixed depth the check stops as too costly.

Steps: one for each schema applied to a value, one for each keyword, and one for each element a keyword walks or
compares. All of it is this module's own loops, so the count is the work.

When the steps run out the check raises, as in the approved design. A problem already found is still a problem: a
caller that has one knows the value doesn't fit.

### 4. Agreement with the library

A test with a fixed seed generates schemas within the supported set and values, and compares the check with the
library: the same value fits or doesn't, and the same (place, keyword) pairs are reported, with the library's as the
reference. The generators written by the three reviews are its starting point. Where the two differ on purpose it is
listed in the test: the check reports "no branch fits" without the branches' own problems, and stops at 100.

The existing wording of problems (`schema_messages.explain`, the run input's reasons, the seed check) reads the same
fields from the new problem as it read from the library's error, so messages shown to people don't change.

### 5. Budgets

As approved: 1,000,000 steps for one validation of a draft; for a run's input, a budget that grows with the input and
is capped. The per-value figure and the cap are set from measurement with the new check, by the rule already used:
the largest ordinary input (a CSV at the caps) spends at most half its budget, and the cap is twice what it spends.
They will be lower than the meter's 160 per value and 11 million, since no message is paid for.

The limit on a type a step builds (100,000 parts) and the refusal of a run input's integers outside 64 bits stand.

### 6. What is removed

`engine/bounded.py`, the meter built in task 1, is not kept: nothing on these paths calls the library any more. Its
tables of ordinary inputs and its costly shapes become tests of the new check.

## Calls I made, to confirm when reading

1. One check for step types' schemas too, so there is no second engine. They keep `pattern` and `uniqueItems`; a
   workflow's own schemas don't.
2. `format` stays an annotation.
3. A choice reports "no branch fits" and not why each branch failed. The editor shows that sentence today.
4. The schedule check keeps its own narrower check and budget; the worker's check of a step's output stays on the
   library.
5. The 12 extra keywords of section 1 are included now, so a schema an author would reasonably write isn't refused.

## Left to the builder

- The module's layout and names; how depth is counted; the canonical key for `uniqueItems`.
- The exact budget figures, from the measurement in section 5.
- Which existing tests of wording need a problem built by hand instead of a library error.
