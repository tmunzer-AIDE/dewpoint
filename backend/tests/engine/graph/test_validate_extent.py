# SPDX-License-Identifier: Apache-2.0
"""A workflow's schema is refused when, written out in full, it is too large or too deep: definitions that refer to
one another several times multiply, and a validator walks every part for each value it checks."""

from typing import Any

import pytest
from jsonschema import Draft202012Validator

from dewpoint.engine.graph.validate import ValidationContext, ValidationResult, validate
from dewpoint.plugins.flow import PLUGIN
from tests.engine.test_schema_refs import TREE, chain, doubling
from tests.support.catalog import catalog
from tests.support.graphs import G, ref
from tests.support.plugins.testkit import TESTKIT

CAT = catalog(PLUGIN, TESTKIT)
LABELS = ["input_schema", "vars_schema"]
SIZE = "Written out in full, this schema has more than 10,000 parts. Refer to each definition fewer times."
DEPTH = "Written out in full, this schema nests more than 64 levels deep. Shorten its chains of references."


def check(g: G) -> ValidationResult:
    return validate(g.build(), ValidationContext(catalog=CAT))


def told(g: G) -> list[tuple[str, str | None, str]]:
    return [(d.code, d.field, d.message) for d in check(g).diagnostics]


def with_schema(label: str, schema: dict[str, Any]) -> G:
    g = G()
    g.settings = {label: schema}
    return g


@pytest.mark.parametrize("label", LABELS)
def test_a_schema_too_large_written_out_is_refused(label: str) -> None:
    assert told(with_schema(label, doubling(18, "allOf"))) == [
        ("settings.schema_too_large", f"/settings/{label}", SIZE)
    ]


@pytest.mark.parametrize("label", LABELS)
def test_a_schema_that_chains_too_deep_is_refused_not_raised(label: str) -> None:
    schema = {"type": "object", "properties": {"k": {"$ref": "#/$defs/d0"}}, "$defs": chain(2000)["$defs"]}
    assert told(with_schema(label, schema)) == [("settings.schema_too_large", f"/settings/{label}", DEPTH)]


@pytest.mark.parametrize("label", LABELS)
def test_a_chain_of_definitions_nothing_refers_to_is_refused_not_raised(label: str) -> None:
    schema = {"type": "object", "properties": {"k": {"type": "string", "default": ""}}, "$defs": chain(2000)["$defs"]}
    assert told(with_schema(label, schema)) == [("settings.schema_too_large", f"/settings/{label}", DEPTH)]


def test_two_definitions_each_nested_deep_are_refused_together() -> None:
    def nested(levels: int, inside: dict[str, Any]) -> dict[str, Any]:
        for _ in range(levels):
            inside = {"type": "array", "items": inside}
        return inside

    part = {"k": nested(30, {"$ref": "#/$defs/more"})}
    schema = {"type": "object", "properties": part, "$defs": {"more": nested(40, {"type": "string"})}}
    assert told(with_schema("input_schema", schema)) == [("settings.schema_too_large", "/settings/input_schema", DEPTH)]


@pytest.mark.parametrize("label", LABELS)
def test_a_refused_schema_is_never_handed_to_the_library(label: str, monkeypatch: pytest.MonkeyPatch) -> None:
    refused = doubling(18, "allOf")
    refused["properties"]["k"]["default"] = "a"
    seen: list[Any] = []
    checking, building = Draft202012Validator.check_schema, Draft202012Validator.__init__

    def checked(schema: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(schema)
        return checking(schema, *args, **kwargs)

    def built(self: Any, schema: Any, *args: Any, **kwargs: Any) -> None:
        seen.append(schema)
        building(self, schema, *args, **kwargs)

    monkeypatch.setattr(Draft202012Validator, "check_schema", checked)
    monkeypatch.setattr(Draft202012Validator, "__init__", built)
    check(with_schema(label, refused))
    assert seen  # the other schema is checked, against the library's own
    assert not [schema for schema in seen if isinstance(schema, dict) and "d0" in schema.get("$defs", {})]


def test_a_step_reading_or_assigning_through_a_refused_schema_validates_at_once() -> None:
    g = G()
    g.node("set", "flow.set_variables@1", {"assignments": {"k": ref("trigger.k")}})
    g.node("read", "flow.transform@1", {"fields": {"a": ref("vars.k"), "b": ref("trigger.k")}})
    g.edge("set", "read")
    g.settings = {"vars_schema": doubling(18, "allOf"), "input_schema": doubling(18, "properties")}
    found = [(code, field) for code, field, _ in told(g)]
    assert found[:2] == [
        ("settings.schema_too_large", "/settings/input_schema"),
        ("settings.schema_too_large", "/settings/vars_schema"),
    ]


def test_a_typed_default_in_a_refused_schema_is_still_reported() -> None:
    schema = doubling(18, "allOf")
    schema["$defs"]["d18"] = {"type": "string", "x-sensitive": True, "default": "tok"}
    found = [(code, field) for code, field, _ in told(with_schema("input_schema", schema))]
    assert found == [
        ("settings.schema_too_large", "/settings/input_schema"),
        ("sensitive.default", "/settings/input_schema/$defs/d18"),
    ]


def test_a_recursive_type_validates_as_before() -> None:
    assert told(with_schema("input_schema", TREE)) == []


def test_a_schema_with_a_bad_reference_keeps_its_own_diagnostic() -> None:
    schema = {"type": "object", "properties": {"k": {"$ref": "#/$defs/gone"}}}
    assert [code for code, _, _ in told(with_schema("input_schema", schema))] == ["settings.unresolvable_ref"]
