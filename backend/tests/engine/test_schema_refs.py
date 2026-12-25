# SPDX-License-Identifier: Apache-2.0
from typing import Any

import pytest

from dewpoint.engine import schema_refs
from dewpoint.engine.schema_refs import MAX_DEPTH, MAX_PARTS, Extent, extent, ref_problems

TREE = {
    "type": "object",
    "properties": {"root": {"$ref": "#/$defs/Node"}},
    "$defs": {
        "Node": {"type": "object", "properties": {"children": {"type": "array", "items": {"$ref": "#/$defs/Node"}}}}
    },
}


def test_local_and_structurally_recursive_refs_are_fine() -> None:
    assert ref_problems(TREE) == []
    assert ref_problems({"type": "object", "properties": {"title": {"type": "string"}}}) == []


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "default": {"$ref": "literal data"}},
        {"type": "object", "properties": {"x": {"const": {"$id": "not-an-id"}}}},
        {"type": "array", "items": {"enum": [{"$ref": "#/nowhere"}]}},
        {"type": "string", "examples": [{"$id": "x", "$ref": "y"}]},
        {"type": "object", "x-dewpoint-note": {"$ref": "vendor data"}},
        {"type": "object", "properties": {"$ref": {"type": "string"}, "$id": {"type": "string"}}},  # property names
        {"type": "object", "dependentRequired": {"$ref": ["x"]}},
    ],
)
def test_data_positions_are_never_treated_as_schemas(schema: dict[str, Any]) -> None:
    assert ref_problems(schema) == []


def test_every_schema_position_is_checked() -> None:
    bad = {"$ref": "https://example.com/s.json"}
    for schema in (
        {"items": bad},
        {"prefixItems": [bad]},
        {"additionalProperties": bad},
        {"patternProperties": {"^x": bad}},
        {"dependentSchemas": {"a": bad}},
        {"if": bad},
        {"unevaluatedProperties": bad},
        {"$defs": {"A": bad}},
    ):
        assert ref_problems(schema), schema


@pytest.mark.parametrize(
    ("schema", "fragment"),
    [
        ({"properties": {"x": {"$ref": "#/$defs/Missing"}}}, "must name an entry"),
        ({"properties": {"x": {"$ref": "https://example.com/s.json"}}}, "must name an entry"),
        ({"properties": {"x": {"$ref": "#"}}}, "must name an entry"),
        ({"$id": "https://example.com/s.json", "type": "object"}, "`$id` isn't supported"),
        ({"$defs": {"A": {"$dynamicAnchor": "a"}}}, "`$dynamicAnchor` isn't supported"),
        ({"$defs": {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}}}, "cycle"),
        ({"$defs": {"A": {"allOf": [{"$ref": "#/$defs/A"}]}}}, "cycle"),
        ({"$defs": {"A": {"anyOf": [{"type": "string"}, {"not": {"$ref": "#/$defs/A"}}]}}}, "cycle"),
    ],
)
def test_unsupported_references_are_reported(schema: dict[str, Any], fragment: str) -> None:
    problems = ref_problems(schema)
    assert problems and any(fragment in p for p in problems), problems


def test_the_sdk_and_the_engine_agree_on_schema_positions() -> None:
    from dewpoint.engine import schema_refs
    from dewpoint.sdk import manifest

    assert (manifest.SCHEMA_ONE, manifest.SCHEMA_LIST, manifest.SCHEMA_MAP) == (
        schema_refs.SCHEMA_ONE,
        schema_refs.SCHEMA_LIST,
        schema_refs.SCHEMA_MAP,
    )


@pytest.mark.parametrize("name", ["a~1b", "a~0b", "a%25b", "a/b", "a b", "a\n"])  # a URL parser drops the newline
def test_defs_names_are_limited_to_plain_characters(name: str) -> None:
    schema = {"$defs": {name: {"type": "string"}}, "properties": {"v": {"$ref": f"#/$defs/{name}"}}}
    assert any("names" in p for p in ref_problems(schema)), ref_problems(schema)


def doubling(levels: int, via: str) -> dict[str, Any]:
    """A schema whose definition `d<i>` refers twice to `d<i+1>` through `via`: 2**levels parts written out."""
    again = lambda i: {"$ref": f"#/$defs/d{i + 1}"}  # noqa: E731
    shape = {
        "allOf": lambda i: {"allOf": [again(i), again(i)]},
        "anyOf": lambda i: {"anyOf": [again(i), again(i)]},
        "oneOf": lambda i: {"oneOf": [again(i), again(i)]},
        "properties": lambda i: {"properties": {"a": again(i), "b": again(i)}},
        "items+prefixItems": lambda i: {"prefixItems": [again(i)], "items": again(i)},
        "if+then": lambda i: {"if": again(i), "then": again(i)},
    }[via]
    defs: dict[str, Any] = {f"d{i}": shape(i) for i in range(levels)}
    defs[f"d{levels}"] = {"type": "string"}
    return {"type": "object", "properties": {"k": {"$ref": "#/$defs/d0"}}, "$defs": defs}


def chain(n: int) -> dict[str, Any]:
    """`d0` refers to `d1`, and so on to `d<n>`: the root at depth 1, `d<n>` at depth n + 2."""
    defs: dict[str, Any] = {f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(n)}
    defs[f"d{n}"] = {"type": "string"}
    return {"$ref": "#/$defs/d0", "$defs": defs}


VIAS = ["allOf", "anyOf", "oneOf", "properties", "items+prefixItems", "if+then"]


@pytest.mark.parametrize("via", VIAS)
def test_a_schema_that_doubles_at_each_level_is_over_the_limit(via: str) -> None:
    assert extent(doubling(40, via)).parts == MAX_PARTS + 1


def test_a_small_schema_is_counted_exactly() -> None:
    shared = {"$ref": "#/$defs/s"}
    schema = {"type": "object", "properties": {"a": shared, "b": shared}, "$defs": {"s": {"type": "string"}}}
    assert extent(schema) == Extent(parts=5, depth=3)  # the root, a, s, b, s; the root holds a, which is s
    assert extent(doubling(3, "allOf")) == Extent(parts=1 + 1 + (1 + 2) * 7 + 8, depth=2 + 2 * 3 + 1)


def test_a_definition_nothing_refers_to_is_measured_too() -> None:
    """Some readers walk every definition, used or not: the largest one is the schema's extent."""
    assert extent({"type": "object", "$defs": {"s": {"items": {"type": "string"}}}}) == Extent(parts=2, depth=2)
    assert extent({"type": "object", "$defs": chain(2000)["$defs"]}).depth == MAX_DEPTH + 1
    assert extent({"type": "object", "$defs": doubling(40, "allOf")["$defs"]}).parts == MAX_PARTS + 1
    assert extent({"type": "object", "$defs": chain(30)["$defs"]}) == Extent(parts=31, depth=31)


def test_a_chain_of_references_is_as_deep_as_it_is_long() -> None:
    assert extent(chain(30)) == Extent(parts=32, depth=32)
    assert extent(chain(5000)).depth == MAX_DEPTH + 1


def test_nesting_counts_across_a_reference() -> None:
    def nested(levels: int, inside: dict[str, Any]) -> dict[str, Any]:
        for _ in range(levels):
            inside = {"items": inside}
        return inside

    schema = {**nested(40, {"$ref": "#/$defs/more"}), "$defs": {"more": nested(40, {"type": "string"})}}
    assert extent(schema).depth == MAX_DEPTH + 1
    assert extent({**nested(20, {"$ref": "#/$defs/more"}), "$defs": {"more": nested(20, {})}}).depth == 42


def test_a_type_that_refers_to_itself_is_small() -> None:
    assert extent(TREE) == Extent(parts=6, depth=6)  # root, its field, Node, children, items, and Node again as one
    both = {
        "$ref": "#/$defs/a",
        "$defs": {"a": {"items": {"$ref": "#/$defs/b"}}, "b": {"items": {"$ref": "#/$defs/a"}}},
    }
    assert extent(both).parts < 10


def test_a_type_that_refers_to_itself_and_doubles_is_over_the_limit() -> None:
    schema = doubling(40, "properties")
    schema["$defs"]["d40"] = {"properties": {"again": {"$ref": "#/$defs/d0"}}}
    assert extent(schema).parts == MAX_PARTS + 1


def test_the_work_grows_with_the_schema_not_with_what_it_writes_out(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    real = schema_refs.subschemas

    def counted(schema: Any) -> Any:
        nonlocal calls
        calls += 1
        return real(schema)

    monkeypatch.setattr(schema_refs, "subschemas", counted)
    work = []
    for levels in (20, 40, 4000):
        calls = 0
        extent(doubling(levels, "allOf"))
        work.append(calls)
    assert work[1] <= 2 * work[0] + 10 and work[2] <= 200 * work[0] + 10


@pytest.mark.parametrize(
    "raw",
    [None, 1, "s", [], True, {"$ref": 3}, {"$ref": "#/$defs/gone"}, {"$ref": "http://x"}, {"$defs": []},
     {"$defs": {"a": True}, "$ref": "#/$defs/a"}, {"$defs": {"a": {"$ref": "#/$defs/a"}}, "$ref": "#/$defs/a"},
     {"properties": [], "allOf": {}, "items": 3, "$defs": {"a": 1}}],
)  # fmt: skip
def test_the_measure_takes_anything(raw: Any) -> None:
    assert extent(raw).parts >= 1
