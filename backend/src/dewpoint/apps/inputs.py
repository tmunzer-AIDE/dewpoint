# SPDX-License-Identifier: Apache-2.0
"""Claiming a run's input before it starts. One function validates the input against the version's input schema, then
splits it: what's too large becomes claims owned by the run, and the strings at the positions the schema marks
`x-sensitive` seed the run tree's secret index. What's left is the envelope the start carries, with handles in place
of claims.

An input that doesn't match its schema is refused with the places and rules it breaks, never a value nor a key the data
supplied (a map's key can be a secret, and a sub-flow's refusal is an activity result: history); one that holds the
handle marker is refused: data from outside never crosses into a run as a handle."""

import asyncio
import math
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dewpoint.core.claims import secret_index
from dewpoint.core.claims import service as claims
from dewpoint.core.claims.cipher import ClaimCipher
from dewpoint.core.claims.secret_index import SECRET_INDEX_LIMIT
from dewpoint.core.crypto.keys import KeySource
from dewpoint.engine.graph.csv import INT_MAX, INT_MIN
from dewpoint.engine.graph.model import MAX_DEPTH
from dewpoint.engine.graph.schemas import without_nested_dialects
from dewpoint.engine.handles import ClaimRef, contains_marker
from dewpoint.engine.runtime.projection import Locations, location
from dewpoint.engine.schema_check import Budget, NotRead, Problem, TooCostly, errors, input_budget
from dewpoint.engine.sensitive import marked_positions, strings_at
from dewpoint.engine.split import Split, split

FORGED = "The run's input holds the reserved key `$claim`, which only Dewpoint writes."
RESERVED_INPUT = "The run's input holds `rows` or `row_count`, which only a CSV upload supplies."
_REASONS = 5  # an input that breaks more rules is told about the first ones
_PLACE_CHARS = 300  # a told place's length at most: a name the schema gives may be long
TOO_DEEP = f"The run's input nests deeper than {MAX_DEPTH} levels."
TOO_DEEP_TO_CHECK = "The run's input is nested too deeply to check against the workflow's input schema."
NOT_FINITE = "The run's input holds a number that isn't finite: NaN and infinity aren't valid JSON."
NOT_INT64 = "The run's input holds a whole number outside the range a workflow can use."
# Characters of the places a request keeps as sensitive (its marks record): each repeats the names above it, so many
# sensitive values under a long name are far more text than the input, kept and loaded for every read-back.
MAX_MARKS_TEXT = 1024 * 1024
TOO_COSTLY_TO_CHECK = "The run's input takes too much work to check against the workflow's input schema."
SCHEMA_NOT_READ = "The workflow's input schema can't be read; publish the workflow again."


def nests_too_deep(value: Any, *, handles: bool = False) -> bool:
    """Whether `value` nests objects and arrays deeper than the engine's limit for a document (`MAX_DEPTH`), its own
    value the first level, as a workflow document and a webhook body are counted (issue #88). Iterative: no recursion
    limit decides, so it runs before anything that recurses through the input. `handles`: a run's value, whose handles
    count as the leaves they stand for (what one expands to is bounded where it's resolved); an input from outside
    holds none (the marker is refused), and a handle there counts as an object."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if handles and ClaimRef.of(current) is not None:
            continue
        if isinstance(current, Mapping):
            children: Any = current.values()
        elif isinstance(current, list | tuple):
            children = current
        else:
            continue
        if depth > MAX_DEPTH:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def holds_non_finite(value: Any) -> bool:
    """Whether `value` holds NaN or an infinity, which Python's JSON parser, and so a request's body, accepts (`NaN`,
    `Infinity`, or a number past a float's range) and JSON can't hold: the idempotency digest's canonical JSON, the
    claims and Postgres JSONB refuse it. Iterative, like `nests_too_deep`."""
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, float):
            if not math.isfinite(current):
                return True
        elif isinstance(current, Mapping):
            stack.extend(current.values())
        elif isinstance(current, list | tuple):
            stack.extend(current)
    return False


def holds_past_int64(value: Any) -> bool:
    """Whether `value` holds a whole number outside 64 bits, which a workflow's expressions can't hold. True and false
    aren't numbers, and a float is never one, however large. Iterative, like `nests_too_deep`."""
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, int):  # true and false are 1 and 0 here: within the range
            if not INT_MIN <= current <= INT_MAX:
                return True
        elif isinstance(current, Mapping):
            stack.extend(current.values())
        elif isinstance(current, list | tuple):
            stack.extend(current)
    return False


INPUT_INVALID = "input_invalid"


class InputRefusedError(Exception):
    """`reasons`: what to tell the caller, places and rules only; `reason`: its code (engine 2b spec §9)."""

    def __init__(self, reasons: list[str], reason: str = INPUT_INVALID) -> None:
        super().__init__("; ".join(reasons))
        self.reasons, self.reason = reasons, reason


def _place(p: Problem, schema: Mapping[str, Any], places: Locations, budget: Budget) -> str:
    """Where `p` is, as it is told: cut past _PLACE_CHARS. Its whole text is written first, and paid for."""
    where = location(p.path, schema, places=places, spend=budget.spend)
    budget.spend(len(where) // 64)
    return where if len(where) <= _PLACE_CHARS else where[: _PLACE_CHARS - 1] + "…"


def reasons(schema: Mapping[str, Any], value: Any, budget: Budget | None = None) -> list[str]:
    """Why `value` doesn't match `schema`: each place, as far as the schema declares it (`projection.location`: a key
    the data supplied shows as `*`), and the rule it breaks; never what's there. Ordered by that text, not by the
    data, and each told once: `propertyNames` breaks once per refused name, and keys breaking one rule show as one
    `*`. The first problems the check finds are read (`schema_check.MAX_ERRORS`). A check that can't finish, or whose
    problems can't be placed, within the steps the input is given, or can't read the schema, is a reason too: never an
    input let through. The schema may be a version's stored before publishing refused a nested `$schema`: read without
    them, as the validator does, so as 2020-12 throughout, whatever dialect one named. `budget`: the input's, when more
    than this is done within it."""
    if budget is None:
        budget = input_budget(value)
    places = Locations(schema)
    try:  # the rule of a `false` schema has no name: `None`
        told = errors(without_nested_dialects(schema), value, budget)
        found = sorted({(_place(p, schema, places, budget), p.keyword or "None") for p in told})
    except TooCostly:  # also how a check that nests too deep stops: every caller refuses such an input first
        return [TOO_DEEP_TO_CHECK if nests_too_deep(value) else TOO_COSTLY_TO_CHECK]
    except (NotRead, RecursionError):  # RecursionError: a stored schema nested deeper than one may be now
        return [SCHEMA_NOT_READ]
    return [
        f"The run's input doesn't match the workflow's input schema at "
        f"{'its root' if where == '(root)' else where}: it breaks `{rule}`."
        for where, rule in found[:_REASONS]
    ]


def examined(schema: Mapping[str, Any], value: Any, *, against_schema: bool = True) -> tuple[list[str], list[str]]:
    """The strings `value` holds where `schema` marks it sensitive, and the pointers of its sensitive parts, once it is
    checked against the schema: all within the one budget the input is given. Raises InputRefusedError, out of it too:
    an input whose sensitive parts aren't known is never taken. `against_schema`: as `checked`'s."""
    budget = input_budget(value)
    refused = reasons(schema, value, budget) if against_schema else []
    if refused:
        raise InputRefusedError(refused)
    try:
        marks = marked_positions(value, schema, spend=budget.spend)
    except TooCostly:
        raise InputRefusedError([TOO_COSTLY_TO_CHECK]) from None
    return strings_at(value, marks), marks


def kept_marks(marked: list[str]) -> list[str]:
    """Of an input's sensitive places (`examined`), those a request keeps: a CSV's rows apart (a read-back never shows
    them). Raises InputRefusedError when they are more text than MAX_MARKS_TEXT."""
    marks = [p for p in marked if p != "/rows" and not p.startswith("/rows/")]
    if sum(map(len, marks)) > MAX_MARKS_TEXT:
        raise InputRefusedError([TOO_COSTLY_TO_CHECK])
    return marks


def checked(
    schema: Mapping[str, Any], value: dict[str, Any], *, against_schema: bool = True
) -> tuple[Split, list[str], list[str]]:
    """`value` checked against `schema`, then split; its sensitive strings; and the pointers of its sensitive parts,
    those of a CSV's rows apart (a read-back never shows them), MAX_MARKS_TEXT at most: CPU only. Raises
    InputRefusedError. Its depth first: nothing recursive reads an input deeper than the limit; then its whole
    numbers. `against_schema` False: the caller checked it by rules of its own (a step's seeds), and the schema only
    says what's sensitive."""
    if nests_too_deep(value):
        raise InputRefusedError([TOO_DEEP])
    if holds_past_int64(value):
        raise InputRefusedError([NOT_INT64])
    secrets, marked = examined(schema, value, against_schema=against_schema)
    if contains_marker(value):
        raise InputRefusedError([FORGED])
    return split(value, lambda pointer: str(uuid.uuid4())), secrets, kept_marks(marked)


async def claim_input(
    s: AsyncSession,
    keys: KeySource,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    root_run_id: uuid.UUID,
    schema: Mapping[str, Any],
    value: dict[str, Any],
    against_schema: bool = True,
) -> tuple[Any, list[str]]:
    """The envelope of `value`, its claims written (`run_inputs`) and its secrets indexed, inside the caller's
    transaction, and the pointers of its sensitive parts (`checked`), for the request's marks record. Raises
    InputRefusedError, having written nothing that commits. The check and the split are made in a thread: they take
    seconds of CPU for an input at its limits. The session stays on the event loop."""
    done, secrets, marks = await asyncio.to_thread(checked, schema, value, against_schema=against_schema)
    if done.claims:
        cipher = ClaimCipher(keys)
        for c in done.claims:
            new = claims.NewClaim(uuid.UUID(c.id), c.value, run_id, root_run_id)
            await claims.write_input(s, cipher, tenant_id, new, pointer=c.pointer)
    if secrets:
        index = ClaimCipher(keys, purpose=secret_index.PURPOSE)
        try:
            await secret_index.extend(s, index, tenant_id, root_run_id, secrets)
        except secret_index.SecretIndexLimitError as e:
            raise InputRefusedError([str(e)], SECRET_INDEX_LIMIT) from None
    return done.envelope, marks
