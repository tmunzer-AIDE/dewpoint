# SPDX-License-Identifier: Apache-2.0
"""Every check of a value against a schema in one validation shares one budget of steps: one that takes too much work
is one error at its place, and no later one runs. A schema holding a keyword the check doesn't read is refused by
name, and nothing is checked against it."""

import dataclasses
import uuid
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from dewpoint.engine import schema_check
from dewpoint.engine.graph import schemas
from dewpoint.engine.graph import validate as validation
from dewpoint.engine.graph.diagnostics import Diagnostic
from dewpoint.engine.graph.schema_messages import problems
from dewpoint.engine.graph.schemas import widen, without_nested_dialects
from dewpoint.engine.graph.validate import SubflowInfo, ValidationContext, ValidationResult, validate
from dewpoint.engine.registry.catalog import Catalog, validate_plugin_manifest
from dewpoint.engine.schema_check import MAX_ERRORS, Budget, TooCostly, errors, fits
from dewpoint.engine.schema_refs import ref_problems, subschemas
from dewpoint.plugins.flow import PLUGIN
from dewpoint.plugins.mist import PLUGIN as MIST_PLUGIN
from tests.engine.graph.library_messages import problems as said_by_the_library
from tests.engine.test_schema_check_agrees import Generated
from tests.engine.test_schema_refs import doubling
from tests.support.catalog import catalog
from tests.support.graphs import G, cel, nid, ref
from tests.support.plugins.testkit import TESTKIT

CAT = catalog(PLUGIN, TESTKIT)
ECHO, SEND, SET, RUN = "testkit.echo@1", "testkit.ambiguous_send@1", "flow.set_variables@1", "flow.run_workflow@1"
CHILD = uuid.UUID(int=9)
DIALECT = "https://json-schema.org/draft/2020-12/schema"
TOO_COSTLY = "Checking this value against its schema takes too much work. Simplify the schema, or the value."
# A type that applies itself twice to the same data: the work doubles with each level of the value.
TWICE = {"$defs": {"A": {"allOf": [{"properties": {"x": {"$ref": "#/$defs/A"}}}] * 2}}}
A = {"$ref": "#/$defs/A"}


def deep(levels: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(levels):
        value = {"x": value}
    return value


COSTLY = deep(16)  # past the budget for the checks


def check(g: G, cat: Catalog = CAT, child: dict[str, Any] | None = None, **kw: Any) -> ValidationResult:
    subflows = {CHILD: SubflowInfo(CHILD, uuid.UUID(int=10), child, {"type": "object"})} if child else {}
    return validate(g.build(), ValidationContext(catalog=cat, subflows=subflows), **kw)


def told(result: ValidationResult) -> list[tuple[str, uuid.UUID | None, str | None]]:
    return [(d.code, d.node, d.field) for d in result.diagnostics]


def variables(**props: Any) -> dict[str, Any]:
    return {"vars_schema": {"type": "object", "properties": props, **TWICE}}


def echo_taking(schema: dict[str, Any]) -> Catalog:
    """The catalogue, `testkit.echo`'s `value` described by `schema`."""
    config = {"type": "object", "properties": {"value": schema}, **TWICE}
    return Catalog(
        dataclasses.replace(spec, config_schema=config) if spec.ref == ECHO else spec
        for spec in (CAT.get(r) for r in (ECHO, SEND, SET, RUN))
        if spec is not None
    )


# ---- the budget ------------------------------------------------------------------------------------------------------


def test_an_ordinary_draft_spends_under_a_hundredth_of_the_budget() -> None:
    g = G()
    fields = {f"f{i}": {"type": "string", "maxLength": 200, "default": "a"} for i in range(50)}
    g.settings = {"vars_schema": {"type": "object", "properties": fields}}
    for i in range(20):
        g.node(f"s{i}", SET, {"assignments": {f"f{i}": "some text", f"f{i + 20}": 5}})
        g.node(f"e{i}", ECHO, {"value": {"a": [1, 2, 3]}})
        g.edge(f"s{i}", f"e{i}")
        if i:
            g.edge(f"e{i - 1}", f"s{i}")
    result = check(g)
    assert [(d.code, d.field, d.message) for d in result.diagnostics] == [
        ("config.invalid", f"/assignments/f{i + 20}", "Must be a string.") for i in range(20)
    ]
    assert 0 < result.steps_spent < validation.VALIDATION_STEPS / 100


def a_default() -> tuple[G, dict[str, Any], uuid.UUID | None, str]:
    g = G()
    g.settings = variables(v={**A, "default": COSTLY})
    return g, {}, None, "/settings/vars_schema/properties/v"


def an_assignment() -> tuple[G, dict[str, Any], uuid.UUID | None, str]:
    g = G().node("n", SET, {"assignments": {"v": COSTLY}})
    g.settings = variables(v={**A, "default": {}})
    return g, {}, nid("n"), "/assignments/v"


def a_childs_input() -> tuple[G, dict[str, Any], uuid.UUID | None, str]:
    g = G().node("n", RUN, {"workflow_id": str(CHILD), "input": {"v": COSTLY}})
    return g, {"child": {"type": "object", "properties": {"v": A}, **TWICE}}, nid("n"), "/input"


def a_steps_config() -> tuple[G, dict[str, Any], uuid.UUID | None, str]:
    return G().node("n", ECHO, {"value": COSTLY}), {"cat": echo_taking(A)}, nid("n"), ""


def a_references_default() -> tuple[G, dict[str, Any], uuid.UUID | None, str]:
    g = G().node("n", ECHO, {"value": ref("trigger.v", default=COSTLY)})
    g.settings = {"input_schema": {"type": "object", "properties": {"v": A}, **TWICE}}
    return g, {}, nid("n"), "/value"


def a_references_default_against_its_field() -> tuple[G, dict[str, Any], uuid.UUID | None, str]:
    g = G().node("n", ECHO, {"value": ref("trigger.v", default=COSTLY)})
    g.settings = {"input_schema": {"type": "object", "properties": {"v": {}}}}
    return g, {"cat": echo_taking(A)}, nid("n"), "/value"


PLACES = [
    a_default,
    an_assignment,
    a_childs_input,
    a_steps_config,
    a_references_default,
    a_references_default_against_its_field,
]


@pytest.mark.parametrize("place", PLACES)
def test_a_value_too_costly_to_check_is_one_error_at_its_place(place: Any) -> None:
    g, context, node, field = place()
    found = check(g, **context, steps=validation.VALIDATION_STEPS)
    assert [d for d in found.diagnostics if d.code != "ref.conditional"] == [
        Diagnostic(code="check.too_costly", message=TOO_COSTLY, node=node, field=field)
    ]
    assert not found.ok
    assert found.steps_spent == validation.VALIDATION_STEPS


def test_what_a_costly_check_found_before_it_stopped_is_not_told() -> None:
    g = G().node("n", SET, {"assignments": {"v": [1, COSTLY]}})
    g.settings = variables(v={"type": "array", "prefixItems": [{"type": "string"}, A], "default": []})
    result = check(g, steps=validation.VALIDATION_STEPS)
    assert told(result) == [("check.too_costly", nid("n"), "/assignments/v")]


def test_later_checks_are_skipped_and_the_rest_of_the_validation_goes_on() -> None:
    g = G().node("a", SET, {"assignments": {"v": COSTLY}})
    g.node("b", SET, {"assignments": {"v": COSTLY, "n": "not a number", "gone": 1}}).edge("a", "b")
    g.node("c", ECHO, {"value": ref("steps.nobody.output")}).edge("b", "c")
    g.settings = variables(v={**A, "default": {}}, n={"type": "integer", "default": 1})
    assert told(check(g, steps=validation.VALIDATION_STEPS)) == [
        ("check.too_costly", nid("a"), "/assignments/v"),
        ("ref.unknown_step", nid("c"), "/value"),
        ("vars.undeclared", nid("b"), "/assignments/gone"),
    ]


def test_a_check_nested_too_deep_stops_the_later_ones_with_steps_left() -> None:
    chain = {f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}]} for i in range(200)}
    child = {"type": "object", "properties": {"v": {"$ref": "#/$defs/d0"}}, "$defs": {**chain, "d200": {}}}
    g = G().node("n", RUN, {"workflow_id": str(CHILD), "input": {"v": 1}})
    g.node("d", "flow.delay@1", {"duration_s": "soon"}).edge("n", "d")
    result = check(g, child=child)
    assert told(result) == [("check.too_costly", nid("n"), "/input")]
    assert result.steps_spent < validation.VALIDATION_STEPS


def test_the_type_of_a_variable_without_a_default_is_checked_within_the_budget() -> None:
    g = G().node("n", ECHO, {"value": ref("vars.v")})
    g.settings = {"vars_schema": {"type": "object", "properties": {"v": {"type": "string", "x-sensitive": True}}}}
    assert [d.code for d in check(g).diagnostics] == ["vars.unassigned"]
    assert told(check(g, steps=0)) == [("check.too_costly", None, "/settings/vars_schema/properties/v")]


def test_a_typed_sensitive_value_is_still_reported_when_the_steps_ran_out() -> None:
    g = G().node("a", SET, {"assignments": {"v": COSTLY}}).node("s", SEND, {"token": "tok"}).edge("a", "s")
    g.settings = variables(v={**A, "default": {}})
    assert told(check(g, steps=validation.VALIDATION_STEPS)) == [
        ("check.too_costly", nid("a"), "/assignments/v"),
        ("sensitive.literal", nid("s"), "/token"),
    ]


def test_a_costly_check_at_a_typed_sensitive_place_keeps_its_words_and_names_the_outermost_place() -> None:
    g = G().node("n", SET, {"assignments": {"v": COSTLY}})
    g.settings = {"vars_schema": {"type": "object", "x-sensitive": True, "properties": {"v": A}, **TWICE}}
    found = [d for d in check(g, steps=validation.VALIDATION_STEPS).diagnostics if d.code == "check.too_costly"]
    assert [(d.message, d.field) for d in found] == [(TOO_COSTLY, "/assignments")]


def test_the_same_draft_spends_the_same_steps() -> None:
    g = a_references_default()[0]
    assert check(g, steps=5_000) == check(g, steps=5_000)


# ---- what is told ----------------------------------------------------------------------------------------------------


def test_what_a_run_computes_takes_no_room_from_what_is_wrong() -> None:
    schema = {"type": "object", "additionalProperties": {"type": "string"}}
    value = {**{f"r{i}": None for i in range(3 * MAX_ERRORS)}, "wrong": 5}
    computed = [(f"r{i}",) for i in range(3 * MAX_ERRORS)]
    assert problems(schema, value, Budget(100_000), computed=computed) == [(("wrong",), "Must be a string.")]


def test_a_problem_under_what_a_run_computes_is_none() -> None:
    schema = {"properties": {"a": {"properties": {"b": {"type": "string"}}}, "ab": {"type": "string"}}}
    value = {"a": {"b": None}, "ab": None}
    assert problems(schema, value, Budget(1_000), computed=[("a",)]) == [(("ab",), "Must be a string.")]


def test_at_most_a_hundred_problems_are_told() -> None:
    assert len(problems({"items": {"type": "string"}}, [1] * 500, Budget(100_000))) == MAX_ERRORS


LONG = [f"name-{i}" for i in range(20_000)]


@pytest.mark.parametrize(
    ("item", "value"),
    [
        ({"required": LONG}, {}),
        ({"const": "k" * 200_000}, 1),
        ({"dependentRequired": {"a": ["b"], **{name: ["b"] for name in LONG}}}, {"a": 1}),
    ],
)
def test_saying_the_problems_is_paid_for(item: dict[str, Any], value: Any) -> None:
    budget = Budget(10_000)
    with pytest.raises(TooCostly):
        problems({"items": item}, [value] * 100, budget)


# ---- a workflow's own schemas ----------------------------------------------------------------------------------------

LABELS = ["input_schema", "vars_schema"]


def refused(label: str, inner: dict[str, Any], value: Any = "text") -> list[tuple[str, str | None, str]]:
    """What a draft says whose field `k` is described by `inner`, given a value `inner` would refuse."""
    g = G().node("n", SET, {"assignments": {"k": value}})
    k = {**inner, "type": "integer", "default": value}
    g.settings = {label: {"type": "object", "properties": {"k": k}}}
    return [(d.code, d.field, d.message) for d in check(g).diagnostics if d.code != "vars.undeclared"]


@pytest.mark.parametrize("label", LABELS)
@pytest.mark.parametrize(
    ("keyword", "rule"),
    [
        ("uniqueItems", True),
        ("unevaluatedProperties", False),
        ("unevaluatedItems", {"type": "string"}),
        ("$schema", "https://json-schema.org/draft/2020-12/schema"),
        ("dependencies", {"a": ["b"]}),
        ("definitions", {"a": {}}),
        ("additionalItems", False),
        ("minLenght", 3),
        ("a/b", 3),
    ],
)
def test_a_keyword_the_check_doesnt_read_is_refused_and_nothing_checked(label: str, keyword: str, rule: Any) -> None:
    at = f"/settings/{label}/properties/k/{keyword.replace('/', '~1')}"
    message = f"`{keyword}` isn't supported in a workflow's schemas."
    if keyword == "$schema":
        message = "`$schema` may only be written at the top of a schema, naming JSON Schema 2020-12."
    assert refused(label, {keyword: rule}) == [("settings.unsupported_keyword", at, message)]


@pytest.mark.parametrize("label", LABELS)
def test_a_dialect_other_than_the_one_read_is_refused(label: str) -> None:
    g = G()
    g.settings = {label: {"type": "object", "$schema": "https://json-schema.org/draft/2020-12/schema"}}
    assert check(g).ok
    g.settings = {label: {"type": "object", "$schema": "http://json-schema.org/draft-07/schema#"}}
    assert told(check(g)) == [("settings.unsupported_keyword", None, f"/settings/{label}/$schema")]


@pytest.mark.parametrize("label", LABELS)
@pytest.mark.parametrize("keyword", ["pattern", "patternProperties"])
def test_a_regular_expression_keeps_its_own_words(label: str, keyword: str) -> None:
    rule: Any = "^a" if keyword == "pattern" else {"^a": {}}
    [(code, field, message)] = refused(label, {keyword: rule})
    assert (code, field) == ("settings.unsupported_keyword", f"/settings/{label}/properties/k/{keyword}")
    assert message.startswith("Regular-expression keywords (`pattern`, `patternProperties`) aren't supported")


@pytest.mark.parametrize("label", LABELS)
@pytest.mark.parametrize(
    ("keyword", "rule"),
    [("enum", "s3cret"), ("required", [["s3cret"]]), ("minimum", "s3cret"), ("properties", {"s3cret": "s3cret"})],
)
def test_a_malformed_keyword_is_refused_without_its_value(label: str, keyword: str, rule: Any) -> None:
    at = f"/settings/{label}/properties/k/{keyword}"
    message = f"`{keyword}` isn't written as JSON Schema expects."
    assert refused(label, {keyword: rule}) == [("settings.invalid_schema", at, message)]


def test_a_keyword_named_by_the_reference_rules_is_told_once() -> None:
    g = G()
    g.settings = {"input_schema": {"type": "object", "$id": "a"}}
    assert told(check(g)) == [("settings.unresolvable_ref", None, "/settings/input_schema")]


@pytest.mark.parametrize("label", LABELS)
def test_a_schema_too_large_is_never_handed_to_the_check(label: str, monkeypatch: pytest.MonkeyPatch) -> None:
    large = doubling(18, "allOf")
    large["properties"]["k"]["default"] = "a"
    seen: list[Any] = []
    reading, building = validation.unread, schema_check._Check.__init__

    def read(schema: Any, **kwargs: Any) -> Any:
        seen.append(schema)
        return reading(schema, **kwargs)

    def built(self: Any, schema: Any, *args: Any) -> None:
        seen.append(schema)
        building(self, schema, *args)

    monkeypatch.setattr(validation, "unread", read)
    monkeypatch.setattr(schema_check._Check, "__init__", built)
    g = G().node("n", SET, {"assignments": {"k": "a"}})
    g.settings = {label: large}
    check(g)
    assert len(seen) >= 2  # the other schema is read, and the step's config checked
    assert not [schema for schema in seen if isinstance(schema, dict) and "d0" in schema.get("$defs", {})]


@pytest.mark.parametrize("label", LABELS)
def test_what_the_library_minded_and_the_check_doesnt_is_accepted(label: str) -> None:
    g = G()
    k = {"type": ["array", "null"], "prefixItems": [], "title": 1, "default": None}
    g.settings = {label: {"type": "object", "properties": {"k": k}, "required": ["k", "k"]}}
    assert told(check(g)) == []


# ---- the schemas of others -------------------------------------------------------------------------------------------


def running(input: Any = None) -> G:
    """A draft that runs the child, then reads its output: whole, in part, and with defaults."""
    config = {"workflow_id": str(CHILD), **({} if input is None else {"input": input})}
    g = G().node("n", RUN, config).node("a", ECHO, {"value": ref("steps.n.output", default={})}).edge("n", "a")
    g.node("b", ECHO, {"value": ref("steps.n.output.o", default=3)}).edge("a", "b")
    g.settings = {"outputs": {"all": ref("steps.n.output")}}
    return g


def with_child(g: G, input: Any, output: Any) -> ValidationResult:
    info = SubflowInfo(CHILD, uuid.UUID(int=10), input, output)
    return validate(g.build(), ValidationContext(catalog=CAT, subflows={CHILD: info}))


UNREADABLE = Diagnostic(
    code="check.unreadable_schema",
    message="The workflow this step runs was published with a schema Dewpoint doesn't read. Publish that workflow "
    "again; if it runs other workflows, publish those first.",
    node=nid("n"),
    field="/workflow_id",
)
PLAIN: dict[str, Any] = {"type": "object", "properties": {"o": {"type": "object"}}}
DEEP: dict[str, Any] = {}
for _ in range(3_000):
    DEEP = {"items": DEEP}
UNREAD_CHILD: dict[str, dict[str, Any]] = {  # published before these were refused
    "a refused keyword": {**PLAIN, "unevaluatedProperties": False},
    "a refused keyword below": {"type": "object", "properties": {"o": {"unevaluatedProperties": False}}},
    "another dialect": {**PLAIN, "$schema": "http://json-schema.org/draft-07/schema#"},
    "a reference to nothing": {"type": "object", "properties": {"o": {"$ref": "#/$defs/no"}}},
    "definitions that aren't": {"$defs": 5},
    "properties that aren't": {"type": "object", "properties": 5},
    "nested past the stack": {"type": "object", "properties": {"o": DEEP}},
}


@pytest.mark.parametrize("shape", UNREAD_CHILD)
@pytest.mark.parametrize("which", ["input", "output"])
def test_a_child_whose_schemas_arent_read_is_told_once_at_the_step_that_runs_it(which: str, shape: str) -> None:
    schemas = {"input": PLAIN, "output": PLAIN, which: UNREAD_CHILD[shape]}
    result = with_child(running({"o": "s3cret"}), **schemas)  # an input neither schema takes: it isn't checked
    assert result.diagnostics == (UNREADABLE,)
    assert result.output_schema["properties"] == {"all": {}}


def test_a_literal_value_given_to_a_child_that_isnt_read_isnt_checked() -> None:
    envelope = {"$value": {"kind": "literal", "value": 5}}
    unread_child = {"type": "object", "properties": {"o": {"type": "string"}}, "unevaluatedProperties": False}
    assert with_child(running({"o": envelope}), unread_child, PLAIN).diagnostics == (UNREADABLE,)


def test_a_child_that_isnt_read_is_told_at_each_step_that_runs_it_and_read_once(monkeypatch: Any) -> None:
    seen: list[Any] = []
    reading = validation.unread
    monkeypatch.setattr(validation, "unread", lambda schema, **kw: seen.append(schema) or reading(schema, **kw))
    g = running({}).node("m", RUN, {"workflow_id": str(CHILD), "input": {}}).edge("b", "m")
    found = with_child(g, PLAIN, UNREAD_CHILD["a refused keyword"]).diagnostics
    assert [(d.code, d.node) for d in found] == [("check.unreadable_schema", nid(k)) for k in ("n", "m")]
    assert len(seen) == 4  # this draft's two schemas, and the child's two


def test_a_dialect_nested_in_a_childs_schemas_is_carried_nowhere() -> None:
    """An older version's output that kept a whole input naming its dialect; the workflow over it; and one over that."""
    kept = {"type": "object", "properties": {"k": {"type": "string"}}, "$schema": DIALECT}
    old = {"type": "object", "properties": {"o": kept}, "required": ["o"], "additionalProperties": False}
    before = repr(old)
    middle = with_child(running({"o": {"k": "a"}}), old, old)
    assert middle.diagnostics == () and "$schema" not in repr(middle.output_schema)
    plain = {**old, "properties": {"o": {k: v for k, v in kept.items() if k != "$schema"}}}
    assert middle == with_child(running({"o": {"k": "a"}}), plain, plain)
    top = with_child(running(), {"type": "object"}, middle.output_schema)
    assert [d for d in top.diagnostics if d.code != "ref.unknown_field"] == []
    assert "$schema" not in repr(top.output_schema)
    assert repr(old) == before
    wrong = with_child(running({"o": {"k": 1}}), old, old)
    assert told(wrong) == [("config.invalid", nid("n"), "/input/o/k")]


def test_only_a_schemas_dialect_is_left_out_of_a_child() -> None:
    data = {"$schema": "kept"}
    field = {"const": data, "default": data, "enum": [data], "examples": [data], "$schema": DIALECT}
    named = {"properties": {"$schema": {"type": "string", "$schema": DIALECT}}}
    schema = {"$schema": DIALECT, "properties": {"a": field, "b": named}, "anyOf": [field, True]}
    plain = {k: v for k, v in field.items() if k != "$schema"}
    assert without_nested_dialects(schema) == {
        "$schema": DIALECT,
        "properties": {"a": plain, "b": {"properties": {"$schema": {"type": "string"}}}},
        "anyOf": [plain, True],
    }


def test_a_childs_list_that_must_not_repeat_an_item_is_still_checked() -> None:
    unique = {"type": "object", "properties": {"a": {"uniqueItems": True}}}  # read, where it isn't one's own
    g = G().node("n", RUN, {"workflow_id": str(CHILD), "input": {"a": [1, 1]}})
    assert told(check(g, child=unique)) == [("config.invalid", nid("n"), "/input/a")]


def test_a_whole_trigger_kept_by_a_step_is_still_a_schema_the_check_reads() -> None:
    g = G().node("t", "flow.transform@1", {"fields": {"all": ref("trigger")}})
    g.node("n", ECHO, {"value": ref("steps.t.output", default={"all": {}})}).edge("t", "n")
    g.settings = {"input_schema": {"type": "object", "$schema": DIALECT}, "outputs": {"o": ref("steps.n.output.value")}}
    plain = {**g.settings, "input_schema": {"type": "object"}}
    with_dialect = check(g)
    g.settings = plain
    assert with_dialect.diagnostics == check(g).diagnostics
    assert "$schema" not in repr(with_dialect.output_schema)


@pytest.mark.parametrize("dialect", [{}, {"$schema": DIALECT}])
@pytest.mark.parametrize("choice", ["anyOf", "allOf"])
def test_an_input_with_a_choice_at_its_root_kept_by_a_step_fits_its_default(choice: str, dialect: Any) -> None:
    g = G().node("t", "flow.transform@1", {"fields": {"all": ref("trigger", default={"k": "x", "a": 1, "b": 2})}})
    g.node("n", ECHO, {"value": ref("steps.t.output.all.k")}).edge("t", "n")
    props = {"k": {"type": "string"}, "a": {}, "b": {}}
    branches = [{"required": ["a"]}, {"required": ["b"]}]
    schema = {"type": "object", "properties": props, "required": ["k"], choice: branches}
    g.settings = {"input_schema": {**schema, **dialect}}
    assert told(check(g)) == []


@pytest.mark.parametrize(("value", "refused"), [("y", False), (5, True)])
@pytest.mark.parametrize("nested", [{"b": {}}, {"a": {"type": "integer"}}])
def test_a_variable_with_definitions_of_its_own_is_read_by_the_roots(nested: Any, value: Any, refused: bool) -> None:
    g = G().node("n", SET, {"assignments": {"v": value}})
    v = {"$ref": "#/$defs/a", "$defs": nested, "default": value}
    g.settings = {"vars_schema": {"type": "object", "properties": {"v": v}, "$defs": {"a": {"type": "string"}}}}
    result = check(g)
    if refused:  # the default and the assignment by the same definition
        assert told(result) == [
            ("vars.bad_default", None, "/settings/vars_schema/properties/v"),
            ("config.invalid", nid("n"), "/assignments/v"),
        ]
        assert result.diagnostics[1].message == "Must be a string."
    else:
        assert told(result) == []


# ---- a schema the check can't read is told, and never raised


def test_a_mistake_of_ours_is_raised_and_never_told_as_the_drafts() -> None:
    def broken(schema: Any, value: Any, budget: Budget) -> bool:
        raise ValueError("a mistake of ours")

    report: list[Diagnostic] = []
    with pytest.raises(ValueError, match="a mistake of ours"):
        validation._Checks(9).run(broken, {}, 1, True, report, field="/x")
    with pytest.raises(schema_check.NotRead):  # the schemas were read before: one that isn't is a mistake of ours too
        validation._Checks(9).run(fits, {"unevaluatedProperties": False}, 1, True, report, field="/x")
    assert report == []
    for schema in ({"unevaluatedProperties": False}, {"$ref": "#/$defs/gone"}, 5):
        for asked in (lambda s: list(errors(s, 1, Budget(9))), lambda s: fits(s, 1, Budget(9))):
            with pytest.raises(schema_check.NotRead):
                asked(schema)
    with pytest.raises(schema_check.NotRead):
        widen({"unevaluatedProperties": False}, 1, Budget(9))


MALFORMED: list[dict[str, Any]] = [
    {"properties": [1]}, {"$defs": 5}, {"allOf": 5}, {"allOf": [5]}, {"properties": {"v": 5}}, {"required": 5},
    {"items": 5}, {"enum": 5}, {"dependentSchemas": [1]}, {"type": ["a", {}]}, {"type": 5}, {"$ref": 5},
    {"propertyNames": [{"x-sensitive": True}]}, {"dependentRequired": 5}, {"if": [1]},
]  # fmt: skip


@pytest.mark.parametrize("label", LABELS)
@pytest.mark.parametrize("before", [0, 100])  # as many findings as are kept: the malformed one isn't among them
@pytest.mark.parametrize("bad", MALFORMED)
def test_a_draft_with_a_malformed_schema_is_refused_never_raised(label: str, before: int, bad: dict[str, Any]) -> None:
    g = G().node("s", SET, {"assignments": {"v": "y"}}).node("e", ECHO, {"value": ref("trigger.v", default="z")})
    g.edge("s", "e").settings = {label: {**{f"zz{i}": 1 for i in range(before)}, **bad}}
    found = check(g).diagnostics
    assert any((d.field or "").startswith(f"/settings/{label}") for d in found)
    assert "check.unreadable_schema" not in {d.code for d in found}


def generated(made: Generated) -> tuple[G, dict[str, Any]] | None:
    """A draft whose input, variables, and child's input and output are one generated schema, read with defaults at
    several places, kept by a step and read again; and that schema, as the child's."""
    schema, value = made.pair()
    if not isinstance(schema, dict):
        return None
    root = {**schema, "type": "object", "$schema": DIALECT}
    variables = {"type": "object", "properties": {"v": {**schema, "default": value}}, "$defs": schema["$defs"]}
    g = G().node("s", SET, {"assignments": {"v": value}})
    fields = {"all": ref("trigger", default=value), "a": ref("trigger.a", default=value)}
    fields |= {"v": ref("vars.v", default=value), "deep": ref("vars.v.a[0]", default=value)}
    g.node("t", "flow.transform@1", {"fields": fields}).edge("s", "t")
    g.node("u", "flow.transform@1", {"fields": {f: ref(f"steps.t.output.{f}", default=value) for f in fields}})
    g.edge("t", "u").node("r", RUN, {"workflow_id": str(CHILD), "input": {"a": value}}).edge("u", "r")
    g.node("e", ECHO, {"value": ref("steps.r.output", default=value)}).edge("r", "e")
    g.node("f", ECHO, {"value": ref("steps.u.output", default=value)}).edge("e", "f")
    g.settings = {"input_schema": root, "vars_schema": variables, "outputs": {"o": ref("trigger", default=value)}}
    return g, root


def test_every_schema_built_from_accepted_ones_is_one_the_check_reads() -> None:
    made, usable = Generated(8), 0
    for _ in range(1_000):
        draft = generated(made)
        if draft is None:
            continue
        g, child = draft
        found = with_child(g, child, child).diagnostics  # raises on coming to a schema it doesn't read
        assert "check.unreadable_schema" not in {d.code for d in found}, child
        usable += not any(d.code.startswith("settings.") for d in found)
    assert usable > 100


def test_a_draft_gets_the_diagnostics_the_library_gives(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same validation twice, its checks made by the check and by the JSON Schema library."""

    def problems_by_the_library(schema: Any, value: Any, budget: Budget, *, computed: Any = ()) -> Any:
        said = said_by_the_library(schema, value)
        return [(path, message) for path, message in said if not any(path[: len(c)] == c for c in computed)]

    def fits_by_the_library(schema: Any, value: Any, budget: Budget) -> bool:
        return Draft202012Validator(schema).is_valid(value)

    made, compared, told_of = Generated(31), 0, 0
    for _ in range(1_000):
        draft = generated(made)
        if draft is None:
            continue
        g, child = draft
        by_the_check = with_child(g, child, child)
        with monkeypatch.context() as patched:
            patched.setattr(validation, "problems", problems_by_the_library)
            patched.setattr(validation, "fits", fits_by_the_library)
            patched.setattr(schemas, "fits", fits_by_the_library)
            try:
                by_the_library = with_child(g, child, child)
            except OverflowError:  # its `multipleOf` can't divide a number past a float's range
                continue
        assert by_the_check.diagnostics == by_the_library.diagnostics, child
        assert by_the_check.output_schema == by_the_library.output_schema, child
        compared += 1
        told_of += any(d.code in ("config.invalid", "vars.bad_default") for d in by_the_check.diagnostics)
    assert compared > 500 and told_of > 100


def test_a_step_type_with_a_keyword_the_check_doesnt_read_is_refused_at_registration() -> None:
    m = TESTKIT.manifest()
    assert validate_plugin_manifest(m) == []
    node = next(n for n in m["nodes"] if n["type"] == "testkit.echo")
    node["config_schema"] = {
        **node["config_schema"],
        "unevaluatedProperties": False,
        "$defs": {"a": {"minimum": float("inf")}, "b": {"pattern": "^a", "uniqueItems": True}},
    }
    assert validate_plugin_manifest(m) == [
        "testkit.echo@1: config_schema: /: `unevaluatedProperties` isn't supported",
        "testkit.echo@1: config_schema: /$defs/a: `minimum` isn't written as JSON Schema expects",
    ]


# ---- the type a step builds ------------------------------------------------------------------------------------------

TRANSFORM, LOOP, FILTER = "flow.transform@1", "flow.loop@1", "flow.filter@1"
OUTPUT_TOO_LARGE = (
    "This step's output is made of too many parts to describe. Read fewer whole outputs, or pick the fields you need."
)
TOO_LARGE_IN_ALL = (
    "This workflow's steps describe too many parts in all. Read fewer whole outputs, or pick the fields you need."
)


def chained(steps: int, fields: str, first: Any = 1) -> G:
    """Steps `t0`, `t1`, …: each keeps the whole output of the one before it, once in each field."""
    g = G()
    for i in range(steps):
        g.node(f"t{i}", TRANSFORM, {"fields": {f: ref(f"steps.t{i - 1}.output") if i else first for f in fields}})
        if i:
            g.edge(f"t{i - 1}", f"t{i}")
    return g


def marked_chain(steps: int) -> G:
    """The same, each output twice as large as the one before it and holding a sensitive part."""
    g = chained(steps, "ab", ref("trigger.pin"))
    g.settings = {"input_schema": {"type": "object", "properties": {"pin": SECRET}, "required": ["pin"]}}
    return g


SECRET = {"type": "string", "x-sensitive": True}


def too_large(node: uuid.UUID | None, field: str | None = None, message: str = OUTPUT_TOO_LARGE) -> Diagnostic:
    return Diagnostic(code="step.output_too_large", message=message, node=node, field=field)


def written(schema: Any) -> tuple[int, int]:
    """The parts and the depth of a schema as written, counted plainly."""
    below = [written(sub) for _, sub in subschemas(schema)] if isinstance(schema, dict) else []
    return 1 + sum(parts for parts, _ in below), 1 + max((depth for _, depth in below), default=0)


@pytest.fixture
def copies(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many parts were copied into a type, in its one item."""
    count, copying = [0], schemas._rename_refs

    def counted(node: Any, names: Any) -> Any:
        count[0] += 1
        return copying(node, names)

    monkeypatch.setattr(schemas, "_rename_refs", counted)
    return count


@pytest.mark.parametrize("steps", [16, 24])  # 3 * 2**(i + 1) - 2 parts at step i: past 100,000 at the sixteenth
def test_steps_that_double_their_output_are_refused_at_the_first_past_the_limit(steps: int, copies: list[int]) -> None:
    assert check(chained(steps, "ab")).diagnostics == (too_large(nid("t15")),)
    assert copies[0] < 4 * schemas.MAX_BUILT_PARTS  # each type once for its readers and once for redaction


def test_the_work_follows_the_number_of_steps(monkeypatch: pytest.MonkeyPatch, copies: list[int]) -> None:
    monkeypatch.setattr(schemas, "MAX_BUILT_PARTS", 1_000, raising=False)  # met every ninth step
    check(chained(9, "ab"))
    once, copies[0] = copies[0], 0
    check(chained(18, "ab"))
    assert 0 < copies[0] <= 2.1 * once


def test_steps_that_wrap_their_output_over_and_over_are_refused_and_never_raise() -> None:
    result = check(chained(500, "a"))  # the output of a refused step is unknown, so the count starts again after it
    assert result.diagnostics == tuple(too_large(nid(f"t{i}")) for i in range(63, 500, 64))


def test_sixty_steps_that_wrap_their_output_are_not_refused() -> None:
    g = chained(60, "a")
    g.settings = {"outputs": {"all": ref("steps.t59.output")}}
    result = check(g)
    assert result.diagnostics == () and written(result.output_schema)[1] == 62


def test_ten_reads_of_a_large_output_are_not_refused() -> None:
    large = {"type": "object", "properties": {f"f{i}": {"type": "string"} for i in range(2_399)}}
    specs = [spec for spec in (CAT.get(r) for r in (ECHO, TRANSFORM)) if spec is not None]
    cat = Catalog(dataclasses.replace(s, output_schema=large) if s.ref == ECHO else s for s in specs)
    g = G().node("e", ECHO, {"value": 1})
    g.node("t", TRANSFORM, {"fields": {f"r{i}": ref("steps.e.output") for i in range(10)}}).edge("e", "t")
    g.settings = {"outputs": {"all": ref("steps.t.output")}}
    result = check(g, cat)
    assert result.diagnostics == () and written(result.output_schema)[0] == 24_004


def test_outputs_that_double_past_the_limit_are_refused() -> None:
    g = chained(15, "ab")
    g.settings = {"outputs": {"one": ref("steps.t14.output")}}
    assert check(g).diagnostics == ()
    g.settings = {"outputs": {"one": ref("steps.t14.output"), "two": ref("steps.t14.output")}}
    result = check(g)
    assert result.diagnostics == (too_large(None, "/settings/outputs"),)
    assert result.output_schema == {} and not result.ok


def test_the_output_of_a_refused_step_is_unknown_and_its_readers_are_not_wrong() -> None:
    g = chained(16, "ab")
    g.node("e", ECHO, {"value": ref("steps.t15.output.a.b.nobody", default=1)}).edge("t15", "e")
    g.node("w", ECHO, {"value": ref("steps.t15.output")}).edge("e", "w")
    g.settings = {"outputs": {"all": ref("steps.t15.output")}}
    result = check(g)
    assert result.diagnostics == (too_large(nid("t15")),)
    assert result.output_schema["properties"] == {"all": {}}


TWO = [ref("steps.t14.output"), ref("steps.t14.output")]


BIG_REDACTIONS = [
    (TRANSFORM, {"fields": {"both": {"a": TWO[0], "b": [TWO[1]]}}}),
    (FILTER, {"items": TWO, "predicate": cel("true")}),
    (LOOP, {"items": [1], "collect": {"a": TWO[0], "b": TWO[1]}}),
]


def followed_by(g: G, type_: str, config: dict[str, Any]) -> G:
    g.node("n", type_, config).edge("t14", "n")
    return g if type_ != LOOP else g.node("body", ECHO, {"value": 1}).edge("n", "body", "body")


@pytest.mark.parametrize(("type_", "config"), BIG_REDACTIONS)
def test_a_step_whose_redaction_is_too_large_to_describe_is_refused(
    type_: str, config: dict[str, Any], copies: list[int]
) -> None:
    check(marked_chain(15))
    before, copies[0] = copies[0], 0
    result = check(followed_by(marked_chain(15), type_, config))
    assert result.diagnostics == (too_large(nid("n")),)
    assert str(nid("n")) not in result.step_schemas
    assert copies[0] <= before + 1  # nothing of the refused type was copied: at most a field written as a literal


@pytest.mark.parametrize(("type_", "config"), BIG_REDACTIONS)
def test_a_step_with_nothing_to_redact_builds_no_redaction(
    type_: str, config: dict[str, Any], copies: list[int]
) -> None:
    check(chained(15, "ab"))
    before, copies[0] = copies[0], 0
    result = check(followed_by(chained(15, "ab"), type_, config))
    assert result.diagnostics == () and result.step_schemas == {}
    assert copies[0] <= before + 1


def readers(g: G, last: str, count: int, field: str = "a") -> G:
    """`count` steps after `last`, side by side, each keeping its whole output."""
    for i in range(count):
        g.node(f"r{i}", TRANSFORM, {"fields": {field: ref(f"steps.{last}.output")}}).edge(last, f"r{i}")
    return g


def test_steps_that_together_describe_too_many_parts_are_refused(copies: list[int]) -> None:
    """98,302 parts read whole: the chain that makes them takes 196,590 parts, each reader 98,304."""
    g = readers(chained(15, "ab"), "t14", 30)
    result = check(g)
    order = [n.id for n in g.build().nodes if n.key.startswith("r")]
    refused = {d.node for d in result.diagnostics}
    assert set(result.diagnostics) == {too_large(node, message=TOO_LARGE_IN_ALL) for node in refused}
    assert len(result.diagnostics) == len(refused) == 30 - 8 and refused < set(order)
    assert 900_000 < copies[0] <= schemas.MAX_BUILT_TOTAL


def test_a_refused_type_takes_nothing_from_the_total(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schemas, "MAX_BUILT_TOTAL", 30, raising=False)
    g = chained(3, "ab").node("s", TRANSFORM, {"fields": {"a": 1, "b": 1}}).edge("t2", "s")  # 4, 10, 22 and 4 parts
    assert check(g).diagnostics == (too_large(nid("t2"), message=TOO_LARGE_IN_ALL),)
    assert check(g).diagnostics == check(g).diagnostics  # each validation has a total of its own


def test_outputs_past_the_total_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schemas, "MAX_BUILT_TOTAL", 30, raising=False)
    g = chained(2, "ab")
    g.settings = {"outputs": {"one": ref("steps.t1.output")}}  # 4, 10 and 12
    assert check(g).diagnostics == ()
    g.settings = {"outputs": {"one": ref("steps.t1.output"), "two": ref("steps.t1.output")}}
    result = check(g)
    assert result.diagnostics == (too_large(None, "/settings/outputs", TOO_LARGE_IN_ALL),)
    assert result.output_schema == {}


def test_a_redaction_counts_in_the_total(monkeypatch: pytest.MonkeyPatch) -> None:
    child = {"type": "object", "properties": {"pin": SECRET, "n": {}}}  # 3 parts
    info = SubflowInfo(CHILD, uuid.UUID(int=10), {"type": "object"}, child)
    g = G().node("n", RUN, {"workflow_id": str(CHILD), "input": {}})
    g.node("t", TRANSFORM, {"fields": {"a": ref("steps.n.output")}}).edge("n", "t")  # 5 parts, twice
    context = ValidationContext(catalog=CAT, subflows={CHILD: info})
    for total, refused in ((2, ["n", "t"]), (12, ["t"]), (15, [])):  # the outputs, though none: 2 parts
        monkeypatch.setattr(schemas, "MAX_BUILT_TOTAL", total, raising=False)
        found = validate(g.build(), context)
        assert [d.node for d in found.diagnostics] == [nid(k) for k in refused]
        assert set(found.step_schemas) == {str(nid(k)) for k in ("n", "t") if k not in refused}


def test_four_hundred_steps_that_keep_a_large_output_are_not_refused() -> None:
    large = {"type": "object", "properties": {f"f{i}": {"type": "string"} for i in range(2_399)}}
    specs = [spec for spec in (CAT.get(r) for r in (ECHO, TRANSFORM)) if spec is not None]
    cat = Catalog(dataclasses.replace(s, output_schema=large) if s.ref == ECHO else s for s in specs)
    assert check(readers(G().node("e", ECHO, {"value": 1}), "e", 400), cat).diagnostics == ()


@pytest.mark.parametrize("type_", [TRANSFORM, LOOP])
def test_a_type_read_whole_is_copied_once_however_deep_it_is_written(type_: str, copies: list[int]) -> None:
    def copied(levels: int) -> int:
        value: Any = ref("steps.t8.output")
        for i in range(levels):
            value = [value] if i % 2 else {"a": value}
        g = marked_chain(9).node("n", type_, {"fields": {"f": value}} if type_ == TRANSFORM else
                                 {"items": [1], "collect": value}).edge("t8", "n")  # fmt: skip
        if type_ == LOOP:
            g.node("body", ECHO, {"value": 1}).edge("n", "body", "body")
        copies[0] = 0
        assert check(g).diagnostics == ()
        return copies[0]

    assert copied(40) <= copied(2) + 2 * 40


def test_definitions_deep_in_a_config_are_named_by_every_place_above_them() -> None:
    """The names stored with a version: `f<index>.` for each field or position, the outermost first."""
    g = G()
    fields = {"a": 1, "b": {"c": 1, "d": 1, "e": [1, 1, 1, ref("trigger.k"), ref("trigger.k")]}}
    g.node("n", TRANSFORM, {"fields": fields})
    key = {"properties": {"pin": SECRET, "next": {"$ref": "#/$defs/Key"}}}
    schema = {"type": "object", "properties": {"k": {"items": {"$ref": "#/$defs/Key"}}}, "required": ["k"]}
    g.settings = {"input_schema": {**schema, "$defs": {"Key": key}}}
    names = ["f1.f2.f3.Key", "f1.f2.f4.Key"]
    items = [{}, {}, {}, *({"items": {"$ref": f"#/$defs/{name}"}} for name in names)]
    marks = {"pin": {"x-sensitive": True}}
    assert check(g).step_schemas[str(nid("n"))]["output"] == {
        "properties": {"a": {}, "b": {"properties": {"c": {}, "d": {}, "e": {"prefixItems": items}}}},
        "$defs": {n: {"properties": {**marks, "next": {"$ref": f"#/$defs/{n}"}}} for n in names},
    }


def test_a_type_too_large_is_told_once_and_quotes_nothing() -> None:
    g = marked_chain(15)
    g.node("n", TRANSFORM, {"fields": {"s3cret": TWO[0], "b": TWO[1], "c": {"d": TWO[0], "e": TWO[1]}}}).edge(
        "t14", "n"
    )
    assert check(g).diagnostics == (too_large(nid("n")),)


def test_the_size_kept_for_a_type_is_the_size_it_has(monkeypatch: pytest.MonkeyPatch) -> None:
    building, compared = schemas.Sizes.build, 0

    def checked(self: schemas.Sizes, props: Any, required: Any) -> Any:
        nonlocal compared
        built = building(self, props, required)
        parts, depth = written(built)
        kept = self.of(built)
        assert kept == schemas.Sizes().of(built)  # in the validation, and alone
        assert (kept.parts + kept.defs, max(kept.depth, 1 + kept.defs_depth)) == (parts, depth)
        assert schemas.parts(built) == parts
        compared += 1
        return built

    monkeypatch.setattr(schemas.Sizes, "build", checked)
    made = Generated(5)
    for _ in range(300):
        draft = generated(made)
        if draft is not None:
            with_child(draft[0], draft[1], draft[1])
    assert compared > 300


def test_a_type_built_here_is_not_read_again_to_measure_it() -> None:
    sizes = schemas.Sizes()
    item = {"$ref": "#/$defs/A", "$defs": {"A": {"items": {"type": "string"}}}}
    built = sizes.build({"a": item, "b": item}, [])
    size = sizes.of(built)
    assert size.parts + size.defs == written(built)[0]
    built["properties"].clear()
    built["$defs"].clear()
    assert sizes.of({"$defs": built["$defs"], "properties": built["properties"], "additionalProperties": False}) == size


def test_a_definition_goes_no_deeper_when_the_type_that_holds_it_is_wrapped() -> None:
    nested: dict[str, Any] = {}
    for _ in range(40):
        nested = {"items": nested}
    built: Any = {"$ref": "#/$defs/A", "$defs": {"A": nested}}
    sizes = schemas.Sizes()
    for _ in range(63):
        built = sizes.build({"a": built}, [])
    assert written(built)[1] == 64
    with pytest.raises(schemas.TooLarge):
        sizes.build({"a": built}, [])


def test_a_type_far_past_the_limits_is_measured_no_further_than_them() -> None:
    shared: dict[str, Any] = {}
    for _ in range(50):
        shared = {"anyOf": [shared, shared]}  # 2**50 parts written, 50 objects
    assert schemas.MAX_BUILT_PARTS < schemas.parts(shared) < 2 * schemas.MAX_BUILT_PARTS
    deep_one: dict[str, Any] = {}
    for _ in range(5_000):
        deep_one = {"items": deep_one}
    with pytest.raises(schemas.TooLarge):
        schemas.Sizes().build({"a": deep_one}, [])


# ---- a type many references name -------------------------------------------------------------------------------------


class Leaf(dict[str, Any]):
    """A schema that counts how many times something looks into it."""

    looks = 0

    def __getattribute__(self, name: str) -> Any:
        if name in ("get", "items", "keys", "values"):
            Leaf.looks += 1
        return super().__getattribute__(name)

    def __iter__(self) -> Any:
        Leaf.looks += 1
        return super().__iter__()

    def __getitem__(self, key: str) -> Any:
        Leaf.looks += 1
        return super().__getitem__(key)


READS: dict[str, tuple[str, Any]] = {  # a step type and its config, made from the path of a large type
    "accepted": (ECHO, lambda path: {"value": ref(path)}),
    "with a default": (ECHO, lambda path: {"value": ref(path, default="none")}),
    "in a formula": (ECHO, lambda path: {"value": cel(f"size({path}) > 0")}),
    "a part, in a formula": (ECHO, lambda path: {"value": cel(f"has({path}.a)")}),
    "refused past the total": (TRANSFORM, lambda path: {"fields": {"a": ref(path)}}),
    "refused, with a default": (TRANSFORM, lambda path: {"fields": {"a": ref(path, default="none")}}),
    "listed": (FILTER, lambda path: {"items": ref(path), "predicate": cel("true")}),
}


def of_one_type(count: int, how: str, *, marked: str, union: bool) -> tuple[G, Catalog]:
    """`count` steps that each read the whole output of one step: 98,302 parts, the last of them a `Leaf`."""
    props: dict[str, Any] = {f"f{i}": {"type": "string"} for i in range(98_290)}
    large: dict[str, Any] = {"type": "object", "properties": {**props, "a": Leaf(type="string")}}
    if marked == "in part":
        large["properties"]["pin"] = SECRET
    elif marked == "whole":
        large["x-sensitive"] = True
    if union:
        large["anyOf"] = [{"required": ["f1"]}, {"required": ["f2"]}]
    if how == "listed":
        large = {"type": "array", "items": large}
    types = {r: CAT.get(r) for r in (ECHO, TRANSFORM, FILTER, SEND)}
    specs = [s if s.ref != SEND else dataclasses.replace(s, output_schema=large) for s in types.values() if s]
    g = G().node("big", SEND, {"token": ref("trigger.pin")})
    g.settings = {"input_schema": {"type": "object", "properties": {"pin": SECRET}, "required": ["pin"]}}
    type_, config = READS[how]
    for i in range(count):
        g.node(f"r{i}", type_, config("steps.big.output")).edge("big", f"r{i}")
    return g, Catalog(specs)


@pytest.mark.parametrize("union", [False, True])
@pytest.mark.parametrize("marked", ["nowhere", "in part", "whole"])
@pytest.mark.parametrize("how", READS)
def test_a_type_many_references_name_is_read_once(how: str, marked: str, union: bool) -> None:
    looks = []
    for count in (40, 499):  # past the total in both, where the steps build
        Leaf.looks = 0
        check(*of_one_type(count, how, marked=marked, union=union))
        looks.append(Leaf.looks)
    assert looks[0] == looks[1]


def test_remembering_what_was_read_changes_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    def everything(g: G, child: dict[str, Any]) -> tuple[str, ...]:
        r = with_child(g, child, child)
        stored = (r.diagnostics, r.output_schema, r.step_schemas, r.expressions)
        return tuple(repr(part) for part in stored)  # the order of what is stored too

    made, compared = Generated(12), 0
    for i in range(600):
        draft = generated(made)
        if draft is None:
            continue
        g, child = draft
        for n in range(3):  # the same places again, right and wrong, by a reference and by a formula
            g.node(f"x{n}", TRANSFORM, {"fields": {"w": ref("steps.u.output"), "d": ref("trigger", default=5)}})
            g.node(f"y{n}", ECHO, {"value": ref("steps.r.output.a[0].nobody", default=n)})
            g.node(f"z{n}", ECHO, {"value": cel("steps.r.output.a.b == steps.u.output.deep")})
            g.edge("f", f"x{n}").edge("f", f"y{n}").edge("f", f"z{n}")
        if i % 2:
            g.settings["input_schema"] = {**g.settings["input_schema"], "additionalProperties": SECRET}
            child = {**child, "properties": {**child.get("properties", {}), "a": SECRET}}
        remembering = everything(g, child)
        with monkeypatch.context() as patched:
            patched.setattr(validation._Reads, "of", lambda self, read, *args: read(*args))
            patched.setattr(schemas.Sizes, "_once", lambda self, key, held, read: read())
            assert everything(g, child) == remembering
        compared += 1
    assert compared > 300


# ---- the definitions a type carries ----------------------------------------------------------------------------------

DEFINITIONS = {f"D{i}": {"properties": {"next": {"$ref": f"#/$defs/D{i + 1}"}}} for i in range(1_000)}
SETTINGS: dict[str, Any] = {  # 2,000 definition parts, and fields that need none, one and all of them
    "type": "object",
    "properties": {
        **{f"s{i}": {"type": "string"} for i in range(60)},
        "one": {"items": {"$ref": "#/$defs/D1000"}},
        "all": {"items": {"$ref": "#/$defs/D0"}},
    },
    "$defs": {**DEFINITIONS, "D1000": {"type": "integer"}},
}
SETTINGS["required"] = list(SETTINGS["properties"])


def reading_settings(picked: dict[str, str]) -> tuple[G, Catalog]:
    """A step whose output is SETTINGS, and one that keeps the fields `picked` of it."""
    specs = [spec for spec in (CAT.get(r) for r in (ECHO, TRANSFORM)) if spec is not None]
    cat = Catalog(dataclasses.replace(s, output_schema=SETTINGS) if s.ref == ECHO else s for s in specs)
    g = G().node("get", ECHO, {"value": 1})
    g.node("pick", TRANSFORM, {"fields": {k: ref(f"steps.get.output.{v}") for k, v in picked.items()}})
    return g.edge("get", "pick"), cat


def defined(schema: Any) -> set[str]:
    return set(schema.get("$defs", {}))


def test_picked_fields_carry_only_the_definitions_they_reach(copies: list[int]) -> None:
    g, cat = reading_settings({f"s{i}": f"s{i}" for i in range(60)} | {"one": "one"})
    g.settings = {"outputs": {"text": ref("steps.pick.output.s1"), "whole": ref("steps.pick.output")}}
    result = check(g, cat)
    assert result.diagnostics == ()
    assert result.output_schema["$defs"] == {"f1.f0.D1000": {"type": "integer"}}
    assert copies[0] < 300
    g.settings = {"outputs": {f"s{i}": ref(f"steps.pick.output.s{i}") for i in range(60)}}
    result = check(g, cat)
    assert result.diagnostics == () and defined(result.output_schema) == set()


def test_a_second_step_carries_only_what_it_reaches(copies: list[int]) -> None:
    g, cat = reading_settings({"text": "s1", "one": "one", "all": "all"})
    g.node("again", TRANSFORM, {"fields": {"a": ref("steps.pick.output.text"), "b": ref("steps.pick.output.one")}})
    g.edge("pick", "again").settings = {"outputs": {"all": ref("steps.again.output")}}
    result = check(g, cat)
    assert result.diagnostics == () and defined(result.output_schema) == {"f0.f1.f1.D1000"}
    assert 2_000 < copies[0] < 2_200  # what the first step keeps, and little more


def test_a_type_reaches_definitions_through_definitions_and_around_a_loop() -> None:
    a, b = {"properties": {"b": {"$ref": "#/$defs/B"}}}, {"items": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]}}
    data = {"const": {"$ref": "#/$defs/C"}}  # not a reference
    schema = {"allOf": [{"$ref": "#/$defs/A"}, data], "$defs": {"C": {"type": "string"}, "B": b, "A": a}}
    sizes = schemas.Sizes()
    assert sizes.carried(schema) == {**schema, "$defs": {"A": a, "B": b}}
    assert sizes.of(schema) == schemas.Size(3, 2, 6, 3)
    assert sizes.carried({"type": "string", "$defs": schema["$defs"]}) == {"type": "string"}


def test_a_step_that_keeps_nothing_marked_ignores_a_mark_in_a_definition_it_doesnt_reach(copies: list[int]) -> None:
    child = {"type": "object", "properties": {"n": {}, "k": {"$ref": "#/$defs/K"}}, "$defs": {"K": SECRET}}
    g = G().node("n", RUN, {"workflow_id": str(CHILD), "input": {}})
    g.node("t", TRANSFORM, {"fields": {"a": ref("steps.n.output.n", default=1)}}).edge("n", "t")
    assert set(with_child(g, {"type": "object"}, child).step_schemas) == {str(nid("n"))}


def _reachable(schema: Any) -> dict[str, Any]:
    """`schema` without the definitions nothing in it leads to, found plainly."""

    def named(node: Any) -> set[str]:
        if not isinstance(node, dict):
            return set()
        own = {node["$ref"].removeprefix("#/$defs/")} if "$ref" in node else set()
        return own.union(*(named(sub) for _, sub in subschemas(node)))

    defs = schema.get("$defs", {})
    body = {k: v for k, v in schema.items() if k != "$defs"}
    found: set[str] = set()
    new = named(body)
    while new - found:
        found |= new
        new = set().union(*(named(defs[name]) for name in found))
    return {**body, **({"$defs": {k: v for k, v in defs.items() if k in found}} if found else {})}


def test_a_stored_output_means_what_it_did_with_every_definition(monkeypatch: pytest.MonkeyPatch) -> None:
    made, smaller, values, refused = Generated(21), 0, 0, 0
    for _ in range(600):
        draft = generated(made)
        if draft is None:
            continue
        g, child = draft
        g.settings["outputs"] |= {"u": ref("steps.u.output"), "a": ref("steps.r.output.a", default=1)}
        now = with_child(g, child, child)
        with monkeypatch.context() as patched:
            patched.setattr(schemas.Sizes, "carried", lambda self, schema: schema)
            before = with_child(g, child, child)
        assert now.diagnostics == before.diagnostics and now.step_schemas == before.step_schemas
        new, old = now.output_schema, before.output_schema
        assert new == _reachable(old)
        assert schema_check.unread(new) == [] and ref_problems(new) == []
        smaller += new != old
        for name in (None, *new["properties"]):  # the whole output, then each: most values made fit no whole one
            pair = [
                out if name is None else {**out["properties"][name], "$defs": out.get("$defs", {})}
                for out in (old, new)
            ]
            for _ in range(5):
                value = made.value() if name is not None else {n: made.value() for n in new["properties"]}
                fit = fits(pair[0], value, Budget(100_000))
                assert fits(pair[1], value, Budget(100_000)) == fit
                values, refused = values + 1, refused + (not fit)
    assert smaller > 100 and 100 < refused < values - 100


# ---- real step types


MIST = catalog(PLUGIN, MIST_PLUGIN)
READ = "mist.site_settings.get@1"
SITE = {"connection": str(uuid.uuid4()), "site_id": str(uuid.uuid4())}


def site_fields() -> list[str]:
    spec = MIST.get(READ)
    assert spec is not None
    root, out = spec.output_schema, []
    for name, field in root["properties"].items():
        while "$ref" in field:
            field = root["$defs"][field["$ref"].removeprefix("#/$defs/")]
        out += [f"{name}.{inner}" for inner in field.get("properties", {})]
    return out


def picking(count: int, declared: int) -> G:
    g = G().node("get", READ, SITE)
    fields = {f"x{i}": ref(f"steps.get.output.{p}", default="none") for i, p in enumerate(site_fields()[:count])}
    g.node("pick", TRANSFORM, {"fields": fields}).edge("get", "pick")
    g.settings = {"outputs": {f"x{i}": ref(f"steps.pick.output.x{i}", default="none") for i in range(declared)}}
    return g


def reading_and_picking(pairs: int) -> G:
    g = G()
    for j in range(pairs):
        fields = {f"x{i}": ref(f"steps.g{j}.output.{p}", default="none") for i, p in enumerate(site_fields()[:20])}
        g.node(f"g{j}", READ, SITE).node(f"p{j}", TRANSFORM, {"fields": fields}).edge(f"g{j}", f"p{j}")
        if j:
            g.edge(f"p{j - 1}", f"g{j}")
    return g


@pytest.mark.parametrize(
    "draft", [picking(45, 0), picking(10, 5), picking(7, 7), reading_and_picking(29)], ids=["45", "10-5", "7-7", "29"]
)
def test_workflows_that_pick_fields_of_a_large_output_are_accepted(draft: G, copies: list[int]) -> None:
    result = check(draft, MIST)
    assert result.diagnostics == ()
    assert copies[0] < 20_000
    assert result.steps_spent < validation.VALIDATION_STEPS / 100


# ---- comparing the ways a value may match ----------------------------------------------------------------------------


def many_ways(paths: int, formula: bool = False) -> G:
    """References that each reach a 9,000-field object by a path of their own; it matches in 60 ways of 62 schemas."""
    ways = [{"anyOf": [{"required": [f"f{i}"]} for i in range(60)]}, *({"minProperties": i} for i in range(1, 61))]
    large = {"type": "object", "properties": {f"f{i}": {"type": "string"} for i in range(9_000)}, "allOf": ways}
    names = [f"trigger.k{i}" for i in range(paths)]
    g = G()
    if formula:
        g.node("n", ECHO, {"value": cel(" || ".join(f"has({name}.f1)" for name in names))})
    else:
        g.node("n", ECHO, {"value": [ref(f"{name}.f1", default="a") for name in names]})
    g.settings = {"input_schema": {"type": "object", "additionalProperties": large}}
    return g


@pytest.fixture
def texts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The length of each text written to compare schemas."""
    lengths, writing = [], schemas._key

    def counted(value: Any) -> str:
        text = writing(value)
        lengths.append(len(text))
        return text

    monkeypatch.setattr(schemas, "_key", counted)
    return lengths


@pytest.mark.parametrize(("paths", "formula"), [(1, False), (10, False), (2, True)])
def test_a_large_schema_is_written_once_to_compare_it(paths: int, formula: bool, texts: list[int]) -> None:
    result = check(many_ways(paths, formula))
    assert "check.too_costly" not in {d.code for d in result.diagnostics}
    assert len([length for length in texts if length > 10_000]) == 1


@pytest.mark.parametrize("formula", [False, True])
def test_a_reference_too_costly_to_resolve_is_one_error_and_the_validation_goes_on(formula: bool) -> None:
    g = many_ways(3, formula).node("gone", ECHO, {"value": ref("steps.nobody.output")}).edge("n", "gone")
    result = check(g, steps=3_000)
    [costly] = [d for d in result.diagnostics if d.code == "check.too_costly"]
    assert (costly.message, costly.node) == (TOO_COSTLY, nid("n"))
    assert costly.field == ("/value" if formula else "/value/0")
    assert ("ref.unknown_step", nid("gone"), "/value") in told(result)
    assert not result.ok and result.steps_spent == 3_000


# ---- a child's output


def test_a_child_whose_output_is_too_large_to_redact_is_told_as_the_childs() -> None:
    child: dict[str, Any] = SECRET
    for _ in range(70):
        child = {"type": "object", "properties": {"a": child}}
    result = with_child(G().node("n", RUN, {"workflow_id": str(CHILD), "input": {}}), {"type": "object"}, child)
    message = "The workflow this step runs describes its output in too many parts. Simplify that workflow's outputs."
    assert result.diagnostics == (too_large(nid("n"), message=message),)
    assert result.step_schemas == {}


def marked_child(parts: int, *, in_a_definition: bool) -> dict[str, Any]:
    large = {"type": "object", "properties": {"pin": SECRET, **{f"f{i}": {} for i in range(parts)}}}
    if not in_a_definition:
        return {"type": "object", "properties": {"a": large}}
    return {"type": "object", "properties": {"a": {"$ref": "#/$defs/A"}}, "$defs": {"A": large}}


@pytest.mark.parametrize("in_a_definition", [False, True])
def test_a_childs_output_past_the_total_is_told_as_the_total(
    in_a_definition: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = marked_child(5_000, in_a_definition=in_a_definition)
    run = {"workflow_id": str(CHILD), "input": {}}
    g = G().node("a", RUN, run).node("b", RUN, run).edge("a", "b")
    monkeypatch.setattr(schemas, "MAX_BUILT_TOTAL", 4_000)
    result = with_child(g, {"type": "object"}, child)
    assert result.diagnostics == tuple(too_large(nid(k), message=TOO_LARGE_IN_ALL) for k in "ab")
    assert result.step_schemas == {}
    monkeypatch.setattr(schemas, "MAX_BUILT_TOTAL", 7_000)  # room for one
    result = with_child(g, {"type": "object"}, child)
    assert result.diagnostics == (too_large(nid("b"), message=TOO_LARGE_IN_ALL),)


@pytest.mark.parametrize("in_a_definition", [False, True])
def test_a_childs_output_past_a_types_own_limit_is_told_as_the_childs(in_a_definition: bool) -> None:
    child = marked_child(schemas.MAX_BUILT_PARTS, in_a_definition=in_a_definition)
    result = with_child(G().node("n", RUN, {"workflow_id": str(CHILD), "input": {}}), {"type": "object"}, child)
    assert [d.message for d in result.diagnostics] == [validation._CHILD_TOO_LARGE]


@pytest.mark.parametrize("marked", [False, True])
def test_a_type_first_measured_when_the_total_is_spent_is_told_as_the_total(
    marked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its definitions are searched no further than the total: the mark, past that point, is still not missed."""
    chain = {f"D{i}": {"items": {"$ref": f"#/$defs/D{i + 1}"}} for i in range(500)}
    child = {
        "type": "object",
        "properties": {"list": {"type": "array", "items": {"$ref": "#/$defs/D0"}}},
        "required": ["list"],
        "$defs": {**chain, "D500": SECRET if marked else {}},
    }
    monkeypatch.setattr(schemas, "MAX_BUILT_TOTAL", 100)
    g = G().node("n", RUN, {"workflow_id": str(CHILD), "input": {}})
    g.node("t", TRANSFORM, {"fields": {"a": ref("steps.n.output.list")}}).edge("n", "t")
    g.node("f", FILTER, {"items": ref("steps.n.output.list"), "predicate": cel("true")}).edge("t", "f")
    refused = ["n", "t", "f"] if marked else ["t"]
    result = with_child(g, {"type": "object"}, child)
    assert result.diagnostics == tuple(too_large(nid(k), message=TOO_LARGE_IN_ALL) for k in refused)
