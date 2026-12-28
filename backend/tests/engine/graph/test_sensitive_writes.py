# SPDX-License-Identifier: Apache-2.0
"""What a step writes at a sensitive position is reported whatever else is refused about it: a value or a formula that
can't be read, one of a kind the field doesn't take, one standing for a whole object or the whole config."""

import random
import secrets
import tracemalloc
import uuid
from typing import Any

import pytest

from dewpoint.engine.graph.sensitive_writes import (
    _SENSITIVE_LITERAL,
    SENSITIVE_UNREADABLE,
    UNREADABLE,
    _in_order,
    _LiteralScan,
    covered_literals,
    holds_mark,
    node_writes,
    unread_schema_writes,
)
from dewpoint.engine.graph.validate import SubflowInfo, ValidationContext, referenced_workflows, validate
from dewpoint.engine.graph.values import is_envelope, pointer_str
from dewpoint.plugins.flow import PLUGIN
from tests.support.catalog import catalog
from tests.support.graphs import G, cel, nid, ref, template
from tests.support.plugins.testkit import TESTKIT

CAT = catalog(PLUGIN, TESTKIT)
SEND, SEALED = "testkit.ambiguous_send@1", "testkit.sealed@1"
SET, RUN, LOOP = "flow.set_variables@1", "flow.run_workflow@1", "flow.loop@1"
SECRET = {"type": "string", "x-sensitive": True}
KEY_ROOT = {"type": "object", "properties": {"key": SECRET, "note": {"type": "string"}}}


def literal(value: Any) -> dict[str, Any]:
    return {"$value": {"kind": "literal", "value": value}}


def diagnostics(g: G, **ctx: Any) -> list[tuple[str, str | None]]:
    return [(d.code, d.field) for d in validate(g.build(), ValidationContext(catalog=CAT, **ctx)).diagnostics]


def writes(type_ref: str, config: dict[str, Any], vars_root: Any = KEY_ROOT, child: Any = None) -> list[str | None]:
    spec = CAT.get(type_ref)
    assert spec is not None
    found = node_writes(G().node("n", type_ref, config).build().nodes[0], spec, vars_root, child)
    assert {d.code for d in found} <= {"sensitive.literal"}
    return [d.field for d in found]


MALFORMED = [
    {"$value": {"kind": "literal", "value": "tok", "more": 1}},
    {"$value": {"kind": "nope"}},
    {**literal("tok"), "beside": 1},
]


@pytest.mark.parametrize("token", [cel("'tok' +"), *MALFORMED])
def test_a_value_that_cant_be_read_at_a_sensitive_position_is_reported(token: Any) -> None:
    g = G().node("s", SEND, {"token": token})
    assert ("sensitive.literal", "/token") in diagnostics(g)
    found = [
        d for d in validate(g.build(), ValidationContext(catalog=CAT)).diagnostics if d.code == "sensitive.literal"
    ]
    assert [(d.message, d.fix) for d in found] == [
        (SENSITIVE_UNREADABLE, "Correct the value, or replace it with a reference.")
    ]


@pytest.mark.parametrize(
    ("field", "value", "refusal"),
    [
        ("token", literal("tok"), "value.kind_not_allowed"),
        ("token", template("tok"), "value.kind_not_allowed"),
        ("token", cel("'tok'"), "value.kind_not_allowed"),
        ("pin", ref("trigger.tok", default="tok"), "value.literal_only"),
        ("pin", template("tok"), "value.literal_only"),
    ],
)
def test_a_value_refused_for_its_kind_at_a_sensitive_position_is_still_reported(
    field: str, value: Any, refusal: str
) -> None:
    found = diagnostics(G().node("s", SEALED, {field: value}))
    assert sorted(found) == [("sensitive.literal", f"/{field}"), (refusal, f"/{field}")]


@pytest.mark.parametrize(("value", "code"), [(cel("'tok' +"), "cel.invalid"), (MALFORMED[0], "value.syntax")])
def test_a_value_or_formula_that_cant_be_read_where_nothing_is_marked_is_not_reported(value: Any, code: str) -> None:
    assert diagnostics(G().node("s", SEND, {"detail": value})) == [(code, "/detail")]


def test_every_assignment_is_reported_when_the_variables_schema_cant_be_read() -> None:
    assert writes(SET, {"assignments": {"a": "tok", "b": {"in": cel("'tok'")}}}, UNREADABLE) == [
        "/assignments/a",
        "/assignments/b",
    ]
    assert writes(SET, {"assignments": literal({"a": "tok"})}, UNREADABLE) == ["/assignments"]
    assert writes(SET, literal({"assignments": {"a": "tok"}}), UNREADABLE) == [""]
    assert writes(SET, {"assignments": {}}, UNREADABLE) == []
    assert writes(SEND, {"detail": "plain"}, UNREADABLE) == []  # only a variable is written into it


def test_a_reference_without_a_default_writes_nothing_whatever_the_schema() -> None:
    bare = ref("trigger.x")
    names = {"a": bare, "b": ref("trigger.x", default="tok"), "c": template("tok"), "d": MALFORMED[1], "e": [bare]}
    assert writes(SET, {"assignments": names}, UNREADABLE) == [f"/assignments/{name}" for name in "bcde"]
    assert writes(SET, {"assignments": {"a/b": bare}}, UNREADABLE) == []
    assert writes(SET, {"assignments": bare}, UNREADABLE) == []
    vars_schema = {"type": "object", "properties": {"k": {**SECRET, "pattern": "^a"}, "n": {"type": "string"}}}
    g = G().node("n", SET, {"assignments": {"n": ref("run.id")}})
    g.settings = {"vars_schema": vars_schema}
    assert "sensitive.literal" not in [code for code, _ in diagnostics(g)]


def test_an_input_of_references_alone_writes_nothing_whatever_the_childs_schema() -> None:
    bare = ref("trigger.x")

    def found(value: Any) -> list[str | None]:
        return writes(RUN, {"workflow_id": str(CHILD), "input": value}, child=UNREADABLE)

    for value in (bare, {"a": bare}, {"a/b": {"b": [bare, {"c": bare}]}}):
        assert found(value) == []
    for other in ("tok", None, {}, [], ref("trigger.x", default=None), cel("trigger.x"), MALFORMED[1]):
        assert found({"a": bare, "b": other}) == found({"a": bare, "b": [bare, other]}) == ["/input"]


@pytest.mark.parametrize(
    ("value", "reported"),
    [
        (literal({"key": "tok"}), True),
        (literal({"note": "plain"}), False),
        (ref("trigger.all", default={"key": "tok"}), True),
        (ref("trigger.all"), False),
        (cel("{'key': 'tok'}"), True),
        (cel("{'key': 'tok'"), True),
        (MALFORMED[1], True),
    ],
)
def test_an_envelope_in_place_of_a_whole_object_is_read(value: Any, reported: bool) -> None:
    assert writes(SET, {"assignments": value}) == (["/assignments"] if reported else [])
    assert writes(RUN, {"input": value}, child=KEY_ROOT) == (["/input"] if reported else [])
    assert writes(RUN, {"input": value}) == []  # an unknown workflow marks nothing


def test_an_envelope_in_place_of_the_whole_config_is_read() -> None:
    for config in (literal({"token": "tok"}), {"token": "tok", **literal(1)}, cel("{'token': 'tok'}")):
        assert writes(SEND, config) == [""]
    assert writes(SEND, literal({"detail": "plain"})) == []
    assert writes(SET, literal({"assignments": {"key": "tok"}})) == [""]
    assert writes(SET, ref("trigger.all", default={"assignments": {"key": "tok"}})) == [""]
    assert writes(SET, literal({"assignments": {"note": "plain"}})) == []
    assert writes(SET, literal("plain")) == []
    assert writes(RUN, literal({"input": {"key": "tok"}}), child=KEY_ROOT) == [""]


def test_an_envelope_in_place_of_every_assignment_is_reported_beside_its_refusal() -> None:
    g = G().node("v", SET, {"assignments": literal({"key": "tok"})})
    g.settings = {"vars_schema": KEY_ROOT | {"properties": {"key": SECRET}}}
    found = diagnostics(g)
    assert ("value.literal_only", "/assignments") in found and ("sensitive.literal", "/assignments") in found


def test_what_a_step_writes_is_reported_in_config_order() -> None:
    root = {"type": "object", "additionalProperties": SECRET}
    names = {"z": "tok", "b": cel("'tok'"), "y/1": "tok", "a": literal("tok"), "r": ref("trigger.tok")}
    assert writes(SET, {"assignments": names}, root) == [f"/assignments/{n}" for n in ("z", "b", "y~11", "a")]


def test_a_loops_collect_has_no_schema_so_nothing_to_report() -> None:
    for value in (literal("tok"), cel("'tok' +"), MALFORMED[1], "tok"):
        assert writes(LOOP, {"items": [1], "collect": {"token": value}}) == []


def test_a_value_that_cant_be_read_in_a_sub_flows_sensitive_input_is_reported() -> None:
    child = uuid.UUID(int=9)
    info = SubflowInfo(child, uuid.UUID(int=10), KEY_ROOT, {"type": "object"})
    g = G().node("r", RUN, {"workflow_id": str(child), "input": {"key": cel("'tok' +")}})
    assert ("sensitive.literal", "/input/key") in diagnostics(g, subflows={child: info})


# ---- the child workflow's id ----------------------------------------------------------------------------------------

CHILD = uuid.UUID(int=9)
INFO = SubflowInfo(CHILD, uuid.UUID(int=10), KEY_ROOT, {"type": "object"})
ID = literal(str(CHILD))


def refused(config: dict[str, Any]) -> list[tuple[str | None, str]]:
    g = G().node("r", RUN, config)
    found = validate(g.build(), ValidationContext(catalog=CAT, subflows={CHILD: INFO})).diagnostics
    return [(d.field, d.message) for d in found if d.code == "sensitive.literal"]


def test_a_child_whose_id_sits_in_a_literal_envelope_is_read() -> None:
    for config, field in (
        ({"workflow_id": ID, "input": {"key": "tok"}}, "/input/key"),
        (literal({"workflow_id": str(CHILD), "input": {"key": "tok"}}), ""),
    ):
        assert refused(config) == [(field, _SENSITIVE_LITERAL)]
    assert refused({"workflow_id": ID, "input": {"note": "plain"}}) == []
    assert refused(literal({"workflow_id": str(CHILD), "input": {"note": "plain"}})) == []


def test_a_child_whose_id_sits_in_a_literal_envelope_is_one_the_caller_loads() -> None:
    for config in ({"workflow_id": str(CHILD)}, {"workflow_id": ID}, literal({"workflow_id": str(CHILD)})):
        assert referenced_workflows(G().node("r", RUN, config).build()) == {CHILD}


UNREAD_IDS = [cel("'x'"), ref("trigger.id"), {"$value": {"kind": "nope"}}, "not-an-id", literal(7), 7, None]


@pytest.mark.parametrize("workflow_id", UNREAD_IDS)
def test_anything_written_for_a_child_whose_id_cant_be_read_is_reported(workflow_id: Any) -> None:
    mixed = {"key": ref("trigger.tok"), "note": "plain"}
    for value in ({"note": "plain"}, mixed, {"key": ref("trigger.tok", default="tok")}, literal({"key": "tok"}), None):
        assert refused({"workflow_id": workflow_id, "input": value}) == [("/input", SENSITIVE_UNREADABLE)]
    assert refused({"workflow_id": workflow_id, "input": {}}) == refused({"workflow_id": workflow_id}) == []


@pytest.mark.parametrize("workflow_id", UNREAD_IDS)
def test_references_alone_for_a_child_whose_id_cant_be_read_report_nothing(workflow_id: Any) -> None:
    bare = ref("trigger.tok")
    for value in (bare, {"key": bare}, {"a/b": [bare, {"key": bare}]}):
        assert refused({"workflow_id": workflow_id, "input": value}) == refused({"input": value}) == []


def test_a_whole_config_whose_childs_id_cant_be_read_is_reported() -> None:
    assert refused({"input": {"key": "tok"}}) == [("/input", SENSITIVE_UNREADABLE)]  # no id at all
    assert refused(literal({"workflow_id": "x", "input": {"key": "tok"}})) == [("", SENSITIVE_UNREADABLE)]
    assert refused(literal({"input": {"key": "tok"}})) == [("", SENSITIVE_UNREADABLE)]
    assert refused(cel("{'input': {'key': 'tok'}}")) == [("", SENSITIVE_UNREADABLE)]
    assert refused(literal({"workflow_id": "x", "input": {}})) == []
    assert refused(literal({"workflow_id": "x"})) == []


def test_an_id_of_no_published_workflow_reports_nothing() -> None:
    other = str(uuid.UUID(int=11))
    for workflow_id in (other, literal(other)):
        assert refused({"workflow_id": workflow_id, "input": {"key": "tok"}}) == []


def test_a_run_workflow_step_without_input_reports_nothing() -> None:
    assert writes(RUN, {"workflow_id": str(CHILD)}, child=KEY_ROOT | {"x-sensitive": True}) == []


# ---- a diagnostic never quotes what was typed -----------------------------------------------------------------------

HIDDEN = "This value isn't valid. Details aren't shown for a field marked sensitive."
KEYED = {"type": "object", "additionalProperties": {"type": "string"}, "propertyNames": {"x-sensitive": True}}
WHOLE = {"type": "object", "additionalProperties": {"type": "string"}, "x-sensitive": True}


def typed() -> str:
    return "t" + secrets.token_hex(12)  # a valid name


@pytest.mark.parametrize("schema", [KEYED, WHOLE], ids=["keys", "whole"])
@pytest.mark.parametrize("value", [literal("tok"), cel("'tok' +"), MALFORMED[0], literal(7)])
def test_a_key_typed_in_a_sensitive_map_is_in_no_diagnostic(schema: dict[str, Any], value: Any) -> None:
    key = typed()
    config = {"workflow_id": str(CHILD), "input": {"m": {key: value}}}
    root = {"type": "object", "properties": {"m": schema}}
    assert writes(RUN, config, child=root) == ["/input/m"]
    info = SubflowInfo(CHILD, uuid.UUID(int=10), root, {"type": "object"})
    ctx = ValidationContext(catalog=CAT, subflows={CHILD: info})
    found = validate(G().node("r", RUN, config).build(), ctx).diagnostics
    assert {d.field for d in found} == {"/input/m"} and key not in repr(found)


@pytest.mark.parametrize("schema", [KEYED, WHOLE], ids=["keys", "whole"])
def test_a_key_typed_in_a_sensitive_map_is_in_no_expression_record(schema: dict[str, Any]) -> None:
    key = typed()
    config = {"workflow_id": str(CHILD), "input": {"m": {key: cel("'x'")}, "n": cel("'y'")}}
    root = {"type": "object", "properties": {"m": schema, "n": {"type": "string"}}}
    info = SubflowInfo(CHILD, uuid.UUID(int=10), root, {"type": "object"})
    result = validate(G().node("r", RUN, config).build(), ValidationContext(catalog=CAT, subflows={CHILD: info}))
    assert key not in repr(result)
    assert [r.field for r in result.expressions] == ["/input/n"]  # a formula elsewhere keeps its record


def shapes(text: str) -> list[tuple[str, Any]]:
    return [
        ("value.syntax", ref(text)),
        ("value.syntax", {"$value": {"kind": "literal", "value": 1, text: 1}}),
        ("cel.unknown_name", cel(text)),
        ("cel.invalid", cel(f"trigger {text}")),
    ]


@pytest.mark.parametrize("shape", range(4))
def test_no_diagnostic_quotes_what_was_typed_at_a_sensitive_field(shape: int) -> None:
    text = typed()
    code, value = shapes(text)[shape]
    found = validate(G().node("s", SEND, {"token": value}).build(), ValidationContext(catalog=CAT)).diagnostics
    assert text not in repr(found)
    hidden = [d for d in found if d.code == code]
    assert hidden and {(d.field, d.message, d.fix) for d in hidden} == {("/token", HIDDEN, None)}
    plain = validate(G().node("s", SEND, {"detail": value}).build(), ValidationContext(catalog=CAT)).diagnostics
    assert text in repr(plain)  # a field that isn't sensitive keeps its details


@pytest.mark.parametrize(
    ("field", "value", "code", "message"),
    [
        ("token", literal("tok"), "value.kind_not_allowed", "This field accepts only: ref."),
        ("token", "tok", "value.kind_not_allowed", "This field accepts only: ref."),
        (
            "pin",
            template("tok"),
            "value.literal_only",
            "This field must be written directly; it can't come from another step.",
        ),
    ],
)
def test_a_message_that_quotes_nothing_is_kept_at_a_sensitive_field(
    field: str, value: Any, code: str, message: str
) -> None:
    g = G().node("s", SEALED, {field: value})
    found = validate(g.build(), ValidationContext(catalog=CAT)).diagnostics
    assert ("sensitive.literal", f"/{field}") in [(d.code, d.field) for d in found]
    assert [(d.field, d.message) for d in found if d.code == code] == [(f"/{field}", message)]


def test_a_kept_message_still_names_the_outermost_sensitive_place() -> None:
    key = typed()
    root = {"type": "object", "properties": {"m": {**WHOLE, "additionalProperties": {"x-dewpoint-kinds": ["ref"]}}}}
    info = SubflowInfo(CHILD, uuid.UUID(int=10), root, {"type": "object"})
    g = G().node("r", RUN, {"workflow_id": str(CHILD), "input": {"m": {key: literal("tok")}}})
    found = validate(g.build(), ValidationContext(catalog=CAT, subflows={CHILD: info})).diagnostics
    assert key not in repr(found) and {d.field for d in found} == {"/input/m"}


def test_a_mistyped_reference_at_a_sensitive_field_keeps_its_message() -> None:
    def messages(field: str) -> list[tuple[str, str, str | None]]:
        g = G().node("s", SEND, {field: ref("trigger.tokn")})
        g.settings = {"input_schema": {"type": "object", "properties": {"tok": SECRET}, "additionalProperties": False}}
        found = validate(g.build(), ValidationContext(catalog=CAT)).diagnostics
        return [(d.code, d.message, d.fix) for d in found]

    assert messages("token") == messages("detail") != []
    assert HIDDEN not in repr(messages("token"))


# ---- a graph whose structure is broken, a variables schema that can't be read ----------------------------------------


def broken_by(problem: str, g: G) -> G:
    """`g`, whose only step is `n`, with a structural problem beside it."""
    g.node("plain", "flow.transform@1", {"fields": {}})
    if problem == "another step's key":
        g.nodes[1]["key"] = "n"
    elif problem == "another step's id":
        g.nodes[1]["id"] = g.nodes[0]["id"]
    elif problem == "a cycle":
        g.edge("n", "plain").edge("plain", "n")
    elif problem == "beside an unknown type":
        g.nodes[1]["type"] = "gone.thing@1"
    elif problem == "an edge to a missing step":
        g.edge("n", "missing")
    elif problem == "an edge from an unknown port":
        g.edge("n", "plain", "nope")
    return g


BROKEN = {
    "another step's key": "graph.duplicate_key",
    "another step's id": "graph.duplicate_id",
    "a cycle": "graph.cycle",
    "beside an unknown type": "node.unknown_type",
    "an edge to a missing step": "edge.unknown_node",
    "an edge from an unknown port": "edge.unknown_port",
}


@pytest.mark.parametrize("broken", BROKEN)
def test_a_typed_value_is_found_in_a_graph_whose_structure_is_broken(broken: str) -> None:
    for order in (1, -1):  # the step holding it is also found when it's the one refused as a duplicate
        g = broken_by(broken, G().node("n", SEND, {"token": "tok"}))
        g.nodes = g.nodes[::order]
        found = diagnostics(g)
        assert found.count(("sensitive.literal", "/token")) == 1
        assert BROKEN[broken] in [code for code, _ in found]


def test_two_steps_sharing_an_id_are_both_reported() -> None:
    g = G().node("a", SEND, {"token": "tok"}).node("b", SEND, {"token": "tok"})
    g.nodes[1]["id"] = g.nodes[0]["id"]
    found = validate(g.build(), ValidationContext(catalog=CAT)).diagnostics
    assert [(d.code, d.node, d.field) for d in found] == [
        ("graph.duplicate_id", nid("a"), None),
        ("sensitive.literal", nid("a"), "/token"),
        ("sensitive.literal", nid("a"), "/token"),
    ]


def test_a_step_of_an_unknown_type_reports_nothing() -> None:
    assert diagnostics(G().node("n", "gone.thing@1", {"token": "tok"})) == [("node.unknown_type", None)]


def test_an_unknown_workflows_input_reports_nothing() -> None:
    config = {"workflow_id": str(uuid.UUID(int=11)), "input": {"token": "tok"}}
    found = diagnostics(G().node("n", RUN, config))
    assert "subflow.unknown" in [code for code, _ in found]
    assert "sensitive.literal" not in [code for code, _ in found]
    assert diagnostics(broken_by("a cycle", G().node("n", RUN, config))) == [("graph.cycle", None)]


def test_a_child_workflows_input_is_read_in_a_broken_graph_as_in_a_sound_one() -> None:
    for workflow_id, value, field in (
        (str(CHILD), {"key": "tok"}, "/input/key"),
        (cel("'x'"), {"note": "plain"}, "/input"),
    ):
        config = {"workflow_id": workflow_id, "input": value}
        for g in (G().node("n", RUN, config), broken_by("a cycle", G().node("n", RUN, config))):
            assert ("sensitive.literal", field) in diagnostics(g, subflows={CHILD: INFO})


def assigning(problem: str | None, vars_schema: Any, **settings: Any) -> list[tuple[str, str | None]]:
    g = G().node("n", SET, {"assignments": {"k": "tok"}})
    g.settings = {"vars_schema": vars_schema, **settings}
    found = diagnostics(broken_by(problem, g) if problem else g)
    return [d for d in found if d[0] == "sensitive.literal"]


ASSIGNED = [("sensitive.literal", "/assignments/k")]


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_an_assignment_is_reported_when_the_variables_schema_cant_be_read(problem: str | None) -> None:
    marked = {"type": "object", "properties": {"k": {**SECRET, "pattern": "^a"}}}
    assert assigning(problem, marked) == ASSIGNED
    assert assigning(problem, {"type": "object", "properties": {"k": {**SECRET, "type": "strin"}}}) == ASSIGNED


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_an_assignment_is_read_against_a_variables_schema_that_can_be(problem: str | None) -> None:
    by_ref = {"type": "object", "properties": {"k": {"$ref": "#/$defs/s"}}, "$defs": {"s": SECRET}}
    beside = {"type": "object", "properties": {"k": {"type": "string", "default": ""}, "s": SECRET}}
    broken_input = {"type": "object", "properties": {"i": {"type": "string", "pattern": "^a"}}}
    for settings in ({}, {"input_schema": broken_input}):  # another schema's problem doesn't make this one unreadable
        assert assigning(problem, by_ref, **settings) == ASSIGNED
        assert assigning(problem, beside, **settings) == []


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_an_unreadable_variables_schema_without_a_mark_reports_no_assignment(problem: str | None) -> None:
    assert assigning(problem, {"type": "object", "properties": {"k": {"type": "string", "pattern": "^a"}}}) == []


PLAIN_VAR = {"type": "object", "properties": {"k": {"type": "string", "default": ""}}}


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_an_assignment_to_a_variable_marked_through_all_of_is_reported(problem: str | None) -> None:
    assert assigning(problem, {**PLAIN_VAR, "allOf": [{"properties": {"k": SECRET}}]}) == ASSIGNED


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_an_assignment_under_a_variables_schema_marked_at_its_root_is_reported(problem: str | None) -> None:
    root = {**PLAIN_VAR, "x-sensitive": True}
    assert assigning(problem, root) == [("sensitive.literal", "/assignments")]  # the outermost sensitive part
    g = G().node("n", SET, {"assignments": {"k": ref("run.id")}})
    g.settings = {"vars_schema": root}
    assert "sensitive.literal" not in [code for code, _ in diagnostics(broken_by(problem, g) if problem else g)]


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_an_assignment_under_a_variables_schema_without_a_mark_is_not_reported(problem: str | None) -> None:
    assert assigning(problem, {**PLAIN_VAR, "allOf": [{"properties": {"k": {"type": "string"}}}]}) == []


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_a_variable_named_where_names_are_sensitive_is_reported_whatever_its_value(problem: str | None) -> None:
    g = G().node("n", SET, {"assignments": {"k": ref("run.id")}})
    g.settings = {"vars_schema": {**PLAIN_VAR, "propertyNames": {"x-sensitive": True}}}
    found = diagnostics(broken_by(problem, g) if problem else g)
    assert ("sensitive.literal", "/assignments") in found  # the key itself is written


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_an_undeclared_variable_a_marked_schema_covers_is_reported(problem: str | None) -> None:
    assert assigning(problem, {"type": "object", "properties": {}, "additionalProperties": SECRET}) == ASSIGNED


# ---- a mark where it isn't read --------------------------------------------------------------------------------------


def chained(count: int) -> dict[str, Any]:
    """A variables schema whose `k` reaches a marked definition through `count` references."""
    defs: dict[str, Any] = {f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(1, count)}
    k = {"type": "string", "default": "", "$ref": "#/$defs/d1"}
    return {"type": "object", "properties": {"k": k}, "$defs": {**defs, f"d{count}": SECRET}}


def unread(keyword: str) -> str:
    return f"`x-sensitive` isn't read under `{keyword}`: mark the field where it is declared."


TOO_DEEP = "This schema nests too deep for `x-sensitive` to be read."
MARKED_K = {"properties": {"k": SECRET}}
BY_REF = {"$ref": "#/$defs/s"}
UNREAD: dict[str, tuple[dict[str, Any], str, str]] = {  # the schema, where it's refused, the message
    "then": ({**PLAIN_VAR, "if": {}, "then": MARKED_K}, "/then", unread("then")),
    "else": ({**PLAIN_VAR, "if": False, "else": MARKED_K}, "/else", unread("else")),
    "dependentSchemas": ({**PLAIN_VAR, "dependentSchemas": {"k": MARKED_K}}, "/dependentSchemas",
                         unread("dependentSchemas")),
    "not": ({**PLAIN_VAR, "not": {"not": MARKED_K}}, "/not", unread("not")),
    "a definition": ({**PLAIN_VAR, "allOf": [{"then": {"properties": {"k": BY_REF}}}], "$defs": {"s": SECRET}},
                     "/allOf/0/then", unread("then")),
    "a name's part": ({**PLAIN_VAR, "propertyNames": {"allOf": [{"properties": {"a": SECRET}}]}},
                      "/propertyNames/allOf/0/properties", unread("properties")),
    "81 references": (chained(81), "", TOO_DEEP),
    "one reference too many": (chained(65), "", TOO_DEEP),
}  # fmt: skip


UNREAD |= {  # keywords of an older draft, which mean nothing in this one
    keyword: ({**PLAIN_VAR, keyword: under}, f"/{keyword}", unread(keyword))
    for keyword, under in (
        ("definitions", {"s": SECRET}),
        ("dependencies", {"k": MARKED_K, "other": ["k"]}),
        ("additionalItems", SECRET),
    )
}


def refusals(problem: str | None, settings: dict[str, Any]) -> list[tuple[str | None, str]]:
    g = G().node("n", SET, {"assignments": {"k": "tok"}})
    g.settings = settings
    graph = (broken_by(problem, g) if problem else g).build()
    found = validate(graph, ValidationContext(catalog=CAT)).diagnostics
    return [(d.field, d.message) for d in found if d.code == "settings.unsupported_keyword"]


CHAINS = ("81 references", "one reference too many")  # as a workflow's own schema, refused whole for its depth


@pytest.mark.parametrize("problem", [None, "a cycle"])
@pytest.mark.parametrize("shape", [shape for shape in UNREAD if shape not in CHAINS])
def test_a_mark_where_it_isnt_read_is_refused_and_every_assignment_reported(shape: str, problem: str | None) -> None:
    schema, where, message = UNREAD[shape]
    assert refusals(problem, {"vars_schema": schema}) == [(f"/settings/vars_schema{where}", message)]
    assert assigning(problem, schema) == ASSIGNED


@pytest.mark.parametrize("problem", [None, "a cycle"])
@pytest.mark.parametrize("shape", CHAINS)
def test_a_mark_behind_too_long_a_chain_is_refused_with_its_schema(shape: str, problem: str | None) -> None:
    schema = UNREAD[shape][0]
    g = G().node("n", SET, {"assignments": {"k": "tok"}})
    g.settings = {"vars_schema": schema}
    found = validate((broken_by(problem, g) if problem else g).build(), ValidationContext(catalog=CAT)).diagnostics
    assert [d.field for d in found if d.code == "settings.schema_too_large"] == ["/settings/vars_schema"]
    assert assigning(problem, schema) == ASSIGNED


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_a_mark_where_it_isnt_read_in_the_input_schema_is_refused(problem: str | None) -> None:
    schema, where, message = UNREAD["then"]
    assert refusals(problem, {"input_schema": schema}) == [(f"/settings/input_schema{where}", message)]


@pytest.mark.parametrize("problem", [None, "a cycle"])
@pytest.mark.parametrize("shape", ["then", "one reference too many"])
def test_anything_written_for_a_child_whose_marks_arent_all_read_is_reported(shape: str, problem: str | None) -> None:
    info = SubflowInfo(CHILD, uuid.UUID(int=10), UNREAD[shape][0], {"type": "object"})  # published before the refusal
    for written, reported in (({"input": {"k": "tok"}}, ["/input"]), ({"input": {}}, []), ({}, [])):
        g = G().node("n", RUN, {"workflow_id": str(CHILD), **written})
        found = diagnostics(broken_by(problem, g) if problem else g, subflows={CHILD: info})
        assert [field for code, field in found if code == "sensitive.literal"] == reported


@pytest.mark.parametrize("problem", [None, "a cycle"])
def test_a_schema_whose_marks_are_all_read_is_not_refused(problem: str | None) -> None:
    conditional = {**PLAIN_VAR, "if": {"properties": {"k": {"const": "a"}}}, "then": {"required": ["k"]}}
    data = {**PLAIN_VAR, "if": {"const": {"x-sensitive": True}}, "$defs": {"unused": SECRET}}  # not a schema's mark
    tree = {"type": "object", "properties": {"c": {"$ref": "#/$defs/t"}, "s": SECRET}}  # refers to itself
    for schema in (conditional, data, {**PLAIN_VAR, "$defs": {"t": tree}}):
        assert refusals(problem, {"vars_schema": schema}) == assigning(problem, schema) == []
    assert refusals(problem, {"vars_schema": chained(64)}) == []  # the deepest that is read
    assert assigning(problem, chained(64)) == ASSIGNED


def test_a_sound_graph_gets_each_diagnostic_once() -> None:
    g = G().node("a", SEND, {"token": "tok"}).node("b", SEND, {"token": cel("'tok'")}).edge("a", "b")
    found = validate(g.build(), ValidationContext(catalog=CAT)).diagnostics
    assert [(d.code, d.node, d.field) for d in found] == [
        ("sensitive.literal", nid("a"), "/token"),
        ("sensitive.literal", nid("b"), "/token"),
    ]


def test_a_mark_is_found_anywhere_in_raw_json() -> None:
    deep: Any = {"x-sensitive": True}
    for _ in range(5000):
        deep = {"a": [deep]}
    for raw in ({"x-sensitive": True}, [1, {"properties": [{"x-sensitive": True}]}], deep):
        assert holds_mark(raw)
    for raw in (None, 1, "x-sensitive", [], {}, {"x-sensitive": False}, {"x-sensitive": 1}, {"a": "x-sensitive"}):
        assert not holds_mark(raw)


# ---- a settings schema that can't be read ----------------------------------------------------------------------------


def secret(**kw: Any) -> dict[str, Any]:
    return {"type": "object", "properties": {"token": {"type": "string", "x-sensitive": True, **kw}}}


def settings_found(**settings: Any) -> list[Any]:
    g = G()
    g.settings = settings
    return list(validate(g.build(), ValidationContext(catalog=CAT)).diagnostics)


def typed_in(schema: Any, label: str = "input_schema") -> list[tuple[str, str | None]]:
    found = settings_found(**{label: schema})
    unusable = {"settings.invalid_schema", "settings.unresolvable_ref", "settings.unsupported_keyword"}
    assert unusable & {d.code for d in found}
    return [(d.code, d.field) for d in found if d.code.startswith("sensitive.")]


THEN = {"if": {}, "then": MARKED_K}


@pytest.mark.parametrize(
    "schema,field",
    [
        (secret(default="tok", pattern="^a"), "/settings/input_schema/properties/token"),
        (secret(enum=["tok"], pattern="^a"), "/settings/input_schema/properties/token/enum"),
        (secret(default="tok", type="strin"), "/settings/input_schema/properties/token"),  # not a valid schema
        # a descendant marked
        ({**secret(), "default": {"token": "tok"}, "patternProperties": {}}, "/settings/input_schema"),
        # a mark and a $ref
        (
            {"properties": {"t": {"$ref": "#/$defs/gone", "default": "tok"}, "s": {"x-sensitive": True}}},
            "/settings/input_schema/properties/t",
        ),
        (
            {"properties": {"t": {"$dynamicRef": "#s", "default": "tok"}, "s": {"x-sensitive": True}}},
            "/settings/input_schema/properties/t",
        ),
        # an ancestor marked
        (
            {"properties": {"a/b": {"x-sensitive": True, "items": {"const": "tok", "pattern": "^a"}}}},
            "/settings/input_schema/properties/a~1b/items/const",
        ),
        # a mark that isn't read
        ({"properties": {"s": {**SECRET, "default": "tok"}}, **THEN}, "/settings/input_schema/properties/s"),
        (
            {"if": {}, "then": {"properties": {"k": {**SECRET, "const": "tok"}}}},
            "/settings/input_schema/then/properties/k/const",
        ),
        # a field written where the fields' names go
        (
            {"properties": {"type": "string", "x-sensitive": True, "default": "tok"}},
            "/settings/input_schema/properties",
        ),
        # a field named as a keyword that holds names
        (
            {"properties": {"properties": {**SECRET, "default": "tok", "pattern": "^a"}}},
            "/settings/input_schema/properties/properties",
        ),
    ],
)
def test_a_literal_in_a_schema_that_cant_be_read_is_reported(schema: Any, field: str) -> None:
    literal_keyword = field.rsplit("/", 1)[1] in ("enum", "const")
    code = "sensitive.literal" if literal_keyword else "sensitive.default"
    assert typed_in(schema) == [(code, field)]
    assert typed_in(schema, "vars_schema") == [(code, field.replace("input_schema", "vars_schema"))]


def test_a_property_named_default_beside_a_sensitive_field_is_not_reported() -> None:
    token = {"x-sensitive": True, "pattern": "^a"}
    assert typed_in({"properties": {"default": {"type": "string"}, "token": token}}) == []


UNCHECKED = (
    "This schema can't be read, so this value can't be checked against the fields it marks sensitive. Correct the "
    "schema first, or remove the value."
)


def test_a_default_beside_a_sensitive_field_is_reported_as_unchecked() -> None:
    schema = {"properties": {"n": {"default": 1, "enum": [1]}, "token": {"x-sensitive": True, "pattern": "^a"}}}
    found = [d for d in settings_found(input_schema=schema) if d.code.startswith("sensitive.")]
    assert [(d.code, d.field, d.message) for d in found] == [
        ("sensitive.default", "/settings/input_schema/properties/n", UNCHECKED),
        ("sensitive.literal", "/settings/input_schema/properties/n/enum", UNCHECKED),
    ]


UNREADABLE_K = {"k": {**SECRET, "pattern": "^a"}}


@pytest.mark.parametrize(
    "schema,field",
    [
        ({"allOf": [{"default": {"k": "tok"}}], "properties": UNREADABLE_K}, "/allOf/0"),
        ({"allOf": [{"enum": [{"k": "tok"}]}], "properties": UNREADABLE_K}, "/allOf/0/enum"),
        ({"allOf": [{"default": {"k": "tok"}}], "then": MARKED_K}, "/allOf/0"),
        ({"if": {"const": {"k": "tok"}}, "properties": UNREADABLE_K}, "/if/const"),
        ({"dependentSchemas": {"k": {"default": {"k": "tok"}}}, "properties": UNREADABLE_K}, "/dependentSchemas/k"),
        (
            {"allOf": [{"default": {"k": "tok"}}], "properties": {"k": {**SECRET, "type": "strin"}}},
            "/allOf/0",
        ),
        # another field's default, which nothing marks
        (
            {
                "properties": {
                    "conn": {"properties": {"retries": {"default": 3}, "token": SECRET}},
                    "url": {"pattern": "^h"},
                }
            },
            "/properties/conn/properties/retries",
        ),
        # what stands where a field's schema goes can't be one: it's a value
        ({"x-sensitive": True, "properties": {"type": "string", "default": "tok"}}, "/properties"),
        # the names of an older draft's keywords
        ({"definitions": {"default": {"default": "tok"}, "s": SECRET}}, "/definitions/default"),
        ({"dependencies": {"enum": {"default": "tok"}, "s": SECRET}}, "/dependencies/enum"),
    ],
)
def test_every_literal_of_an_unreadable_schema_with_a_mark_is_reported(schema: Any, field: str) -> None:
    at = f"/settings/input_schema{field}"
    keyword = field.rsplit("/", 1)[1]
    code = "sensitive.literal" if keyword in ("enum", "const") and "dependencies" not in field else "sensitive.default"
    assert typed_in(schema) == [(code, at)]


def test_the_names_of_fields_are_no_literals() -> None:
    names = {name: {"type": "string"} for name in ("default", "enum", "const", "examples")}
    for keyword in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies"):
        assert unread_schema_writes("input_schema", {keyword: names, "x-sensitive": True}) == []


def test_a_literal_in_a_schema_without_a_mark_is_not_reported() -> None:
    assert typed_in({"properties": {"n": {"$ref": "#/$defs/gone", "default": "tok", "enum": ["tok"]}}}) == []


def test_the_scan_takes_anything() -> None:
    for raw in (None, 1, [], [{}], "s"):
        assert unread_schema_writes("input_schema", raw) == []
    deep: Any = {"x-sensitive": True, "default": "tok"}
    for _ in range(5000):
        deep = {"items": [deep]}
    assert [d.code for d in unread_schema_writes("input_schema", deep)] == ["sensitive.default"]
    for odd in ({"properties": 1}, {"properties": [1]}, {"$ref": []}, {"enum": None}, {"$defs": {"a": None}}):
        unread_schema_writes("input_schema", {**odd, "x-sensitive": True})


@pytest.mark.parametrize("label", ["input_schema", "vars_schema"])
def test_a_schema_error_doesnt_quote_what_a_sensitive_field_holds(label: str) -> None:
    text = typed()
    plain = {"type": "object", "properties": {"k": {"enum": text}}}
    marked = {"type": "object", "properties": {"k": {"enum": text, "x-sensitive": True}}}
    for schema in (marked, plain):
        [error] = [d for d in settings_found(**{label: schema}) if d.code == "settings.invalid_schema"]
        assert error.message == "`enum` isn't written as JSON Schema expects."
        assert text not in repr(settings_found(**{label: schema}))


# ---- a literal and the mark that covers it, written in two places ----------------------------------------------------

K_DEFAULT = {"type": "object", "properties": {"k": {"type": "string", "default": "tok"}}}
K_AT = "/properties/k"
OBJECT_O = {"type": "object", "properties": {"o": {"default": {"k": "tok"}}}}
TWICE: dict[str, tuple[dict[str, Any], str, str]] = {  # the schema, where the literal is, its keyword
    # readable
    "another branch": ({**K_DEFAULT, "allOf": [{"properties": {"k": SECRET}}]}, K_AT, "default"),
    "two branches": ({"allOf": [K_DEFAULT, {"anyOf": [{"properties": {"k": SECRET}}]}]}, "/allOf/0" + K_AT, "default"),
    "an object's part": ({**OBJECT_O, "allOf": [{"properties": {"o": MARKED_K}}]}, "/properties/o", "default"),
    "a definition": (
        {
            "properties": {"o": {"$ref": "#/$defs/d"}},
            "allOf": [{"properties": {"o": MARKED_K}}],
            "$defs": {"d": K_DEFAULT},
        },
        "/$defs/d" + K_AT,
        "default",
    ),
    "a definition nothing refers to": (
        {"$defs": {"d": {**K_DEFAULT, "allOf": [MARKED_K]}}},
        "/$defs/d" + K_AT,
        "default",
    ),
    "a list's element": (
        {
            "properties": {"o": {"prefixItems": [{}, {"const": "tok"}]}},
            "allOf": [{"properties": {"o": {"items": SECRET}}}],
        },
        "/properties/o/prefixItems/1",
        "const",
    ),
    "a condition": (
        {"properties": {"k": SECRET}, "if": {"properties": {"k": {"const": "tok"}}}},
        "/if" + K_AT,
        "const",
    ),
    "a marked additionalProperties": ({**K_DEFAULT, "allOf": [{"additionalProperties": SECRET}]}, K_AT, "default"),
    "an unnamed key": (
        {**MARKED_K, "allOf": [{"additionalProperties": {"default": "tok"}}]},
        "/allOf/0/additionalProperties",
        "default",
    ),
    "a map's sensitive keys": (
        {**K_DEFAULT, "propertyNames": {"x-sensitive": True}},
        K_AT,
        "default",
    ),
    # unreadable
    "then": ({**K_DEFAULT, "then": MARKED_K}, K_AT, "default"),
    "a pattern": ({**K_DEFAULT, "allOf": [{"properties": {"k": {**SECRET, "pattern": "^a"}}}]}, K_AT, "default"),
    "then, an object's part": ({**OBJECT_O, "then": {"properties": {"o": MARKED_K}}}, "/properties/o", "default"),
    "then, any key": ({**K_DEFAULT, "then": {"additionalProperties": SECRET}}, K_AT, "default"),
    "then, an unnamed key": (
        {"additionalProperties": {"default": "tok"}, "then": MARKED_K},
        "/additionalProperties",
        "default",
    ),
}


def literals_found(schema: Any, label: str = "input_schema") -> list[tuple[str, str | None]]:
    return [(d.code, d.field) for d in settings_found(**{label: schema}) if d.code.startswith("sensitive.")]


@pytest.mark.parametrize("label", ["input_schema", "vars_schema"])
@pytest.mark.parametrize("shape", TWICE)
def test_a_literal_a_mark_written_elsewhere_covers_is_reported(shape: str, label: str) -> None:
    schema, where, keyword = TWICE[shape]
    at = f"/settings/{label}{where}"
    expected = ("sensitive.default", at) if keyword == "default" else ("sensitive.literal", f"{at}/{keyword}")
    assert literals_found(schema, label) == [expected]


PLAIN_DEFAULT = {"type": "string", "default": "eu"}


def test_a_default_of_a_field_no_mark_covers_is_not_reported() -> None:
    beside = {"type": "object", "properties": {"k": {"type": "string", "default": "a"}, "j": SECRET}}
    nested = {**K_DEFAULT, "allOf": [{"properties": {"o": MARKED_K}}]}  # another object's `k`
    tree = {"type": "object", "properties": {"c": {"$ref": "#/$defs/t"}, "n": {"default": 1}, "s": SECRET}}
    recursive = {"properties": {"c": {"$ref": "#/$defs/t"}}, "$defs": {"t": tree}}
    for schema in (beside, {**K_DEFAULT, "allOf": [{"properties": {"j": SECRET}}]}, nested, recursive):
        assert settings_found(input_schema=schema) == []


def test_a_schema_with_too_many_positions_to_follow_has_every_literal_reported() -> None:
    size = 40  # the definitions that apply at a position are any of 2 ** 40 sets
    step: dict[str, Any] = {
        f"d{i}": {"properties": {x: {"$ref": f"#/$defs/d{i + 1}"} for x in "ab"}} for i in range(size)
    }
    both = {"allOf": [{"$ref": "#/$defs/any"}, {"$ref": "#/$defs/d0"}]}
    defs = {"any": {"properties": {"a": both, "b": {"$ref": "#/$defs/any"}}}, **step, f"d{size}": SECRET}
    schema = {"$ref": "#/$defs/any", "properties": {"n": {"default": 1}}, "$defs": defs}
    assert literals_found(schema) == [("sensitive.default", "/settings/input_schema/properties/n")]


@pytest.mark.parametrize(
    "field",
    [
        {"propertyNames": {"enum": ["a"]}},
        {"type": "array", "contains": {"const": "x"}},
        {"additionalProperties": {"properties": {"n": {"default": 1}}}},
        {"properties": {"n": {"default": 1}}, "default": {}},
        {"type": "array", "prefixItems": [{"const": 1}], "items": {"default": 1}},
        # what describes any other key says nothing of a declared one
        {"properties": {"region": PLAIN_DEFAULT}, "additionalProperties": SECRET},
        {"properties": {"region": PLAIN_DEFAULT}, "additionalProperties": SECRET, "default": {"region": "eu"}},
        {"properties": {"o": {"type": "object"}}, "additionalProperties": MARKED_K, "default": {"o": {"k": "eu"}}},
        {"properties": {"region": True}, "additionalProperties": SECRET, "default": {"region": "eu"}},
        {**MARKED_K, "additionalProperties": PLAIN_DEFAULT},
        {**MARKED_K, "additionalProperties": {"properties": {"n": {"default": 1}}, "default": {"n": 1}}},
        {**MARKED_K, "allOf": [{"properties": {"k": {}}, "additionalProperties": PLAIN_DEFAULT}]},
        # nor does a tuple's position say anything of another
        {"type": "array", "prefixItems": [SECRET, PLAIN_DEFAULT]},
        {"type": "array", "prefixItems": [{"type": "string"}, SECRET], "default": ["plain"]},
        {"type": "array", "prefixItems": [{"type": "object"}, MARKED_K], "default": [{"k": "plain"}]},
    ],
)
def test_a_literal_beside_an_unrelated_sensitive_field_is_not_reported(field: dict[str, Any]) -> None:
    assert settings_found(input_schema={"type": "object", "properties": {"token": SECRET, "f": field}}) == []


def test_a_literal_under_a_refused_keyword_beside_an_unrelated_sensitive_field_is_not_covered() -> None:
    field = {"type": "array", "prefixItems": [{"const": 1}], "unevaluatedItems": {"enum": [1]}}
    assert covered_literals({"type": "object", "properties": {"token": SECRET, "f": field}}) == []


def test_a_definition_shared_with_a_sensitive_field_marks_only_that_field() -> None:
    by_ref = {"$ref": "#/$defs/s"}
    properties = {"token": {**by_ref, "x-sensitive": True}, "name": {**by_ref, "default": "a"}}
    assert settings_found(input_schema={"properties": properties, "$defs": {"s": {"type": "string"}}}) == []


O_DEFAULT = {"properties": {"o": {"allOf": [{"default": {"k": "tok"}}]}}}
O_MARKED = {"properties": {"o": MARKED_K}}


@pytest.mark.parametrize(
    "schema,where,keyword",
    [
        ({**O_DEFAULT, "anyOf": [O_MARKED]}, "/properties/o/allOf/0", "default"),
        ({"allOf": [{"examples": [{"o": {"k": "tok"}}]}], **O_MARKED}, "/allOf/0", "examples"),
        ({"allOf": [{"const": {"l": [{"k": "tok"}]}}], "properties": {"l": {"items": MARKED_K}}}, "/allOf/0", "const"),
        ({"allOf": [{"default": {"x": "tok"}}], "additionalProperties": SECRET}, "/allOf/0", "default"),
        ({"allOf": [{"default": {"x": 1}}], "propertyNames": SECRET}, "/allOf/0", "default"),
        # what describes any other key, beside a named one
        ({**O_DEFAULT, "allOf": [{"additionalProperties": MARKED_K}]}, "/properties/o/allOf/0", "default"),
        (
            {**O_MARKED, "allOf": [{"additionalProperties": {"default": {"k": "tok"}}}]},
            "/allOf/0/additionalProperties",
            "default",
        ),
        (
            {**O_MARKED, "allOf": [{"additionalProperties": {"properties": {"k": {"default": "tok"}}}}]},
            "/allOf/0/additionalProperties/properties/k",
            "default",
        ),
        (
            {"properties": {"l": {"allOf": [{"contains": {"const": "tok"}}, {"items": SECRET}]}}},
            "/properties/l/allOf/0/contains",
            "const",
        ),
        (
            {"allOf": [{"unevaluatedProperties": {"default": "tok"}}], "additionalProperties": SECRET},
            "/allOf/0/unevaluatedProperties",
            "default",
        ),
        (
            {"allOf": [{"propertyNames": {"const": "tok"}}, {"propertyNames": SECRET}]},
            "/allOf/0/propertyNames",
            "const",
        ),
        (
            {"properties": {"t": {**SECRET, "contentSchema": {"default": "tok"}}}},
            "/properties/t/contentSchema",
            "default",
        ),
        # a pattern, and another branch's `additionalProperties`, describe a declared key too
        ({**K_DEFAULT, "patternProperties": {"^k": SECRET}}, K_AT, "default"),
        (
            {**K_DEFAULT, "additionalProperties": {}, "allOf": [{"additionalProperties": SECRET}]},
            K_AT,
            "default",
        ),
        (
            {**OBJECT_O, "additionalProperties": {}, "allOf": [{"additionalProperties": MARKED_K}]},
            "/properties/o",
            "default",
        ),
        (
            {"default": {"o": {"k": "tok"}}, "properties": {"o": {}}, "allOf": [{"additionalProperties": MARKED_K}]},
            "",
            "default",
        ),
        (  # one of the marked keys is declared beside it, not the other
            {
                "properties": {"k": SECRET, "j": SECRET},
                "allOf": [{"properties": {"k": {}}, "additionalProperties": {"properties": {"n": {"default": "tok"}}}}],
            },
            "/allOf/0/additionalProperties/properties/n",
            "default",
        ),
        ({**MARKED_K, "patternProperties": {"^a": {"default": "tok"}}}, "/patternProperties/^a", "default"),
        # a tuple's position, beside another branch's and beside `items`, which is read at every position
        (
            {"allOf": [{"prefixItems": [{}, {"default": "tok"}]}, {"prefixItems": [{}, SECRET]}]},
            "/allOf/0/prefixItems/1",
            "default",
        ),
        ({"default": ["a", "tok"], "prefixItems": [{}, SECRET]}, "", "default"),
        ({"default": ["a", "tok"], "prefixItems": [True, SECRET]}, "", "default"),
        ({"default": ["a", "tok"], "prefixItems": [{}], "items": SECRET}, "", "default"),
        ({"prefixItems": [{"default": "tok"}], "items": SECRET}, "/prefixItems/0", "default"),
    ],
)
def test_a_literal_is_followed_to_the_position_it_describes(schema: Any, where: str, keyword: str) -> None:
    assert covered_literals(schema) == [(where, keyword)]


@pytest.mark.parametrize("nested_first", [True, False])
def test_a_field_whose_name_reads_as_a_path_is_its_own_position(nested_first: bool) -> None:
    def fields(sub: dict[str, Any]) -> dict[str, Any]:
        both = [("a", {"properties": {"b": {}}}), ("a/properties/b", sub)]
        return {"properties": dict(both if nested_first else both[::-1])}

    schema = {**fields({"default": "tok"}), "allOf": [fields(SECRET)]}
    assert literals_found(schema) == [("sensitive.default", "/settings/input_schema/properties/a~1properties~1b")]
    schema = fields({**SECRET, "default": "tok"})  # both in one place: reported once
    assert literals_found(schema) == [("sensitive.default", "/settings/input_schema/properties/a~1properties~1b")]


def branches_with_defaults(size: int) -> dict[str, Any]:
    return {"properties": {"k": SECRET}, "allOf": [{"default": {"a": 1}} for _ in range(size)]}


def branches_for_any_key(size: int) -> dict[str, Any]:
    keys = {f"p{i}": {} for i in range(size)}
    return {"properties": {"k": SECRET, **keys}, "allOf": [{"additionalProperties": {}} for _ in range(size)]}


def tuple_beside_items(size: int) -> dict[str, Any]:
    items = {"prefixItems": [{}] * size, "allOf": [{"items": {}}] * size}
    return {"properties": {"k": SECRET, "l": items}}


def branches_with_their_own_key(size: int) -> dict[str, Any]:
    own = [{"properties": {f"p{i}": {}}, "additionalProperties": {}} for i in range(size)]
    return {"properties": {"k": SECRET}, "allOf": own}


def diamond_of_references(size: int) -> dict[str, Any]:
    """`size` definitions, each referring twice to the next: 2 ** size paths from the first to the last."""
    defs = {f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}] * 2} for i in range(size)}
    first = {"$ref": "#/$defs/d0"}
    return {"properties": {"k": SECRET, "n": first}, "$defs": {**defs, f"d{size}": {"type": "string"}}}


SHAPES = [
    branches_with_defaults,
    branches_for_any_key,
    branches_with_their_own_key,
    tuple_beside_items,
]


@pytest.mark.parametrize("shape", SHAPES)
def test_the_scan_of_a_wide_schema_costs_in_proportion_to_it(shape: Any) -> None:
    def units(size: int) -> int:
        scan = _LiteralScan(shape(size))
        scan.run()
        return scan.units

    assert 200 < units(200) < units(400) < 2.1 * units(200)
    assert covered_literals(shape(4000)) == []  # within the limit


def test_definitions_that_refer_twice_to_the_next_are_each_read_a_few_times() -> None:
    schema, limit = diamond_of_references(24), 10_000
    schema["$defs"]["d24"]["default"] = "a"
    assert covered_literals(schema, limit) == []  # within the limit: past it, this one would be reported
    schema["allOf"] = [{"properties": {"n": SECRET}}]
    assert covered_literals(schema, limit) == [("/$defs/d24", "default")]


def test_past_the_limit_every_literal_is_reported() -> None:
    schema = {"properties": {"a/b": {"enum": [1]}, "n": {"default": 1}, "k": SECRET}, "$defs": {"d": {"const": 1}}}
    every = [("/$defs/d", "const"), ("/properties/a~1b", "enum"), ("/properties/n", "default")]
    assert covered_literals(schema) == []
    scan = _LiteralScan(schema)
    scan.run()
    for limit in range(scan.units):
        assert covered_literals(schema, limit) == every
    assert covered_literals(schema, scan.units) == []


def _places_before(value: Any, where: str = "") -> Any:
    """Every part's pointer, as the scan listed them before it walked only the ways to what it found."""
    yield where
    if is_envelope(value):
        return
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _places_before(child, where + pointer_str((key,)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _places_before(child, f"{where}/{index}")


def _config(rng: random.Random, depth: int = 0) -> Any:
    roll = rng.random()
    if depth > 4 or roll < 0.3:
        return rng.choice([0, "s", None, True, ref("trigger.a"), {"$value": {"kind": "literal", "value": {"k": [1]}}}])
    if roll < 0.7:
        names = ["a", "b", "", "~", "/", "a/b", "~1", "~0", "0", "1", "01", "10", "é", "$value", "n" * 300]
        return {name: _config(rng, depth + 1) for name in rng.sample(names, rng.randint(0, 5))}
    return [_config(rng, depth + 1) for _ in range(rng.randint(0, 12))]


def test_found_places_come_in_the_configs_order_as_before() -> None:
    rng = random.Random(20261228)  # noqa: S311 - a fixed seed for generated configs
    some = 0
    for _ in range(3000):
        config = _config(rng)
        every = list(_places_before(config))
        found = set(rng.sample(every, rng.randint(0, min(6, len(every)))))
        found |= {"/not/there", "/0/x", "/a~", "/-1", "/01"}  # pointers of no part of it are found nowhere
        expected = [where for where in every if where in found]
        assert _in_order(config, found) == expected
        some += bool(expected)
    assert some > 2000


def test_the_scan_writes_no_pointer_for_what_it_doesnt_report() -> None:
    wide = {"token": "typed", "body": {"n" * 256: [0] * 200_000}}
    tracemalloc.start()
    try:
        assert _in_order(wide, {"/token"}) == ["/token"]
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 100_000  # bytes: a pointer for each of the 200,000 values would be 51 MB
