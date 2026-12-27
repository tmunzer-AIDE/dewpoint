# SPDX-License-Identifier: Apache-2.0
"""Which schemas Dewpoint's own check reads."""

from typing import Any

import pytest

from dewpoint.engine import schema_check
from dewpoint.engine.registry.catalog import spec_from_manifest
from dewpoint.engine.schema_check import (
    IGNORED,
    MAX_UNREAD,
    MAX_UNREAD_TEXT,
    OWN_REFUSED,
    SUPPORTED,
    Unread,
    unread,
)
from dewpoint.plugins.email import PLUGIN as EMAIL
from dewpoint.plugins.flow import PLUGIN as FLOW
from dewpoint.plugins.http import PLUGIN as HTTP
from dewpoint.plugins.mist import PLUGIN as MIST
from dewpoint.plugins.syslog import PLUGIN as SYSLOG
from dewpoint.plugins.webhook import PLUGIN as WEBHOOK
from tests.support.plugins.testkit import TESTKIT

WELL_FORMED: dict[str, list[Any]] = {
    "type": ["string", ["string", "null"], ["null", "boolean", "object", "array", "number", "integer"]],
    "enum": [[], [1, "a", None, {"pattern": 1}]],
    "const": [None, 1, {"unknown": 1}, []],
    "properties": [{}, {"a": {}, "b": True}],
    "required": [[], ["a"]],
    "additionalProperties": [False, {"type": "string"}],
    "propertyNames": [{"maxLength": 3}, True],
    "items": [{}, False],
    "minItems": [0, 2, 2.0],
    "maxItems": [0, 2],
    "uniqueItems": [True, False],
    "minLength": [0, 1],
    "maxLength": [10**30],
    "pattern": ["", "^a+$"],
    "minimum": [-1, 1.5],
    "maximum": [0, 10**30],
    "minProperties": [0],
    "maxProperties": [3],
    "allOf": [[{}], [True, {"type": "string"}]],
    "anyOf": [[False]],
    "oneOf": [[{}, {}]],
    "not": [{}, False],
    "$ref": ["#/$defs/a", ""],
    "$defs": [{}, {"a": {}}],
    "prefixItems": [[], [{}, True]],
    "contains": [{}],
    "minContains": [0],
    "maxContains": [1],
    "exclusiveMinimum": [0],
    "exclusiveMaximum": [1.5],
    "multipleOf": [1, 0.5],
    "if": [{}],
    "then": [True],
    "else": [{}],
    "dependentRequired": [{}, {"a": [], "b": ["c"]}],
    "dependentSchemas": [{}, {"a": {}, "b": False}],
}

MALFORMED: dict[str, list[Any]] = {
    "type": ["str", [], ["string", "string"], ["str"], [1], [["string"]], 1, None, {}],
    "enum": ["a", {}, None],
    "properties": [[], None, {"a": 1}],
    "required": ["a", [1], {}, [["a"]]],
    "additionalProperties": [None, 1, [], "no"],
    "propertyNames": [[{}]],
    "items": [[{}], None],
    "minItems": [-1, 1.5, "1", True, None],
    "maxItems": [-1.0],
    "uniqueItems": [1, "true", None],
    "minLength": [float("inf")],
    "maxLength": [[1]],
    "pattern": ["(", "a{99999999999999999999}", "(" * 5000 + ")" * 5000, "(?u)(?a)x", "(?a)(?u)x", 1, None],
    "minimum": ["0", True, None, float("nan"), float("inf"), float("-inf")],
    "maximum": [[], float("nan"), float("inf"), float("-inf")],
    "minProperties": [False],
    "maxProperties": [{}],
    "allOf": [[], {}, [1], None],
    "anyOf": [[], [{}, "a"]],
    "oneOf": [[], True],
    "not": [[], 0],
    "$ref": [1, None, ["#/$defs/a"]],
    "$defs": [[], {"a": "b"}],
    "prefixItems": [{}, [None], True],
    "contains": ["a"],
    "minContains": [-1],
    "maxContains": [0.5],
    "exclusiveMinimum": [True, float("nan"), float("inf"), float("-inf")],
    "exclusiveMaximum": ["1", float("nan"), float("inf"), float("-inf")],
    "multipleOf": [0, -1, "2", True, float("nan"), float("inf"), float("-inf")],
    "if": [1],
    "then": [None],
    "else": [[]],
    "dependentRequired": [[], {"a": "b"}, {"a": [1]}],
    "dependentSchemas": [[], {"a": []}],
}

NOT_JSON_SCHEMAS: list[Any] = [None, 0, 1, 1.5, "", "s", [], [1], [{}]]


def test_the_supported_keywords_are_the_designs() -> None:
    assert SUPPORTED == set(WELL_FORMED)
    assert set(MALFORMED) == SUPPORTED - {"const"}  # any value is a constant
    assert IGNORED == {
        "title",
        "description",
        "default",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
        "$comment",
        "format",
        "$schema",
    }
    assert OWN_REFUSED == {"pattern", "uniqueItems"}


@pytest.mark.parametrize(("keyword", "value"), [(k, v) for k, values in WELL_FORMED.items() for v in values])
def test_a_supported_keyword_reads(keyword: str, value: Any) -> None:
    assert unread({keyword: value}) == []


@pytest.mark.parametrize(("keyword", "value"), [(k, v) for k, values in MALFORMED.items() for v in values])
def test_a_malformed_value_is_named_at_its_place(keyword: str, value: Any) -> None:
    assert unread({"properties": {"p": {keyword: value}}}) == [Unread("/properties/p", keyword, "malformed")]


def test_annotations_are_ignored_whatever_they_hold() -> None:
    schema = {k: {"unknown": 1} for k in IGNORED - {"$schema"}} | {"x-anything": {"$id": 1}, "x-": None}
    assert unread(schema) == []
    assert unread({"$schema": "https://json-schema.org/draft/2020-12/schema"}) == []
    assert unread(True) == []
    assert unread(False) == []


@pytest.mark.parametrize(
    "keyword",
    [
        "unevaluatedProperties",
        "unevaluatedItems",
        "patternProperties",
        "$id",
        "$anchor",
        "$dynamicRef",
        "dependencies",
        "definitions",
        "additionalItems",
        "extends",
        "contentSchema",
        "made-up",
    ],
)
def test_an_unsupported_keyword_is_named_at_its_place(keyword: str) -> None:
    schema = {"items": {"anyOf": [True, {keyword: {"also-unknown": 1}}]}}
    assert unread(schema) == [Unread("/items/anyOf/1", keyword, "unsupported")]


@pytest.mark.parametrize(
    "uri", ["http://json-schema.org/draft-07/schema#", "https://json-schema.org/draft/2019-09/schema", 1, None]
)
def test_a_root_schema_of_another_draft_is_unsupported(uri: Any) -> None:
    assert unread({"$schema": uri}) == [Unread("", "$schema", "unsupported")]


def test_a_nested_schema_keyword_is_unsupported() -> None:
    schema = {"$defs": {"a": {"$schema": "https://json-schema.org/draft/2020-12/schema"}}}
    assert unread(schema) == [Unread("/$defs/a", "$schema", "unsupported")]


HOLDING_A_BAD_ONE: dict[str, tuple[Any, str]] = {
    **{k: ({"nope": 1}, "") for k in ("additionalProperties", "propertyNames", "items", "contains", "not")},
    **{k: ({"nope": 1}, "") for k in ("if", "then", "else")},
    **{k: ([True, {"nope": 1}], "/1") for k in ("allOf", "anyOf", "oneOf", "prefixItems")},
    **{k: ({"n": {"nope": 1}}, "/n") for k in ("properties", "$defs", "dependentSchemas")},
}


@pytest.mark.parametrize("keyword", sorted(HOLDING_A_BAD_ONE))
def test_every_schema_position_is_walked(keyword: str) -> None:
    value, suffix = HOLDING_A_BAD_ONE[keyword]
    assert unread({keyword: value}) == [Unread(f"/{keyword}{suffix}", "nope", "unsupported")]


def test_the_good_subschemas_beside_a_bad_one_are_still_walked() -> None:
    assert unread({"allOf": [1, {"nope": 1}, "x"]}) == [
        Unread("", "allOf", "malformed"),
        Unread("/allOf/1", "nope", "unsupported"),
    ]


@pytest.mark.parametrize(
    "schema",
    [
        {"pattern": "a"},
        {"properties": {"p": {"items": {"pattern": "a"}}}},
        {"$defs": {"d": {"not": {"uniqueItems": True}}}},
        {"allOf": [{"uniqueItems": False}]},
    ],
)
def test_a_workflows_own_schema_refuses_pattern_and_unique_items(schema: dict[str, Any]) -> None:
    assert unread(schema) == []
    (found,) = unread(schema, own=True)
    assert found.keyword in OWN_REFUSED
    assert found.why == "unsupported"


def test_a_refused_pattern_is_not_judged_by_what_it_holds() -> None:
    assert unread({"pattern": "("}, own=True) == [Unread("", "pattern", "unsupported")]
    assert unread({"uniqueItems": 3}, own=True) == [Unread("", "uniqueItems", "unsupported")]


@pytest.mark.parametrize("holder", ["properties", "$defs", "dependentSchemas", "dependentRequired"])
def test_a_name_chosen_by_the_author_is_not_a_keyword(holder: str) -> None:
    names = ["pattern", "uniqueItems", "$id", "nope", "x-y"]
    sub: Any = [] if holder == "dependentRequired" else {}
    assert unread({holder: dict.fromkeys(names, sub)}, own=True) == []


def test_a_pointer_escapes_the_authors_names() -> None:
    assert unread({"properties": {"a/b~c": {"nope": 1}}}) == [Unread("/properties/a~1b~0c", "nope", "unsupported")]


def test_a_keyword_of_the_authors_is_named_but_no_value_is() -> None:
    found = unread({"properties": {"p": {"required": "secret-value"}}})
    assert "secret-value" not in repr(found)


@pytest.mark.parametrize(
    "plugin", [FLOW, MIST, HTTP, EMAIL, SYSLOG, WEBHOOK, TESTKIT], ids=lambda p: p.manifest()["name"]
)
def test_every_installed_step_types_schemas_read(plugin: Any) -> None:
    specs = [spec_from_manifest(n) for n in plugin.manifest()["nodes"]]
    assert specs
    refused = [
        (spec.type, spec.version, side, found)
        for spec in specs
        for side, schema in (("config", spec.config_schema), ("output", spec.output_schema))
        if (found := unread(schema))
    ]
    assert refused == []


def test_a_deep_schema_is_read_without_recursion() -> None:
    schema: dict[str, Any] = {"nope": 1}
    for _ in range(2_000):
        schema = {"items": schema}
    assert unread(schema) == [Unread("/items" * 2_000, "nope", "unsupported")]


def test_a_wide_schema_is_read() -> None:
    schema = {"properties": {f"p{i}": {"type": "string"} for i in range(100_000)}}
    assert unread(schema) == []
    schema["properties"]["p99999"] = {"type": "nope"}
    assert unread(schema) == [Unread("/properties/p99999", "type", "malformed")]


def test_findings_stop_at_a_limit() -> None:
    # Each pointer repeats the names above it, so a finding for every keyword under one long name would be quadratic.
    schema = {"properties": {"n" * 100: {"allOf": [{"nope": 1} for _ in range(10_000)]}}}
    found = unread(schema)
    assert len(found) == MAX_UNREAD
    assert found[0].pointer == f"/properties/{'n' * 100}/allOf/0"
    assert len(unread({f"nope{i}": 1 for i in range(1_000)})) == MAX_UNREAD


def test_the_findings_pointers_are_limited_in_total() -> None:
    name = "n" * 1_000
    found = unread({"properties": {name: {f"nope{i}": 1 for i in range(200)}}})
    one = len(f"/properties/{name}")
    assert [f.pointer for f in found] == [f"/properties/{name}"] * (MAX_UNREAD_TEXT // one)
    assert [f.keyword for f in found] == [f"nope{i}" for i in range(len(found))]


def test_a_pointer_longer_than_the_limit_is_cut() -> None:
    schema = {"properties": {"n" * 1_000_000: {f"nope{i}": 1 for i in range(200)}}}
    (found,) = unread(schema)
    assert len(found.pointer) == MAX_UNREAD_TEXT
    assert found.pointer.startswith("/properties/nnn") and found.pointer.endswith("n…")
    assert found.keyword == "nope0"


@pytest.mark.parametrize("length", [1_000, 1_000_000])
def test_pointers_are_written_only_for_the_findings_kept(length: int, monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[int] = []
    pointer = schema_check._pointer

    def counted(place: Any) -> str:
        text = pointer(place)
        written.append(len(text))
        return text

    monkeypatch.setattr(schema_check, "_pointer", counted)
    found = unread({"properties": {"n" * length: {f"nope{i}": 1 for i in range(10_000)}}})
    assert len(written) <= len(found) + 1
    assert sum(written) <= MAX_UNREAD_TEXT + written[0]


@pytest.mark.parametrize("value", NOT_JSON_SCHEMAS)
def test_what_is_not_a_schema_does_not_read(value: Any) -> None:
    assert unread(value) == [Unread("", "", "malformed")]


@pytest.mark.parametrize("value", [*NOT_JSON_SCHEMAS, True, {}, {"": None}])
def test_any_json_under_any_keyword_is_answered(value: Any) -> None:
    for keyword in SUPPORTED | IGNORED:
        unread({keyword: value})
        unread({keyword: value}, own=True)
