# SPDX-License-Identifier: Apache-2.0
"""Previews for `run_steps` (spec §8). The projection is tenant-readable, so:
- a field its schema marks `x-sensitive` becomes "[redacted]" wherever the schema puts it: behind local `$ref`s, in
  any branch of `anyOf`, `oneOf` or `allOf` (sensitive in one branch, redacted in all), under any `patternProperties`
  schema of its object (declared keys included: JSON Schema applies both) and at a tuple's position (`prefixItems`);
  a map whose keys are sensitive (`propertyNames`) is redacted whole;
- the project activity then masks every row against the run tree's secret index before writing it: text that
  repeats a string a schema marked sensitive, or a connection's secret, wherever it was copied;
- a value whose sensitive parts take too much work to find is "[redacted]" whole;
- a preview larger than 8 KiB of canonical JSON becomes "[truncated]";
- every row the workflow queues holds what storage will write (`storable`, `sanitize`): the workflow sizes each
  projection by the rows it sends, and a character strict UTF-8 can't encode would fail that in workflow code.

It runs in the workflow."""

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from dewpoint.engine.canonical import canonical_json
from dewpoint.engine.sensitive import (
    EDGE,
    Place,
    Places,
    Root,
    Spend,
    applying,
    map_values,
    once,
    patterns,
)

PREVIEW_BYTES = 8 * 1024
PREVIEW_STEPS, PREVIEW_STEPS_PER_VALUE = 100_000, 80  # the schemas a preview may come to, and more for each value
PREVIEW_STEPS_MAX = 250_000  # and no more than this: a preview is made in workflow code, which may not hold its thread
MESSAGE_LIMIT = 500  # characters of a stored code or message
REDACTED, TRUNCATED = "[redacted]", "[truncated]"

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")  # Postgres takes no NUL, and a lone surrogate isn't UTF-8


def _walk(value: Any, place: Place, places: Places, spend: Spend | None = None) -> Any:
    """The value with its sensitive parts redacted. `spend` is told what this would come to if `places` remembered
    nothing: for each value the schemas of its own place, and its parent's, gone through to find them. So the count
    is the schema's and the value's alone, never less than the work done, and the same whatever is remembered."""
    if spend is not None:
        spend(place.read)
    if place.marked:
        return REDACTED
    if isinstance(value, dict):
        if spend is not None:
            spend(place.keys_read)
        if place.keys_marked:  # the keys are the secret: the whole map goes
            return REDACTED
    if isinstance(value, dict | list) and spend is not None:
        spend(len(value) * len(place.branches))
    if isinstance(value, dict):
        return {k: _walk(v, places.key(place, k, v), places, spend) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk(v, places.element(place, i, v), places, spend) for i, v in enumerate(value)]
    return value


@dataclass(slots=True)
class _Step:
    """One part of a location: whether the schema puts it there, and the schemas its value may have."""

    shown: bool
    schemas: list[Any]
    place: Place | None = None  # the one they govern, once a `Locations` has read and remembered it


def _step(branches: list[Mapping[str, Any]], part: str | int) -> _Step:
    found: list[Any] = []
    if isinstance(part, str):
        found = [
            c
            for b in branches
            if isinstance(b.get("properties"), Mapping) and part in b["properties"]
            for c in (b["properties"][part], *patterns(b))
        ]
    elif isinstance(part, int):
        for b in branches:
            prefix = b.get("prefixItems")
            if isinstance(prefix, list) and 0 <= part < len(prefix):
                found.append(prefix[part])
            elif isinstance(b.get("items"), Mapping):
                found.append(b["items"])
    return _Step(True, once(found)) if found else _Step(False, map_values(branches))


class Locations(Places):
    """What `location` has read of one schema, for the calls that are given it: locations that start alike share the
    walk of what they share. As much is remembered as a `Places` may; past that a part is read again."""

    def __init__(self, schema: Mapping[str, Any]) -> None:
        super().__init__(schema)
        self._steps: dict[tuple[int, str | int | None], _Step] = {}

    def reached(self, step: _Step, spend: Spend | None) -> Place:
        """The place of the value `step` leads to."""
        if step.place is not None:
            return step.place
        place = self.at(step.schemas, {}, spend)  # `{}`: a value with parts, since the location goes on
        if place.kept:
            step.place = place
        return place

    def step(self, place: Place, part: str | int, spend: Spend | None) -> _Step:
        if not place.kept:
            return _step(place.branches, part)
        kind: str | int | None = None  # a name no branch declares: `*`, whichever it is
        if isinstance(part, str):
            kind = part if part in place.declared else None
        elif isinstance(part, int):  # outside every tuple, all are read alike
            kind = part if 0 <= part < place.positions else place.positions
        found = self._steps.get((id(place), kind))
        if found is None:
            found = _step(place.branches, part)
            if self.keeps(EDGE + len(found.schemas)):
                self._steps[id(place), kind] = found
            elif spend is not None:
                spend(len(place.branches))  # gone through again for each location there
        return found


def location(
    loc: Sequence[str | int],
    schema: Mapping[str, Any],
    *,
    places: Locations | None = None,
    spend: Spend | None = None,
) -> str:
    """A validation error's location, as far as the schema declares it. Walking the schema along the location, a part
    is kept only where the schema puts it: a property name at an object, an index at an array. Anything else came
    from the data (a map key, numeric or not; an unknown key) or from the validator (a union's tag), and shows as `*`.
    After a `*`, the walk continues into the map's values.

    For many locations in one schema, `places` (a `Locations` of that same `schema`) shares the walk between calls.
    `spend` is told the number of schemas visited, level by level; what it raises ends the walk. Neither changes the
    answer."""
    step, root = _Step(True, [schema]), Root(schema)
    parts: list[str] = []
    for part in loc:
        if places is None:
            step = _step(applying(step.schemas, root, spend), part)
        else:
            step = places.step(places.reached(step, spend), part, spend)
        parts.append(str(part) if step.shown else "*")
    return ".".join(parts) or "(root)"


def sanitize(message: str | None) -> str | None:
    """A code or message as storage writes it (`core.runs.service.sanitize`; a test holds the two equal): no control
    characters, no lone surrogates, at most MESSAGE_LIMIT characters."""
    if message is None:
        return None
    clean = _UNSTORABLE.sub("\ufffd", _CONTROL.sub(" ", message))
    return clean if len(clean) <= MESSAGE_LIMIT else clean[: MESSAGE_LIMIT - 1] + "…"


def storable(value: Any) -> Any:
    """A value as storage writes it to jsonb (`core.runs.service.storable`; a test holds the two equal): NUL and lone
    surrogates, in strings and keys, become U+FFFD, and a number JSON can't hold (NaN, infinity) its name."""
    if isinstance(value, str):
        return _UNSTORABLE.sub("\ufffd", value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {storable(k): storable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [storable(v) for v in value]
    return value


class _TooMuch(Exception):
    pass


def _within(steps: int) -> Spend:
    """A `spend` for that many steps: the one past them raises `_TooMuch`."""
    left = steps

    def spend(count: int) -> None:
        nonlocal left
        left -= count
        if left < 0:
            raise _TooMuch

    return spend


def _values(value: Any) -> int:
    """How many values `value` holds, itself included. Iterative."""
    count, pending = 0, [value]
    while pending:
        node = pending.pop()
        count += 1
        if isinstance(node, dict):
            pending += node.values()
        elif isinstance(node, list):
            pending += node
    return count


def preview(value: Any, schema: Mapping[str, Any] | None = None) -> Any:
    """What a row shows of a value. Where finding its sensitive parts takes more steps than a value of its size is
    given, PREVIEW_STEPS_MAX at most, all of it is redacted: what is left unread may be sensitive. The same in every
    process for the same value and schema, the schema being one read from JSON: a replay makes it again."""
    places = Places(schema or {})
    spend = None
    if schema:
        spend = _within(min(PREVIEW_STEPS_MAX, PREVIEW_STEPS + PREVIEW_STEPS_PER_VALUE * _values(value)))
    try:
        shown = _walk(value, places.at([schema] if schema else [], value), places, spend)
    except _TooMuch:
        shown = REDACTED
    try:
        size = len(canonical_json(shown))
    except (TypeError, ValueError):
        return TRUNCATED
    return TRUNCATED if size > PREVIEW_BYTES else shown


__all__ = [
    "MESSAGE_LIMIT",
    "PREVIEW_BYTES",
    "PREVIEW_STEPS_MAX",
    "REDACTED",
    "TRUNCATED",
    "Locations",
    "location",
    "preview",
    "sanitize",
    "storable",
]
