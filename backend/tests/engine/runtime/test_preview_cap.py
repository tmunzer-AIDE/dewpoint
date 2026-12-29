# SPDX-License-Identifier: Apache-2.0
"""A preview's work has a cap: finding a value's sensitive parts runs in workflow code, which may not hold its thread.
Within the cap a preview is what it was; past it the value shows whole as redacted, as it did past its allowance."""

import random
from typing import Any

import pytest

from dewpoint.engine.canonical import canonical_json
from dewpoint.engine.runtime import projection
from dewpoint.engine.runtime.projection import (
    PREVIEW_BYTES,
    PREVIEW_STEPS,
    PREVIEW_STEPS_MAX,
    PREVIEW_STEPS_PER_VALUE,
    REDACTED,
    TRUNCATED,
    preview,
)
from dewpoint.engine.sensitive import Places


def before(value: Any, schema: Any = None) -> Any:
    """`preview` before its steps had a cap, verbatim."""
    places = Places(schema or {})
    spend = projection._within(PREVIEW_STEPS + PREVIEW_STEPS_PER_VALUE * projection._values(value)) if schema else None
    try:
        shown = projection._walk(value, places.at([schema] if schema else [], value), places, spend)
    except projection._TooMuch:
        shown = REDACTED
    try:
        size = len(canonical_json(shown))
    except (TypeError, ValueError):
        return TRUNCATED
    return TRUNCATED if size > PREVIEW_BYTES else shown


@pytest.fixture
def spent(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The steps each preview spent, and was allowed, as (spent, allowed) flattened: the last two are the last's."""
    seen: list[int] = []
    within = projection._within

    def counted(steps: int) -> Any:
        spend, at = within(steps), len(seen)
        seen.extend([0, steps])

        def told(count: int) -> None:
            seen[at] += count
            spend(count)

        return told

    monkeypatch.setattr(projection, "_within", counted)
    return seen


def _many_shapes(places: int, shapes: int) -> dict[str, Any]:
    """A type with `places` positions, each one of `shapes` objects with a sensitive field: a step's built output."""

    def shape(i: int, j: int) -> dict[str, Any]:
        return {"type": "object", "properties": {f"k{i}_{j}": {"type": "string", "x-sensitive": True}}}

    return {"type": "array", "prefixItems": [{"anyOf": [shape(i, j) for j in range(shapes)]} for i in range(places)]}


def test_a_preview_that_would_take_too_much_shows_nothing_of_the_value(spent: list[int]) -> None:
    schema, value = _many_shapes(3_000, 30), [{"a": 0} for _ in range(3_000)]  # 30 KB under 93,000 parts
    shown_before = before(value, schema)
    took, allowed = spent[-2:]
    assert shown_before != REDACTED and PREVIEW_STEPS_MAX < took <= allowed  # it was gone through, at that cost
    assert preview(value, schema) == REDACTED
    took, allowed = spent[-2:]
    assert allowed == PREVIEW_STEPS_MAX and took - PREVIEW_STEPS_MAX < 2_000  # stopped at the cap


def test_the_largest_preview_under_an_ordinary_type_is_within_the_cap(spent: list[int]) -> None:
    item = {"type": "object", "properties": {"name": {"type": "string"}, "token": {"x-sensitive": True}}}
    schema = {"type": "array", "items": {"type": "array", "items": item}}
    value = [[{"name": "n", "token": "t"}] * 4 for _ in range(30)]
    assert preview(value, schema) == before(value, schema) != REDACTED
    wide = [[0] * 16 for _ in range(1_900)]  # 64 KiB of small parts: 32,000 values
    assert preview(wide, {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}}) == TRUNCATED
    assert spent[-2] < PREVIEW_STEPS_MAX  # gone through whole, then too long to show


def _value(rng: random.Random, depth: int = 0) -> Any:
    roll = rng.random()
    if depth > 3 or roll < 0.3:
        return rng.choice([0, "text", None, True, 1.5, "a-long-enough-secret"])
    if roll < 0.7:
        return {name: _value(rng, depth + 1) for name in rng.sample(["a", "b", "token", "x", "0"], rng.randint(0, 4))}
    return [_value(rng, depth + 1) for _ in range(rng.randint(0, 5))]


def _schema(rng: random.Random, depth: int = 0) -> Any:
    roll = rng.random()
    if depth > 3 or roll < 0.25:
        return rng.choice([{}, {"type": "string"}, {"x-sensitive": True}, {"type": "integer"}, True])
    if roll < 0.5:
        declared = {name: _schema(rng, depth + 1) for name in rng.sample(["a", "b", "token"], 2)}
        return {"type": "object", "properties": declared, "additionalProperties": _schema(rng, depth + 1)}
    if roll < 0.7:
        return {"type": "array", "items": _schema(rng, depth + 1)}
    if roll < 0.85:
        return {rng.choice(["anyOf", "oneOf", "allOf"]): [_schema(rng, depth + 1) for _ in range(rng.randint(1, 3))]}
    return {"$ref": "#/$defs/d", "$defs": {"d": {"properties": {"token": {"x-sensitive": True}}}}}


def test_a_preview_within_the_cap_is_what_it_was() -> None:
    rng = random.Random(20261229)  # noqa: S311 - a fixed seed for generated values and types
    redacted = 0
    for _ in range(3_000):
        value, schema = _value(rng), _schema(rng)
        schema = schema if isinstance(schema, dict) else {}
        shown = preview(value, schema)
        assert shown == before(value, schema)
        redacted += REDACTED in canonical_json(shown).decode() if isinstance(shown, dict | list | str) else 0
    assert redacted > 300  # the comparison isn't of values with nothing sensitive alone


def test_a_value_with_nothing_to_look_for_isnt_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """No schema, no allowance to work out: most rows have none, and counting their values is a walk for nothing."""
    monkeypatch.setattr(projection, "_values", lambda value: pytest.fail("counted"))
    assert preview({"a": [1, 2]}, None) == {"a": [1, 2]} == preview({"a": [1, 2]}, {})


def test_a_preview_whose_allowance_the_cap_lowers_is_what_it_was_when_it_stays_within(spent: list[int]) -> None:
    """3,000 small parts shown under a union of shapes: the old allowance was 340,240, the spend is under the cap."""
    shapes = [{"type": "object", "properties": {f"k{j}": {"x-sensitive": True}}} for j in range(20)]
    schema = {"type": "array", "items": {"anyOf": [*shapes, {"type": "integer"}]}}
    value = [{"k3": "s"}, *[0] * 3_000]
    shown = preview(value, schema)
    took, allowed = spent[-2:]
    assert allowed == PREVIEW_STEPS_MAX < PREVIEW_STEPS + PREVIEW_STEPS_PER_VALUE * 3_003 and took < allowed
    assert shown == before(value, schema) and shown[:2] == [{"k3": REDACTED}, 0]
