# SPDX-License-Identifier: Apache-2.0
"""Where a value written at a position of a schema's instances may land at a part the schema marks sensitive,
navigated as `is_marked` navigates: a tuple position, a union's branches, a pattern, `additionalProperties` and a
local `$ref` are followed, never one resolved subschema. And the strings a value holds at those parts."""

import gc
import json
import os
import random
import subprocess
import sys
import tracemalloc
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from dewpoint.engine import sensitive
from dewpoint.engine.graph import sensitive_writes
from dewpoint.engine.graph.values import Pointer
from dewpoint.engine.handles import escape, tokens
from dewpoint.engine.runtime import projection
from dewpoint.engine.runtime.projection import preview
from dewpoint.engine.sensitive import (
    MIN_SECRET,
    SENSITIVE,
    Part,
    is_marked,
    marked_positions,
    marked_positions_at,
    marked_strings,
    marking,
    may_hold_marked,
)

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


FULL: dict[str, Any] = {
    "type": "object",
    "title": "Everything redaction reads",
    "required": ["login"],
    "properties": {
        "login": {"$ref": "#/$defs/Login", "description": "behind a reference"},
        "pins": {"type": "array", "items": {"type": "integer", "x-sensitive": True}},
        "pair": {"type": "array", "prefixItems": [True, SECRET]},
        "either": {"anyOf": [{"type": "null"}, PW]},
        "all": {"allOf": [{"type": "object"}, {"oneOf": [PW]}]},
        "names": KEYS,
        "tags": {"type": "object", "patternProperties": {"^t": SECRET}, "properties": {"plain": {"type": "string"}}},
        "rest": {"type": "object", "additionalProperties": SECRET, "properties": {"plain": {"type": "string"}}},
        "closed": {"type": "object", "additionalProperties": False, "properties": {"n": {"type": "integer"}}},
    },
    "$defs": {
        "Login": {"type": "object", "properties": {"user": {"type": "string"}, "inner": {"$ref": "#/$defs/a~1b"}}},
        "a/b": {"type": "object", "properties": {"password": SECRET}, "examples": [{"password": "x"}]},
        "Unused": {"type": "object", "properties": {"big": {"type": "string", "enum": ["a", "b"]}}},
    },
}
VALUE: dict[str, Any] = {
    "login": {"user": "ops", "inner": {"password": 1}},
    "pins": [1, 2],
    "pair": ["shown", 2],
    "either": {"pw": 3, "user": "ops"},
    "all": {"pw": 4, "user": "ops"},
    "names": {"k": 5},
    "tags": {"plain": 6, "t1": 7},
    "rest": {"plain": 8, "other": 9},
    "closed": {"n": 10, "undeclared": 11},
    "undeclared": 12,
}


def test_a_schema_reduced_to_its_marks_redacts_as_the_schema_does() -> None:
    """`marking` keeps every keyword redaction reads and the definitions still referred to, and nothing that
    describes a value."""
    reduced = marking(FULL)
    assert preview(VALUE, reduced) == preview(VALUE, FULL) == {
        "login": {"user": "ops", "inner": {"password": "[redacted]"}},
        "pins": ["[redacted]", "[redacted]"],
        "pair": ["shown", "[redacted]"],
        "either": {"pw": "[redacted]", "user": "ops"},
        "all": {"pw": "[redacted]", "user": "ops"},
        "names": "[redacted]",
        "tags": {"plain": "[redacted]", "t1": "[redacted]"},  # a pattern covers every key of its object
        "rest": {"plain": 8, "other": "[redacted]"},
        "closed": {"n": 10, "undeclared": 11},
        "undeclared": 12,
    }  # fmt: skip
    assert sorted(reduced["$defs"]) == ["Login", "a/b"]
    assert reduced["properties"]["closed"] == {"properties": {"n": {}}}
    assert reduced["properties"]["pair"] == {"prefixItems": [{}, {"x-sensitive": True}]}
    words = {"type", "title", "required", "description", "examples", "enum"}
    assert not words & set(str(reduced).replace("'", " ").split())
    assert may_hold_marked(reduced, ()) and not may_hold_marked(marking(FULL["properties"]["closed"]), ())


def test_a_schema_that_refers_past_its_definitions_is_kept_whole() -> None:
    schema = {"type": "object", "properties": {"a": {"$ref": "#/properties/b"}, "b": SECRET}}
    assert marking(schema) == schema
    assert preview({"a": 1, "b": 2}, marking(schema)) == {"a": "[redacted]", "b": "[redacted]"}


# Work: a schema reached by two paths is read once at each place of the value.


class Counted(dict[str, Any]):
    """A schema object that counts how often its keywords are read."""

    reads = 0

    def get(self, key: str, default: Any = None) -> Any:
        Counted.reads += 1
        return super().get(key, default)


def reads(read: Callable[[Any], Any], schema: dict[str, Any]) -> int:
    counted = json.loads(json.dumps(schema), object_hook=Counted)
    Counted.reads = 0
    read(counted)
    return Counted.reads


LEVELS = (10, 20, 40)
DEEP = 60
SAME_PLACE = (10, 20, 40)
A = {"$ref": "#/$defs/A"}


def applied(*branches: dict[str, Any], key: str = "allOf") -> dict[str, Any]:
    """A type whose parts are of the same type, by two paths; its `pw` is sensitive."""
    pw = {"properties": {"pw": SECRET}}
    return {**A, "$defs": {"A": {key: [*branches, pw]}}}


TWICE: dict[str, tuple[Part, dict[str, Any]]] = {  # the part that leads one level down, the schema
    "properties": ("x", applied({"properties": {"x": A}}, {"properties": {"x": A}})),
    "items": (0, applied({"items": A}, {"items": A})),
    "items and prefixItems": (0, applied({"items": A}, {"prefixItems": [A]})),
    "additionalProperties": ("x", applied({"additionalProperties": A}, {"additionalProperties": A})),
    "patternProperties": ("x", applied({"patternProperties": {"x": A}}, {"patternProperties": {"x": A}})),
    "anyOf of two references": ("x", applied({"properties": {"x": {"anyOf": [A, A]}}}, key="oneOf")),
}
twice = pytest.mark.parametrize(("part", "schema"), TWICE.values(), ids=TWICE)


def nested(part: Part, levels: int) -> Any:
    value: Any = {"pw": "s3cret"}
    for _ in range(levels):
        value = [value] if isinstance(part, int) else {part: value}
    return value


READERS: dict[str, Callable[[Any, Part, int], Any]] = {
    "marked_positions": lambda s, part, n: marked_positions(nested(part, n), s),
    "is_marked": lambda s, part, n: is_marked(s, (part,) * n),
    "may_hold_marked": lambda s, part, n: may_hold_marked(s, (part,) * n),
    "marked_positions_at": lambda s, part, n: marked_positions_at(nested(part, n // 2), s, (part,) * (n // 2)),
    "marked_strings": lambda s, part, n: marked_strings(nested(part, n), s),
    "marking": lambda s, part, n: marking(s),
    "preview": lambda s, part, n: preview(nested(part, n), s),
    "location": lambda s, part, n: projection.location((part,) * n, s),
    "_outermost": lambda s, part, n: sensitive_writes._outermost(s, (part,) * n),
}
READ = [name for name in READERS if name != "marking"]  # those that follow the schema along a value or a path


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS)
@twice
def test_each_level_of_a_value_costs_the_same(
    part: Part, schema: dict[str, Any], reader: Callable[[Any, Part, int], Any]
) -> None:
    few, some, many = (reads(lambda s, n=n: reader(s, part, n), schema) for n in LEVELS)
    assert many - some <= 2 * (some - few)


@twice
def test_every_reader_answers_for_a_deep_value(part: Part, schema: dict[str, Any]) -> None:
    path = (part,) * DEEP
    where = f"/{part}" * DEEP
    value = nested(part, DEEP)
    assert marked_positions(value, schema) == [where + "/pw"]
    assert is_marked(schema, (*path, "pw")) and not is_marked(schema, path)
    assert may_hold_marked(schema, path)
    assert marked_positions_at({"pw": 1}, schema, path) == ["/pw"]
    assert marked_strings(value, schema) == ["s3cret"]
    assert marked_strings(value, marking(schema)) == ["s3cret"]
    assert "s3cret" not in str(preview(value, schema))
    kept = str(part) if part in ("x", 0) and "additionalProperties" not in str(schema) else "*"
    kept = "*" if "patternProperties" in str(schema) else kept  # no property of that name: the key came from the data
    assert projection.location(path, schema) == ".".join([kept] * DEEP)
    assert sensitive_writes._outermost(schema, (*path, "pw", "k")) == (*path, "pw")


@pytest.mark.parametrize("reader", READ)
def test_a_type_applied_many_times_costs_as_much_as_it_is_long(reader: str) -> None:
    """Each application is a schema of its own, and each stands for the same type."""

    def cost(times: int) -> int:
        return reads(lambda s: READERS[reader](s, "x", 3), applied(*[{"properties": {"x": A}}] * times))

    assert cost(40) <= 2 * cost(20)


@pytest.mark.parametrize("reader", READ)
def test_types_that_refer_twice_to_the_next_are_read_once_each(reader: str) -> None:
    """The same data, many paths through references that take no step into it."""

    def cost(types: int) -> int:
        defs: dict[str, Any] = {str(i): {"allOf": [{"$ref": f"#/$defs/{i + 1}"}] * 2} for i in range(types)}
        schema = {"$ref": "#/$defs/0", "$defs": {**defs, str(types): PW}}
        return reads(lambda s: READERS[reader](s, "x", 1), schema)

    few, some, many = map(cost, SAME_PLACE)
    assert many - some <= 2 * (some - few)


# Work: values the same schemas govern share one read of them, however many they are.

VALUE_READERS: dict[str, Callable[[Any, Any], Any]] = {
    "marked_positions": lambda value, s: marked_positions(value, s),
    "marked_positions_at": lambda value, s: marked_positions_at(value, s, ()),
    "marked_strings": lambda value, s: marked_strings(value, s),
    "preview": lambda value, s: preview(value, s),
}
value_reader = pytest.mark.parametrize("reader", VALUE_READERS.values(), ids=VALUE_READERS)
MARKS: dict[str, dict[str, Any]] = {  # beside the siblings, whose own schemas may hold a mark they don't reach
    "no mark": {},
    "a mark elsewhere": {"properties": {"pw": SECRET}},
    "a mark in the siblings' type": {"$defs": {"More": PW}},
}


def of_many_parts(parts: int) -> dict[str, Any]:
    trivial: list[dict[str, Any]] = [{"title": str(i)} for i in range(parts)]
    return {"anyOf": [{"type": "integer"}, {"allOf": [*trivial, {"$ref": "#/$defs/More"}]}]}


@pytest.mark.parametrize(("parts", "siblings"), [(100, 2000), (1000, 2000), (9900, 200)])
@pytest.mark.parametrize("mark", MARKS.values(), ids=MARKS)
@value_reader
def test_siblings_cost_no_more_reads(
    reader: Callable[[Any, Any], Any], mark: dict[str, Any], parts: int, siblings: int
) -> None:
    schema = {"$defs": {"More": {}}, **mark, "additionalProperties": {"items": of_many_parts(parts)}}
    few, many = (reads(lambda s, n=n: reader({"l": [1] * n}, s), schema) for n in (siblings, 2 * siblings))
    assert few == many


@pytest.mark.parametrize(
    ("place", "siblings"),
    [
        ({"additionalProperties": of_many_parts(100)}, lambda n: {f"k{i}": i for i in range(n)}),
        ({"patternProperties": {"k": of_many_parts(100)}, "properties": {"k1": {}}},
         lambda n: {f"k{i}": i for i in range(n)}),
        ({"prefixItems": [{}, {"type": "string"}], "items": of_many_parts(100)}, lambda n: list(range(n))),
        ({"items": {**of_many_parts(100), "properties": {"a": of_many_parts(100)}}},
         lambda n: [{"a": i, f"k{i}": i} if i % 3 else [i] for i in range(n)]),
    ],
    ids=["undeclared names", "a pattern beside a declared name", "after a tuple", "rows, mixed"],
)  # fmt: skip
@pytest.mark.parametrize("mark", MARKS.values(), ids=MARKS)
@value_reader
def test_siblings_of_every_kind_share_a_read(
    reader: Callable[[Any, Any], Any], mark: dict[str, Any], place: dict[str, Any], siblings: Callable[[int], Any]
) -> None:
    schema = {"$defs": {"More": {}}, **mark, "additionalProperties": place}
    few, many = (reads(lambda s, n=n: reader({"l": siblings(n)}, s), schema) for n in (50, 100))
    assert few == many


@value_reader
def test_places_reached_by_different_names_share_a_read(reader: Callable[[Any, Any], Any]) -> None:
    """A type that holds itself under two names: each value of a tree has a path of its own, not schemas of its own."""

    def tree(levels: int) -> Any:
        return {name: tree(levels - 1) for name in ("a", "b")} if levels else {"pw": "s3cret"}

    schema = applied({"properties": {"a": A, "b": A}}, *[{"title": str(i)} for i in range(50)])
    assert reads(lambda s: reader(tree(5), s), schema) == reads(lambda s: reader(tree(8), s), schema)


# Memory: what a call remembers has a limit, past which places are read again and answers stay the same.


def beside_open_maps(names: int, branches: int) -> tuple[Any, dict[str, Any]]:
    """Each declared name's value has a set of schemas of its own, as long as there are branches. The last is marked."""
    declared: dict[str, Any] = {f"k{i}": {} for i in range(names - 1)}
    schema = {
        "properties": {**declared, f"k{names - 1}": SECRET},
        "allOf": [{"additionalProperties": {}} for _ in range(branches)],
    }
    return {f"k{i}": i for i in range(names)}, schema


def pairs(names: int, branches: int) -> tuple[Any, dict[str, Any]]:
    """Each pair of an outer and an inner name has a set of its own."""
    inner: dict[str, Any] = {f"k{i}": {} for i in range(names - 1)}
    schema = {
        "properties": {f"k{i}": {"additionalProperties": {}} for i in range(names)},
        "allOf": [
            {"additionalProperties": {"properties": {**inner, f"k{names - 1}": SECRET}}},
            *({"additionalProperties": {"additionalProperties": {}}} for _ in range(branches)),
        ],
    }
    return {f"k{i}": {f"k{j}": j for j in range(names)} for i in range(names)}, schema


@pytest.mark.parametrize("shape", [beside_open_maps, pairs])
@pytest.mark.parametrize("reader", ["marked_positions", "marked_positions_at", "marked_strings", "preview"])
def test_what_a_call_remembers_has_a_limit(
    reader: str, shape: Callable[[int, int], tuple[Any, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    value, schema = shape(20, 50)
    made: list[sensitive.Places] = []

    class Watched(sensitive.Places):
        def __init__(self, root: Mapping[str, Any]) -> None:
            super().__init__(root)
            made.append(self)

    monkeypatch.setattr(sensitive, "Places", Watched)
    monkeypatch.setattr(projection, "Places", Watched)

    def kept(limit: int) -> tuple[Any, int]:
        monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", limit)
        made.clear()
        answer = VALUE_READERS[reader](value, schema)
        (places,) = made
        known = list(places._known.values())
        assert {place for place, *_ in places._below} <= set(map(id, known))  # no way down from a place let go
        assert set(map(id, places._below.values())) <= set(map(id, known))  # nor to one
        return answer, sum(len(place.schemas) + len(place.branches) for place in known)

    everything, all_of_it = kept(10**9)
    assert all_of_it > 1000
    for limit in (0, 300, 1000):
        assert kept(limit) == (everything, pytest.approx(limit / 2, abs=limit / 2))


@value_reader
@twice
def test_a_call_leaves_no_cycle_behind(part: Part, schema: dict[str, Any], reader: Callable[[Any, Any], Any]) -> None:
    """What a call used goes as it ends: a cycle would hold it until the collector runs."""
    value = nested(part, 20)
    gc.collect()
    gc.disable()
    try:
        reader(value, schema)
        assert gc.collect() == 0
    finally:
        gc.enable()


# `location`: many problems of one value share a walk, and a caller may count it.


def branching(width: int, levels: int) -> tuple[dict[str, Any], tuple[Part, ...]]:
    """A chain of types of `width` branches each, and the path to a list at its end."""
    trivial = [{"title": str(i)} for i in range(width)]
    schema: dict[str, Any] = {"allOf": trivial, "properties": {"bad": {"items": {}}}}
    for _ in range(levels):
        schema = {"allOf": trivial, "properties": {"n": schema}}
    schema = json.loads(json.dumps(schema))  # each branch an object of its own
    return schema, (*["n"] * levels, "bad")


class Spent:
    """What `spend` was given; it raises once more than `limit` are visited. `visits`: those the walk made."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, limit: float = float("inf")) -> None:
        self.given: list[int] = []
        self.visits = 0
        self.limit = limit
        followed = sensitive._same_value

        def counted(schema: Mapping[str, Any], root: Mapping[str, Any]) -> Any:
            self.visits += 1
            return followed(schema, root)

        monkeypatch.setattr(sensitive, "_same_value", counted)

    def __call__(self, visits: int) -> None:
        self.given.append(visits)
        if sum(self.given) > self.limit:
            raise LookupError("spent")


def test_problems_that_share_a_path_share_its_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    schema, path = branching(100, 20)
    one = Spent(monkeypatch)
    projection.location((*path, 0), schema)
    by_one = one.visits
    many = Spent(monkeypatch)
    places = projection.Locations(schema)
    said = [projection.location((*path, i), schema, places=places, spend=many) for i in range(100)]
    assert said == [".".join([*["n"] * 20, "bad", str(i)]) for i in range(100)]
    assert many.visits == sum(many.given) == by_one > 2000


def test_problems_at_different_names_cost_their_own_last_step_only(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = {"allOf": [{"title": str(i)} for i in range(100)], "properties": {f"f{i}": {} for i in range(50)}}
    spent, places = Spent(monkeypatch), projection.Locations(schema)
    for i in range(50):
        assert projection.location((f"f{i}",), schema, places=places, spend=spent) == f"f{i}"
    assert spent.visits == sum(spent.given) == 101


def test_a_walk_is_counted_level_by_level(monkeypatch: pytest.MonkeyPatch) -> None:
    schema, path = branching(100, 20)
    spent = Spent(monkeypatch)
    projection.location(path, schema, spend=spent)
    assert spent.given == [101] * 21 and spent.visits == 21 * 101


def test_a_schema_visited_twice_is_counted_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """One met at the end of a chain first, then followed again from a shorter one."""
    schema = {
        "allOf": [{"allOf": [{"$ref": "#/$defs/S"}]}, {"$ref": "#/$defs/S"}],
        "$defs": {"S": {"allOf": [{}, {}]}},
    }
    spent = Spent(monkeypatch)
    projection.location(("x",), schema, spend=spent)
    assert sum(spent.given) == spent.visits == 10


@pytest.mark.parametrize("shared", [False, True])
def test_a_walk_stops_where_the_count_says(shared: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    schema, path = branching(100, 20)
    spent = Spent(monkeypatch, limit=500)
    places = projection.Locations(schema) if shared else None
    with pytest.raises(LookupError, match="spent"):
        projection.location(path, schema, places=places, spend=spent)
    assert 500 < spent.visits <= 500 + 101
    assert projection.location(path, schema, places=places) == ".".join(path)  # what it read is still right


def test_a_shared_walk_remembers_no_more_than_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    schema, path = branching(100, 20)
    for limit in (0, 500):
        monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", limit)
        places = projection.Locations(schema)
        said = {projection.location((*path, i % 2), schema, places=places) for i in range(4)}
        assert said == {".".join([*path, "0"]), ".".join([*path, "1"])}
        kept = sum(len(p.schemas) + len(p.branches) for p in places._known.values())
        assert kept + sum(len(s.schemas) for s in places._steps.values()) <= limit


# Answers: those of the readers as they were when they kept a schema once per path to it.


# as much as a call may remember; nothing at all; a few places only
remembered = pytest.mark.parametrize("limit", [None, 0, 60], ids=["default", "nothing", "a few places"])


def _per_path() -> SimpleNamespace:
    """The readers before each schema was kept once, word for word but for their docstrings."""
    _MAX_DEPTH = 64
    REDACTED = projection.REDACTED

    def resolve(root: Mapping[str, Any], ref: str) -> Any:
        if not ref.startswith("#/"):
            return None
        node: Any = root
        for part in ref[2:].split("/"):
            node = node.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(node, Mapping) else None
        return node

    def expand(schema: Any, root: Mapping[str, Any], depth: int = 0) -> list[Mapping[str, Any]]:
        if not isinstance(schema, Mapping) or depth > _MAX_DEPTH:
            return []
        out: list[Mapping[str, Any]] = [schema]
        ref = schema.get("$ref")
        if isinstance(ref, str):
            out += expand(resolve(root, ref), root, depth + 1)
        for key in ("anyOf", "oneOf", "allOf"):
            subs = schema.get(key)
            for sub in subs if isinstance(subs, list) else ():
                out += expand(sub, root, depth + 1)
        return out

    def patterns(branch: Mapping[str, Any]) -> list[Any]:
        patterns = branch.get("patternProperties")
        return list(patterns.values()) if isinstance(patterns, Mapping) else []

    def map_values(branches: list[Mapping[str, Any]]) -> list[Any]:
        out: list[Any] = []
        for b in branches:
            if isinstance(b.get("additionalProperties"), Mapping):
                out.append(b["additionalProperties"])
            out.extend(patterns(b))
        return out

    def children(branches: list[Mapping[str, Any]], key: str) -> list[Any]:
        out: list[Any] = []
        for b in branches:
            props = b.get("properties")
            if isinstance(props, Mapping) and key in props:
                out += [props[key], *patterns(b)]
            else:
                out += map_values([b])
        return out

    def elements(branches: list[Mapping[str, Any]], index: int) -> list[Any]:
        out: list[Any] = [b["items"] for b in branches if isinstance(b.get("items"), Mapping)]
        for b in branches:
            prefix = b.get("prefixItems")
            if isinstance(prefix, list) and index < len(prefix):
                out.append(prefix[index])
        return out

    def keys_sensitive(branches: list[Mapping[str, Any]], root: Mapping[str, Any]) -> bool:
        names = [b["propertyNames"] for b in branches if isinstance(b.get("propertyNames"), Mapping)]
        return any(n.get(SENSITIVE) is True for s in names for n in expand(s, root))

    def _holes_only(value: Any, pointer: str, holes: Collection[str]) -> bool:
        if pointer in holes:
            return True
        if isinstance(value, dict) and value:
            return all(_holes_only(v, pointer + "/" + escape(k), holes) for k, v in value.items())
        if isinstance(value, list) and value:
            return all(_holes_only(v, pointer + "/" + str(i), holes) for i, v in enumerate(value))
        return False

    def _marked(
        value: Any, schemas: list[Any], root: Mapping[str, Any], pointer: str, out: list[str], holes: Collection[str]
    ) -> None:
        if pointer in holes:
            return
        branches = [b for s in schemas for b in expand(s, root)]
        marked = any(b.get(SENSITIVE) is True for b in branches)
        keyed = isinstance(value, dict) and keys_sensitive(branches, root)  # its keys are written, whatever its values
        if (marked and not _holes_only(value, pointer, holes)) or keyed:
            out.append(pointer)
        elif isinstance(value, dict):
            for key, child in value.items():
                _marked(child, children(branches, key), root, pointer + "/" + escape(key), out, holes)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                _marked(child, elements(branches, index), root, pointer + "/" + str(index), out, holes)

    def marked_positions(
        value: Any, schema: Mapping[str, Any], root: Mapping[str, Any] | None = None, holes: Collection[str] = ()
    ) -> list[str]:
        out: list[str] = []
        _marked(value, [schema], root if root is not None else schema, "", out, holes)
        return out

    def _step(branches: list[Mapping[str, Any]], part: Part) -> list[Any]:
        return elements(branches, part) if isinstance(part, int) else children(branches, part)

    def is_marked(schema: Mapping[str, Any], path: tuple[Part, ...], root: Mapping[str, Any] | None = None) -> bool:
        resolve_in = root if root is not None else schema
        schemas: list[Any] = [schema]
        for depth in range(len(path) + 1):
            branches = [b for s in schemas for b in expand(s, resolve_in)]
            if any(b.get(SENSITIVE) is True for b in branches) or (
                depth < len(path) and keys_sensitive(branches, resolve_in)
            ):
                return True
            if depth == len(path):
                return False
            schemas = _step(branches, path[depth])
        return False

    def _schemas_at(schema: Mapping[str, Any], path: tuple[Part, ...], root: Mapping[str, Any]) -> list[Any]:
        schemas: list[Any] = [schema]
        for part in path:
            schemas = _step([b for s in schemas for b in expand(s, root)], part)
        return schemas

    def all_elements(branches: list[Mapping[str, Any]]) -> list[Any]:
        out: list[Any] = [b["items"] for b in branches if isinstance(b.get("items"), Mapping)]
        for b in branches:
            prefix = b.get("prefixItems")
            out += prefix if isinstance(prefix, list) else []
        return out

    def _values(branches: list[Mapping[str, Any]]) -> list[Any]:
        out: list[Any] = map_values(branches)
        for b in branches:
            props = b.get("properties")
            out += list(props.values()) if isinstance(props, Mapping) else []
        return out

    def _nested(branches: list[Mapping[str, Any]]) -> list[Any]:
        return _values(branches) + all_elements(branches)

    def may_hold_marked(
        schema: Mapping[str, Any], path: tuple[Part, ...], root: Mapping[str, Any] | None = None
    ) -> bool:
        resolve_in = root if root is not None else schema
        if is_marked(schema, path, resolve_in):
            return True
        seen: set[int] = set()
        stack: list[Any] = _schemas_at(schema, path, resolve_in)
        while stack:
            node = stack.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            branches = expand(node, resolve_in)
            if any(b.get(SENSITIVE) is True for b in branches) or keys_sensitive(branches, resolve_in):
                return True
            stack += _nested(branches)
        return False

    def marked_positions_at(
        value: Any, schema: Mapping[str, Any], path: tuple[str | int, ...], root: Mapping[str, Any] | None = None
    ) -> list[str]:
        resolve_in = root if root is not None else schema
        out: list[str] = []
        _marked(value, _schemas_at(schema, path, resolve_in), resolve_in, "", out, ())
        return out

    def _strings(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value] if len(value) >= MIN_SECRET else []
        if isinstance(value, dict):
            return [t for k, v in value.items() for t in (*_strings(k), *_strings(v))]
        if isinstance(value, list):
            return [t for v in value for t in _strings(v)]
        return []

    def marked_strings(value: Any, schema: Mapping[str, Any]) -> list[str]:
        out: set[str] = set()
        for pointer in marked_positions(value, schema):
            found: Any = value
            for token in tokens(pointer):
                found = found[int(token)] if isinstance(found, list) else found[token]
            out.update(_strings(found))
        return sorted(out)

    def _walk(value: Any, schemas: list[Any], root: Mapping[str, Any]) -> Any:
        branches = [b for s in schemas for b in expand(s, root)]
        if any(b.get(SENSITIVE) is True for b in branches):
            return REDACTED
        if isinstance(value, dict):
            if keys_sensitive(branches, root):  # the keys are the secret: the whole map goes
                return REDACTED
            return {k: _walk(v, children(branches, k), root) for k, v in value.items()}
        if isinstance(value, list):
            return [_walk(v, elements(branches, i), root) for i, v in enumerate(value)]
        return value

    def location(loc: Sequence[str | int], schema: Mapping[str, Any]) -> str:
        candidates: list[Any] = [schema]
        parts: list[str] = []
        for part in loc:
            branches = [b for c in candidates for b in expand(c, schema)]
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
            if found:
                parts.append(str(part))
                candidates = found
            else:
                parts.append("*")
                candidates = map_values(branches)
        return ".".join(parts) or "(root)"

    def _outermost(root: Mapping[str, Any], pointer: Pointer) -> Pointer:
        schemas: list[Any] = [root]
        for depth, part in enumerate(pointer):
            branches = [b for s in schemas for b in expand(s, root)]
            if any(b.get(SENSITIVE) is True for b in branches) or keys_sensitive(branches, root):
                return pointer[:depth]
            schemas = elements(branches, part) if isinstance(part, int) else children(branches, part)
        return pointer

    return SimpleNamespace(**locals())


BEFORE = _per_path()


def once(schemas: list[Any]) -> list[int]:
    """The identities of `schemas`, each at its first appearance."""
    return list(dict.fromkeys(map(id, schemas)))


KEYWORDS = (
    "properties", "additionalProperties", "patternProperties", "items", "prefixItems", "propertyNames",
    "anyOf", "oneOf", "allOf", "$ref", "$ref",
)  # fmt: skip
NAMES = ("a", "b", "c/d")
DEFS = 4


def some_schema(rng: random.Random, depth: int, after: int) -> Any:
    """`after`: a reference at this place names a later definition only, so no type refers to itself without a step
    into the data; one under a step names any."""
    if rng.random() < 0.05:
        return rng.choice([True, False, None])
    out: dict[str, Any] = {SENSITIVE: rng.choice([True, True, False])} if rng.random() < 0.12 else {}
    if depth == 0:
        return out
    below = lambda: some_schema(rng, depth - 1, -1)  # noqa: E731
    for keyword in rng.sample(KEYWORDS, rng.randint(1, 3)):
        if keyword in ("properties", "patternProperties"):
            out[keyword] = {name: below() for name in rng.sample(NAMES, rng.randint(1, 3))}
        elif keyword == "propertyNames":
            if rng.random() < 0.3:
                out[keyword] = below()
        elif keyword in ("additionalProperties", "items"):
            out[keyword] = below()
        elif keyword == "prefixItems":
            out[keyword] = [below() for _ in range(rng.randint(0, 2))]
        elif keyword == "$ref":
            if after + 1 < DEFS:
                out[keyword] = f"#/$defs/{rng.randint(after + 1, DEFS - 1)}"
        else:
            out[keyword] = [some_schema(rng, depth - 1, after) for _ in range(rng.randint(1, 2))]
    return out


def some_value(rng: random.Random, depth: int) -> Any:
    kind = rng.random()
    if depth == 0 or kind < 0.15:
        return rng.choice(["secret-1", "secret-2", "abc", 7, None, True, {}, []])
    if kind < 0.7:
        return {name: some_value(rng, depth - 1) for name in rng.sample((*NAMES, "other"), rng.randint(1, 3))}
    return [some_value(rng, depth - 1) for _ in range(rng.randint(1, 3))]


def paths(value: Any, path: tuple[Part, ...] = ()) -> list[tuple[Part, ...]]:
    parts = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    return [path, *(p for part, sub in parts for p in paths(sub, (*path, part)))]


@remembered
def test_the_answers_are_those_of_a_reader_that_keeps_every_path(
    limit: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = random.Random(20261226)  # noqa: S311 - generates test cases
    if limit is not None:
        monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", limit)
    seen: Counter[str] = Counter()
    count = [].append

    def same(name: str, answer: Any, before: Any) -> None:
        assert answer == before, (name, schema, value)
        seen[name] += bool(answer)

    for _ in range(4000):
        defs = {str(i): some_schema(rng, 2, i) for i in range(DEFS)}
        body = some_schema(rng, 3, -1)
        schema = {**(body if isinstance(body, dict) else {}), "$defs": defs}
        value = some_value(rng, 4)
        everywhere = paths(value)
        holes = {"".join("/" + escape(str(p)) for p in path) for path in rng.sample(everywhere, len(everywhere) // 3)}
        same("marked_positions", marked_positions(value, schema), BEFORE.marked_positions(value, schema))
        same("holes", marked_positions(value, schema, None, holes), BEFORE.marked_positions(value, schema, None, holes))
        same("marked_strings", marked_strings(value, schema), BEFORE.marked_strings(value, schema))
        # and with every schema counted, by a caller that never stops them
        assert marked_positions(value, schema, None, holes, spend=count) == marked_positions(value, schema, None, holes)
        assert marked_strings(value, schema, spend=count) == marked_strings(value, schema)
        for path in rng.sample(everywhere, min(4, len(everywhere))):
            same("is_marked", is_marked(schema, path), BEFORE.is_marked(schema, path))
            same("may_hold_marked", may_hold_marked(schema, path), BEFORE.may_hold_marked(schema, path))
            part = some_value(rng, 2)
            at = BEFORE.marked_positions_at(part, schema, path)
            same("marked_positions_at", marked_positions_at(part, schema, path), at)
            assert is_marked(schema, path, spend=count) == is_marked(schema, path)
            assert may_hold_marked(schema, path, spend=count) == may_hold_marked(schema, path)
            assert marked_positions_at(part, schema, path, spend=count) == at
            reached = BEFORE._schemas_at(schema, path, schema)
            assert once(sensitive._schemas_at(schema, path, schema)) == once(reached)
            branches = [b for s in reached for b in BEFORE.expand(s, schema)]
            seen["repeated"] += len(once(branches)) < len(branches)
            assert [id(b) for b in sensitive.applying(reached, schema)] == once(branches)
            assert [id(b) for s in reached for b in sensitive.expand(s, schema)] == [id(b) for b in branches]
            assert list(map(id, sensitive.all_elements(branches))) == list(map(id, BEFORE.all_elements(branches)))
            assert list(map(id, sensitive.map_values(branches))) == once(BEFORE.map_values(branches))
            for key in (*NAMES, "other"):
                assert list(map(id, sensitive.children(branches, key))) == once(BEFORE.children(branches, key))
            for index in range(3):
                assert list(map(id, sensitive.elements(branches, index))) == once(BEFORE.elements(branches, index))
        for path in everywhere:
            inner = (*path, *rng.sample((*NAMES, 0, 1), 2))
            same("_outermost", sensitive_writes._outermost(schema, inner), BEFORE._outermost(schema, inner))
            seen["cut"] += sensitive_writes._outermost(schema, inner) != inner
            assert sensitive_writes._outermost(schema, inner, count) == BEFORE._outermost(schema, inner)
        assert marking(schema, spend=count) == marking(schema)
    assert min(seen.values()) > 300 and len(seen) == 9, seen


def typed(rng: random.Random, schema: Any) -> Any:
    """`schema` with a type here and there, for values to break, and nothing a validator can't read."""
    if isinstance(schema, list):
        return [typed(rng, sub) for sub in schema]
    if not isinstance(schema, dict):
        return schema is not False
    out: dict[str, Any] = {}
    for key, sub in schema.items():
        if key in ("properties", "patternProperties"):
            out[key] = {name: typed(rng, s) for name, s in sub.items()}
        else:
            out[key] = sub if key in (SENSITIVE, "$ref") else typed(rng, sub)
    if rng.random() < 0.4:
        out["type"] = rng.choice(["object", "array", "string", "integer"])
    return out


def redacted(value: Any, schema: dict[str, Any]) -> Any:
    """`preview`, whatever the size."""
    known = sensitive.Places(schema)
    return projection._walk(value, known.at([schema], value), known)


def places(error: ValidationError) -> list[tuple[Part, ...]]:
    return [tuple(error.absolute_path), *(at for inner in error.context or () for at in places(inner))]


@remembered
def test_what_is_shown_is_what_a_reader_that_keeps_every_path_shows(
    limit: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row's preview, and the places where a value breaks its schema, as the library reports them, and places no
    schema puts anywhere."""
    rng = random.Random(20261227)  # noqa: S311 - generates test cases
    if limit is not None:
        monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", limit)
    seen: Counter[str] = Counter()
    for _ in range(4000):
        defs = {str(i): typed(rng, some_schema(rng, 2, i)) for i in range(DEFS)}
        body = typed(rng, some_schema(rng, 3, -1))
        schema = {**(body if isinstance(body, dict) else {}), "$defs": defs}
        value = some_value(rng, 5)
        shown = redacted(value, schema)
        assert json.dumps(shown) == json.dumps(BEFORE._walk(value, [schema], schema)), (schema, value)
        seen["redacted"] += projection.REDACTED in str(shown)
        seen["shown"] += shown == value
        broken = dict.fromkeys(at for e in Draft202012Validator(schema).iter_errors(value) for at in places(e))
        for at in broken:
            seen[f"broken at {len(at)}"] += 1
        made = [tuple(rng.choice((*NAMES, "other", "0", 0, 1, 2, -1)) for _ in range(4)) for _ in range(3)]
        shared, spent = projection.Locations(schema), 0

        def spend(visits: int) -> None:
            nonlocal spent
            spent += visits

        for at in [*broken, *paths(value), *made]:
            said = projection.location(at, schema)
            assert said == BEFORE.location(at, schema), (schema, at)
            assert said == projection.location(at, schema, spend=spend), (schema, at)
            assert said == projection.location(at, schema, places=shared), (schema, at)
            assert said == projection.location(at, schema, places=shared, spend=spend), (schema, at)
            seen["hidden part"] += "*" in said
            seen["kept part"] += said.strip("*.") not in ("", "(root)")
        assert spent > 0
        for at in paths(value):
            met = [b for s in BEFORE._schemas_at(schema, at, schema) for b in BEFORE.expand(s, schema)]
            seen["repeated"] += len(once(met)) < len(met)
    assert min(seen.values()) > 100 and {f"broken at {n}" for n in range(5)} < set(seen), seen


def many_siblings(rng: random.Random, depth: int) -> Any:
    """Long lists and maps of mixed parts, names declared or not."""
    if depth == 0 or rng.random() < 0.3:
        return some_value(rng, 1)
    if rng.random() < 0.5:
        return [many_siblings(rng, depth - 1) for _ in range(rng.randint(4, 10))]
    names = [*NAMES, *(f"other{i}" for i in range(6))]
    return {name: many_siblings(rng, depth - 1) for name in rng.sample(names, rng.randint(4, 9))}


def unmarked(schema: Any) -> Any:
    if isinstance(schema, list):
        return [unmarked(sub) for sub in schema]
    return {k: unmarked(v) for k, v in schema.items() if k != SENSITIVE} if isinstance(schema, dict) else schema


@remembered
def test_many_siblings_are_answered_as_one_by_one(limit: int | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every place of a wide value is given the same schemas, in the same order, as when each value read its own."""
    rng = random.Random(20261228)  # noqa: S311 - generates test cases
    if limit is not None:
        monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", limit)
    seen: Counter[str] = Counter()
    for case in range(2000):
        defs = {str(i): some_schema(rng, 2, i) for i in range(DEFS)}
        wide = {
            "prefixItems": [some_schema(rng, 2, -1) for _ in range(rng.randint(0, 3))],
            "items": some_schema(rng, 2, -1),
            "properties": {name: some_schema(rng, 2, -1) for name in rng.sample(NAMES, 2)},
            "additionalProperties": some_schema(rng, 2, -1),
        }
        kept = {k: wide[k] for k in rng.sample(list(wide), 3)}
        schema = {"allOf": [some_schema(rng, 3, -1), kept], "$defs": defs}
        if case % 4 == 0:
            schema = unmarked(schema)
        value = many_siblings(rng, 3)
        everywhere = paths(value)
        holes = {"".join("/" + escape(str(p)) for p in path) for path in rng.sample(everywhere, len(everywhere) // 3)}
        found = marked_positions(value, schema)
        assert found == BEFORE.marked_positions(value, schema), (schema, value)
        assert marked_positions(value, schema, None, holes) == BEFORE.marked_positions(value, schema, None, holes)
        assert marked_positions(value, kept, schema) == BEFORE.marked_positions(value, kept, schema)
        assert marked_strings(value, schema) == BEFORE.marked_strings(value, schema)
        at = rng.choice(everywhere)
        assert marked_positions_at(value, schema, at) == BEFORE.marked_positions_at(value, schema, at)
        assert json.dumps(redacted(value, schema)) == json.dumps(BEFORE._walk(value, [schema], schema))
        known = sensitive.Places(schema)
        for path in rng.sample(everywhere, min(12, len(everywhere))):
            place = known.at([schema], {})
            for part in path:  # `{}`: as a part that has parts of its own
                place = known.element(place, part, {}) if isinstance(part, int) else known.key(place, part, {})
            reached = BEFORE._schemas_at(schema, path, schema)
            assert list(map(id, place.schemas)) == once(reached)
            assert list(map(id, place.branches)) == once([b for s in reached for b in BEFORE.expand(s, schema)])
            seen["in a tuple, or after it"] += any(isinstance(part, int) for part in path)
        seen["marked"] += bool(found)
        seen["unmarked"] += not found
        seen["several marked"] += len(found) > 3
        seen["many siblings"] += len(everywhere) > 20
    assert min(seen.values()) > 300 and len(seen) == 5, seen


def test_a_mark_is_found_wherever_a_reference_reaches() -> None:
    """The schema with no mark to look for is told from its whole document, and the one its references resolve in."""
    behind = {"$ref": "#/x-types/P", "x-types": {"P": PW}}
    assert marked_positions({"pw": 1}, behind) == ["/pw"]
    assert marked_positions({"pw": 1}, {"$ref": "#/$defs/P"}, {"$defs": {"P": PW}}) == ["/pw"]
    assert marked_positions({"pw": 1}, PW, {}) == ["/pw"]
    assert marked_positions({"pw": 1}, {"properties": {"pw": {SENSITIVE: "yes"}}}) == []


@pytest.mark.parametrize("extra", range(4))
def test_a_type_that_refers_to_itself_ends_where_it_did(extra: int) -> None:
    """Which schema of the loop the depth limit falls on decides what is met first on the way back."""
    loop: dict[str, Any] = {"allOf": [{"allOf": [{"$ref": "#/$defs/N"}, {"title": "Z"}]}, {"title": "Y"}]}
    schema: dict[str, Any] = {"$ref": "#/$defs/N", "$defs": {"N": loop}}
    start: dict[str, Any] = schema
    for _ in range(extra):
        start = {"allOf": [start]}
    assert [id(b) for b in sensitive.applying([start], schema)] == once(BEFORE.expand(start, schema))


@pytest.mark.parametrize("levels", [64, 65])
def test_a_mark_is_read_as_deep_as_it_was(levels: int) -> None:
    """A schema met first at the end of a long chain is followed again from a shorter one."""
    shared: dict[str, Any] = {"allOf": [{"allOf": [SECRET]}]}
    chain: dict[str, Any] = {"$ref": "#/$defs/S"}
    for _ in range(levels - 3):
        chain = {"allOf": [chain]}
    schemas = [chain, {"allOf": [chain, {"$ref": "#/$defs/S"}]}]
    answers = [is_marked({**s, "$defs": {"S": shared}}, ()) for s in schemas]
    assert answers == [levels == 64, True]
    assert answers == [BEFORE.is_marked({**s, "$defs": {"S": shared}}, ()) for s in schemas]


# The budget: a caller that gives `spend` is told every schema a reader visits, whatever it remembers, and what `spend`
# raises stops the reader. A type of many branches that holds itself, beside enough names to fill what a call remembers.


def filling(names: int, width: int) -> tuple[Any, dict[str, Any]]:
    """The places of the first values, wide ones, may fill what is remembered; the list's own come after."""
    schema = {
        "properties": {f"f{i}": {} for i in range(names)} | {"list": {}, "zz": {"x-sensitive": True}},
        "allOf": [{"additionalProperties": {"$ref": "#/$defs/T"}}],
        "$defs": {"T": {"anyOf": [{} for _ in range(width)], "items": {"$ref": "#/$defs/T"}}},
    }
    return {f"f{i}": [] for i in range(names)} | {"list": [1] * 20}, json.loads(json.dumps(schema))


SPENDING: dict[str, Callable[[Any, Any, Any], Any]] = {
    "marked_positions": lambda value, s, spend: marked_positions(value, s, spend=spend),
    "marked_positions_at": lambda value, s, spend: marked_positions_at(value, s, (), spend=spend),
    "marked_strings": lambda value, s, spend: marked_strings(value, s, spend=spend),
    "is_marked": lambda value, s, spend: is_marked(s, ("list", 0, 0, 0), spend=spend),
    "may_hold_marked": lambda value, s, spend: may_hold_marked(s, ("list", 0), spend=spend),
    "marking": lambda value, s, spend: marking(s, spend=spend),
    "_outermost": lambda value, s, spend: sensitive_writes._outermost(s, ("list", 0, 0, 0), spend),
}
spending = pytest.mark.parametrize("reader", SPENDING)


@spending
@pytest.mark.parametrize("limit", [None, 0, 1000])
def test_every_schema_a_reader_visits_is_spent(reader: str, limit: int | None, monkeypatch: pytest.MonkeyPatch) -> None:
    if limit is not None:
        monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", limit)
    value, schema = filling(5, 200)
    spent = Spent(monkeypatch)
    answer = SPENDING[reader](value, schema, spent)
    assert sum(spent.given) >= spent.visits
    assert sum(spent.given) >= 200  # `marking` reads each schema once and follows none
    assert answer == SPENDING[reader](value, schema, None)


@spending
def test_a_reader_stops_where_the_count_says(reader: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", 0)
    value, schema = filling(5, 200)
    spent = Spent(monkeypatch, limit=150)
    with pytest.raises(LookupError, match="spent"):
        SPENDING[reader](value, schema, spent)
    assert spent.visits <= 150 + 210  # at most the place it was reading


def test_the_schemas_gone_through_for_a_value_that_isnt_remembered_are_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each value goes through all its parent's schemas to find its own, though none of them says anything of it."""
    monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", 0)
    schema = {"allOf": [{} for _ in range(100)], "properties": {"zz": SECRET}}
    for value in ({f"k{i}": 1 for i in range(50)}, [1] * 50):
        spent = Spent(monkeypatch)
        assert marked_positions(value, schema, spend=spent) == []
        assert sum(spent.given) >= 50 * 100 and spent.visits < 200


def test_names_that_hold_no_schema_are_spent_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """`true` in a choice says nothing of a mark, and is come to all the same."""
    spent = Spent(monkeypatch)
    assert not is_marked({"anyOf": [True] * 500}, (), spend=spent)
    assert sum(spent.given) > 500


# A preview's own budget. What is counted is what a walk that remembers nothing visits, so that nothing but the value
# and the schema decides whether it runs out.


def test_a_preview_too_costly_to_look_through_is_redacted_whole() -> None:
    value, schema = filling(46, 8_000)
    assert preview(value, schema) == projection.REDACTED
    assert preview({"zz": 1, "b": 2}, schema) == {"zz": projection.REDACTED, "b": 2}


def test_a_preview_reads_no_more_than_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    value, schema = filling(46, 8_000)
    monkeypatch.setattr(projection, "PREVIEW_STEPS", 50_000)
    monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", 0)
    spent = Spent(monkeypatch)
    assert preview(value, schema) == projection.REDACTED
    assert spent.visits <= 50_000 + projection.PREVIEW_STEPS_PER_VALUE * 100 + 8_100


def least(value: Any, schema: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> int:
    """The least budget a preview is made in."""
    monkeypatch.setattr(projection, "PREVIEW_STEPS_PER_VALUE", 0)
    low, high = 0, 1_000_000
    while low < high:
        middle = (low + high) // 2
        monkeypatch.setattr(projection, "PREVIEW_STEPS", middle)
        if preview(value, schema) == projection.REDACTED:
            low = middle + 1
        else:
            high = middle
    return low


def test_what_is_remembered_doesnt_decide_whether_a_preview_runs_out(monkeypatch: pytest.MonkeyPatch) -> None:
    default = sensitive.MAX_PLACES_KEPT
    keyed = {"additionalProperties": {"propertyNames": {"allOf": [{}, {}]}, "items": of_many_parts(20)}}
    shapes = [filling(5, 200), pairs(6, 10), ({"a": {"x": [1, 2]}, "b": {}, "c": []}, {**keyed, "$defs": {"More": {}}})]
    for value, schema in shapes:
        found = []
        for limit in (default, 0, 300):
            monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", limit)
            found.append(least(value, schema, monkeypatch))
        assert found[0] == found[1] == found[2] > 10, found


def test_a_preview_runs_out_alike_in_every_process() -> None:
    """Two seeds of Python's hashes: the answer, and the least budget it is given in."""
    program = """
import json, sys
import pytest
from dewpoint.engine import sensitive
from tests.engine.test_sensitive import filling, least, pairs
from dewpoint.engine.runtime.projection import preview
with pytest.MonkeyPatch.context() as m:
    out = [preview(*filling(46, 8_000)), preview(*pairs(6, 10))]
    for limit in (sensitive.MAX_PLACES_KEPT, 0):
        m.setattr(sensitive, "MAX_PLACES_KEPT", limit)
        out += [least(*filling(5, 200), m), least(*pairs(6, 10), m)]
print(json.dumps(out))
"""
    said = [
        subprocess.run(  # noqa: S603 - this interpreter, a fixed program
            [sys.executable, "-c", program],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
            capture_output=True, text=True, check=True,
        ).stdout
        for seed in ("1", "2")
    ]  # fmt: skip
    assert said[0] == said[1] and json.loads(said[0])[0] == projection.REDACTED


def test_a_preview_counts_the_same_and_shows_the_same_whatever_is_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Of any schema and value; and it never counts less than what it reads."""
    rng = random.Random(20261228)  # noqa: S311 - generates test cases
    default = sensitive.MAX_PLACES_KEPT
    spent = Spent(monkeypatch)
    for _ in range(1500):
        body = some_schema(rng, 3, -1)
        defs = {str(i): some_schema(rng, 2, i) for i in range(DEFS)}
        schema = {**(body if isinstance(body, dict) else {}), "$defs": defs}
        value = some_value(rng, 4)
        told = []
        for limit in (default, 0, 60):
            monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", limit)
            counted: list[int] = []
            read = spent.visits
            known = sensitive.Places(schema)
            shown = projection._walk(value, known.at([schema], value), known, counted.append)
            assert shown == BEFORE._walk(value, [schema], schema)
            assert spent.visits - read <= sum(counted)
            told.append(sum(counted))
        assert told[0] == told[1] == told[2]


# What isn't a schema visited and costs all the same: following a reference takes its length, and so does writing where
# a value is. A reader looks a reference up once, and writes a place only to report it.


def behind_a_long_name(length: int) -> tuple[Any, dict[str, Any]]:
    """Places of many declared names fill what is remembered, read for little; each value after them is read again
    through a reference as long as asked."""
    name = "B" * length
    to = {"$ref": f"#/$defs/{name}"}
    schema = {
        "properties": {f"f{i}": {} for i in range(5)} | {"zz": {"x-sensitive": True}, "list": {}},
        "allOf": [{"additionalProperties": dict(to)}],
        "$defs": {name: {"properties": {f"p{i}": {} for i in range(100)}, "items": dict(to)}},
    }
    return {f"f{i}": [] for i in range(5)} | {"list": [1] * 300}, json.loads(json.dumps(schema))


@pytest.fixture
def looked_up(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each reference looked up, in order."""
    refs: list[str] = []
    resolve = sensitive.resolve

    def counted(root: Mapping[str, Any], ref: str) -> Any:
        refs.append(ref)
        return resolve(root, ref)

    monkeypatch.setattr(sensitive, "resolve", counted)
    return refs


@pytest.mark.parametrize("reader", [*VALUE_READERS, "is_marked", "may_hold_marked", "location", "_outermost"])
def test_a_reference_is_looked_up_once_in_a_call(
    reader: str, looked_up: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", 400)
    value, schema = behind_a_long_name(50)
    deep = ("other", *[0] * 40)
    readers = VALUE_READERS | {
        "is_marked": lambda value, s: is_marked(s, deep),
        "may_hold_marked": lambda value, s: may_hold_marked(s, deep),
        "location": lambda value, s: projection.location(deep, s),
        "_outermost": lambda value, s: sensitive_writes._outermost(s, deep),
    }
    for call in (1, 2):  # nothing is kept from one call to the next: a schema may be another by then
        readers[reader](value, schema)
        assert len(looked_up) <= 2 * call  # two places in the schema hold it


def test_locations_that_share_a_walk_share_what_they_looked_up(looked_up: list[str], monkeypatch: Any) -> None:
    monkeypatch.setattr(sensitive, "MAX_PLACES_KEPT", 0)
    _, schema = behind_a_long_name(50)
    places = projection.Locations(schema)
    for i in range(30):
        projection.location(("other", 0, i), schema, places=places)
    assert len(looked_up) <= 2


def test_how_long_a_reference_is_changes_no_count(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = [least(*behind_a_long_name(length), monkeypatch) for length in (5, 5_000)]
    assert counts[0] == counts[1] > 300


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many characters of names and indexes were written into places, kept up to date."""
    count, escape_ = [0], sensitive.escape

    def counted(token: Any) -> str:
        text = escape_(token)
        count[0] += len(text)
        return text

    monkeypatch.setattr(sensitive, "escape", counted)
    return count


SPARSE = {
    "properties": {"zz": SECRET},
    "additionalProperties": {"additionalProperties": {"properties": {"pw": SECRET}}},
}


@pytest.mark.parametrize("holes", [(), ("/zz",), ("/other/0",)], ids=["no hole", "a hole", "a hole elsewhere"])
def test_a_place_is_written_only_to_be_reported(holes: tuple[str, ...], written: list[int]) -> None:
    """Long names, one under another, above many values none of which is marked: nothing is written for them."""
    value = {"k" * 100_000: nested("k" * 100_000, 40), "l": [1] * 20_000, "zz": "s3cret"}
    tracemalloc.start()
    try:
        found = marked_positions(value, SPARSE, None, holes)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert found == ([] if "/zz" in holes else ["/zz"])
    assert written[0] <= 100_010  # at most each name of the object the holes are in, once
    assert peak < 500_000


def test_beside_holes_only_what_is_near_them_is_compared(written: list[int]) -> None:
    value = {"a" * 1_000: {"b": [1] * 1_000}, "m": {"x": 1, "y": {"pw": [2, 3]}}}
    assert marked_positions(value, SPARSE, None, {"/m/y/pw/0"}) == ["/m/y/pw"]
    assert marked_positions(value, SPARSE, None, {"/m/y/pw/0", "/m/y/pw/1"}) == []
    assert written[0] < 3_000


def test_the_places_reported_are_paid_for_by_their_length() -> None:
    """Each repeats every name above it, so a long one above many marked values makes an answer far larger than both."""
    spent: list[int] = []
    for length in (1, 8_000):
        given: list[int] = []
        found = marked_positions({"k" * length: ["s3cret"] * 50}, {"additionalProperties": {"items": SECRET}},
                                 spend=given.append)  # fmt: skip
        assert len(found) == 50 and found[7] == "/" + "k" * length + "/7"
        spent.append(sum(given))
    assert 50 * 1_000 <= spent[1] - spent[0] <= 50 * 1_001


def test_places_are_told_in_the_order_and_the_words_they_were() -> None:
    schema = {"additionalProperties": {"items": SECRET, "additionalProperties": SECRET}}
    value = {"a/b": ["s1", {"~": 1}], "~1": {"x/y~": 1, "": None}, "": [[]]}
    expected = ["/a~1b/0", "/a~1b/1", "/~01/x~1y~0", "/~01/", "//0"]
    assert marked_positions(value, schema) == BEFORE.marked_positions(value, schema) == expected
    for hole in (*expected, "", "/", "/a/b", "/~1/", "/a~1b", "a", "/a~1b/", "/a~1b/00"):
        assert marked_positions(value, schema, None, {hole}) == BEFORE.marked_positions(value, schema, None, {hole})
