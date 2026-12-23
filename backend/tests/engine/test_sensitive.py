# SPDX-License-Identifier: Apache-2.0
"""Where a value written at a position of a schema's instances may land at a part the schema marks sensitive,
navigated as `is_marked` navigates: a tuple position, a union's branches, a pattern, `additionalProperties` and a
local `$ref` are followed, never one resolved subschema. And the strings a value holds at those parts."""

from typing import Any

import pytest

from dewpoint.engine.sensitive import marked_positions, marked_positions_at, marked_strings, may_hold_marked

SECRET = {"type": "string", "x-sensitive": True}
PW = {"type": "object", "properties": {"pw": SECRET, "user": {"type": "string"}}}
KEYS = {"type": "object", "propertyNames": {"x-sensitive": True}}


def under(schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": {"x": schema}}


@pytest.mark.parametrize(
    ("schema", "path", "expected"),
    [
        (under(PW), ("x",), True),  # a property under it
        (under({"type": "object", "patternProperties": {"^p": SECRET}}), ("x",), True),
        (under({"type": "object", "additionalProperties": SECRET}), ("x",), True),
        (under({"type": "array", "items": SECRET}), ("x",), True),
        (under({"type": "array", "prefixItems": [SECRET]}), ("x",), True),
        (under({"anyOf": [{"type": "null"}, PW]}), ("x",), True),
        ({**under({"$ref": "#/$defs/pw"}), "$defs": {"pw": PW}}, ("x",), True),
        ({**under({"type": "object"}), "$defs": {"unused": SECRET}}, ("x",), False),  # a definition nothing reaches
        (under(KEYS), ("x",), True),
        (under({"type": "string"}), ("x",), False),
        (under({"type": "string", "not": SECRET}), ("x",), False),  # `not` marks nothing
        (under({**PW, "x-sensitive": True}), ("x", "user"), True),  # under a part marked whole
        (under({"type": "array", "prefixItems": [PW]}), ("x", 0), True),  # through a tuple position
        (under({"anyOf": [{"type": "object", "properties": {"y": PW}}, {"type": "object"}]}), ("x", "y"), True),
        (under({"type": "array", "prefixItems": [{"type": "string"}, PW]}), ("x", 0), False),
    ],
)  # fmt: skip
def test_may_hold_marked(schema: dict[str, Any], path: tuple[str | int, ...], expected: bool) -> None:
    assert may_hold_marked(schema, path) is expected


@pytest.mark.parametrize(
    "schema",
    [
        under({"type": "array", "prefixItems": [PW]}),
        under({"anyOf": [{"type": "object", "properties": {"y": PW}}, {"type": "object"}]}),
    ],
)
def test_marked_positions_at_a_tuple_position_or_in_a_union(schema: dict[str, Any]) -> None:
    path: tuple[str | int, ...] = ("x", 0) if "anyOf" not in schema["properties"]["x"] else ("x", "y")
    assert marked_positions_at({"pw": "lit-value", "user": "ops"}, schema, path) == ["/pw"]
    assert marked_positions_at({"user": "ops"}, schema, path) == []


def test_a_written_key_counts_where_keys_are_marked_even_beside_references() -> None:
    """Holes stand for values, never for the keys written beside them. An object made only of references at a
    position marked whole still writes nothing: its keys are structure."""
    assert marked_positions({"k3y-value": None}, KEYS, holes={"/k3y-value"}) == [""]
    assert marked_positions({"k3y-value": 1}, KEYS) == [""]
    assert marked_positions({"user": None, "pw": None}, {**PW, "x-sensitive": True}, holes={"/user", "/pw"}) == []


@pytest.mark.parametrize(
    ("value", "schema", "expected"),
    [
        ({"pw": "s3cret", "user": "admin"}, PW, ["s3cret"]),  # a marked string; the plain one beside it left out
        ({"x": {"pw": "s3cret", "user": "admin"}}, under(PW), ["s3cret"]),  # nested
        ({"x": ["tok-b", "tok-a", "tok-a"]}, under({"type": "array", "items": SECRET}), ["tok-a", "tok-b"]),  # sorted
        ({"x": [{"pw": "pw-one"}, {"pw": "pw-two", "user": "ops1"}]}, under({"type": "array", "items": PW}),
         ["pw-one", "pw-two"]),
        ({"x": {"key-one": "val-one", "k2": 7}}, under({"type": "object", "x-sensitive": True}),
         ["key-one", "val-one"]),  # a marked map: its keys too, and everything under it
        ({"x": {"key-one": 1}}, under(KEYS), ["key-one"]),  # a map whose keys are sensitive
        ({"pw": "abc", "user": "admin"}, PW, []),  # under 4 characters
        ({"x": {"abc": "abcd"}}, under({"type": "object", "x-sensitive": True}), ["abcd"]),  # a short key too
        ({"pw": 123456, "user": "admin"}, PW, []),  # only strings
        ({"user": "admin", "extra": "undeclared"}, PW, []),  # a key the schema doesn't declare
        ({"anything": "at-all"}, {}, []),  # nothing declared
    ],
)  # fmt: skip
def test_marked_strings(value: Any, schema: dict[str, Any], expected: list[str]) -> None:
    assert marked_strings(value, schema) == expected
