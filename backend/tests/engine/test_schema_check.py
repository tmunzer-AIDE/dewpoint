# SPDX-License-Identifier: Apache-2.0
"""What the check says of a value: whether it fits, and where and by which rule it doesn't."""

import inspect
import sys
from collections.abc import Callable
from typing import Any

import pytest

from dewpoint.engine import schema_check
from dewpoint.engine.schema_check import (
    KEYWORDS,
    MAX_DEPTH,
    MAX_ERRORS,
    MAX_KEPT,
    Budget,
    Problem,
    TooCostly,
    errors,
    fits,
    input_budget,
    values_in,
)

AMPLE = 1_000_000_000
BIG = 10**400  # past a float's range


def found(schema: Any, value: Any, **options: Any) -> list[Problem]:
    return list(errors(schema, value, Budget(AMPLE), **options))


def spent(schema: Any, value: Any, **options: Any) -> int:
    budget = Budget(AMPLE)
    list(errors(schema, value, budget, **options))
    return AMPLE - budget.left


# A keyword's schema, values that fit, and values that don't with the places and keywords told.
CASES: list[tuple[dict[str, Any], list[Any], list[tuple[Any, list[tuple[tuple[str | int, ...], str]]]]]] = [
    ({"type": "string"}, ["", "a"], [(1, [((), "type")]), (None, [((), "type")])]),
    ({"type": "integer"}, [1, 1.0, -3, BIG], [(1.5, [((), "type")]), (True, [((), "type")]), ("1", [((), "type")])]),
    ({"type": "number"}, [1, 1.5, BIG], [(False, [((), "type")])]),
    ({"type": "boolean"}, [True, False], [(0, [((), "type")])]),
    ({"type": "null"}, [None], [(0, [((), "type")]), (False, [((), "type")])]),
    ({"type": "object"}, [{}], [([], [((), "type")])]),
    ({"type": "array"}, [[]], [({}, [((), "type")])]),
    ({"type": ["null", "integer"]}, [None, 2], [("a", [((), "type")])]),
    ({"enum": ["a", 1, None, [1]]}, ["a", 1.0, None, [1.0]], [(True, [((), "enum")]), ([True], [((), "enum")])]),
    ({"enum": []}, [], [(1, [((), "enum")])]),
    ({"const": {"a": [1]}}, [{"a": [1.0]}], [({"a": [True]}, [((), "const")]), ({"a": 1}, [((), "const")])]),
    ({"properties": {"a": {"type": "null"}}}, [{}, {"a": None}, {"b": 1}, 3], [({"a": 1}, [(("a",), "type")])]),
    ({"required": ["a", "b"]}, [{"a": 1, "b": None}, [], "a"], [({"a": 1}, [((), "required")]), ({}, [((),
     "required")])]),
    ({"properties": {"a": {}}, "additionalProperties": False}, [{"a": 1}, {}, 1], [({"b": 1, "c": 1}, [((),
     "additionalProperties")])]),
    ({"properties": {"a": {}}, "additionalProperties": {"type": "null"}}, [{"a": 1, "b": None}], [({"b": 1, "c": 2},
     [(("b",), "type"), (("c",), "type")])]),
    ({"additionalProperties": True}, [{"a": 1}], []),
    ({"propertyNames": {"maxLength": 1}}, [{"a": 1}, "abc"], [({"abc": 1, "de": 2}, [((), "maxLength"), ((),
     "maxLength")])]),
    ({"items": {"type": "null"}}, [[], [None], {"a": 1}], [([None, 1], [((1,), "type")])]),
    ({"items": False}, [[]], [([1, 2], [((), "items")])]),
    ({"prefixItems": [{"type": "null"}, True], "items": {"type": "string"}}, [[], [None], [None, 1, "a"], "a"],
     [([1, 1, 1], [((0,), "type"), ((2,), "type")])]),
    ({"prefixItems": [True], "items": False}, [[1]], [([1, 2], [((), "items")])]),
    ({"minItems": 1}, [[1], {}], [([], [((), "minItems")])]),
    ({"maxItems": 1.0}, [[1], "abc"], [([1, 2], [((), "maxItems")])]),
    ({"uniqueItems": True}, [[], [1, "1", True, None], [0, False], [[1], [True]], {"a": 1}],
     [([1, 1.0], [((), "uniqueItems")]), ([{"a": 1, "b": 2}, {"b": 2, "a": 1}], [((), "uniqueItems")])]),
    ({"uniqueItems": False}, [[1, 1]], []),
    ({"minLength": 2}, ["ab", "\U0001f600\U0001f600", 1], [("\U0001f600", [((), "minLength")])]),
    ({"maxLength": 1}, ["\U0001f600", [1, 2]], [("ab", [((), "maxLength")])]),
    ({"pattern": "b$"}, ["ab", 1], [("ba", [((), "pattern")])]),
    ({"minimum": 1}, [1, 1.0, BIG, "a", False], [(0.5, [((), "minimum")])]),
    ({"maximum": 1.5}, [1.5, None], [(2, [((), "maximum")]), (BIG, [((), "maximum")])]),
    ({"exclusiveMinimum": 1}, [1.1], [(1.0, [((), "exclusiveMinimum")])]),
    ({"exclusiveMaximum": 1}, [0, True], [(1, [((), "exclusiveMaximum")])]),
    ({"multipleOf": 2}, [4, 4.0, 0, "a", True, BIG], [(3, [((), "multipleOf")]), (2.5, [((), "multipleOf")])]),
    ({"minProperties": 1}, [{"a": 1}, []], [({}, [((), "minProperties")])]),
    ({"maxProperties": 0}, [{}, [1]], [({"a": 1}, [((), "maxProperties")])]),
    ({"allOf": [{"type": "integer"}, {"minimum": 3}]}, [3], [("a", [((), "type")]), (1, [((), "minimum")]), (1.5,
     [((), "type"), ((), "minimum")])]),
    ({"anyOf": [{"type": "integer"}, {"minimum": 3}]}, [1, 3.5, "a"], [(1.5, [((), "anyOf")])]),
    ({"oneOf": [{"type": "integer"}, {"minimum": 3}]}, [1, 3.5], [(1.5, [((), "oneOf")]), (4, [((), "oneOf")])]),
    ({"not": {"type": "integer"}}, ["a"], [(1, [((), "not")])]),
    ({"$ref": "#/$defs/A", "maximum": 5, "$defs": {"A": {"type": "integer"}}}, [5], [(6, [((), "maximum")]), (7.5,
     [((), "type"), ((), "maximum")])]),
    ({"contains": {"type": "null"}}, [[1, None], {}], [([], [((), "contains")]), ([1], [((), "contains")])]),
    ({"contains": {"type": "null"}, "minContains": 2}, [[None, 1, None]], [([1], [((), "contains")]), ([None], [((),
     "minContains")])]),
    ({"contains": {"type": "null"}, "minContains": 0}, [[], [1]], []),
    ({"contains": {"type": "null"}, "maxContains": 1}, [[None, 1]], [([None, None], [((), "maxContains")]), ([1],
     [((), "contains")])]),
    ({"contains": {"type": "null"}, "minContains": 0, "maxContains": 0}, [[1]], [([None], [((), "maxContains")])]),
    ({"minContains": 3, "maxContains": 0, "then": False, "else": False}, [[1]], []),
    ({"if": {"type": "integer"}, "then": {"minimum": 3}, "else": {"type": "null"}}, [3, None], [(1, [((),
     "minimum")]), ("a", [((), "type")])]),
    ({"if": False, "then": False}, [1], []),
    ({"if": True, "else": False}, [1], []),
    ({"dependentRequired": {"a": ["b", "c"], "z": ["y"]}}, [{}, {"b": 1}, {"a": 1, "b": 1, "c": 1}, "a"], [({"a": 1},
     [((), "dependentRequired")])]),
    ({"dependentSchemas": {"a": {"maxProperties": 1}, "z": False}}, [{}, {"a": 1}, {"b": 1, "c": 1}, ["a"]],
     [({"a": 1, "b": 1}, [((), "maxProperties")])]),
    ({"$defs": {"A": False}, "title": "t", "x-a": {"nope": 1}, "format": "date"}, [1, "soon"], []),
]  # fmt: skip


@pytest.mark.parametrize(("schema", "good", "bad"), CASES, ids=lambda v: "+".join(v) if isinstance(v, dict) else "")
def test_each_keyword(schema: dict[str, Any], good: list[Any], bad: list[Any]) -> None:
    for value in good:
        assert found(schema, value) == [], value
        assert fits(schema, value, Budget(AMPLE)) is True
    for value, told in bad:
        problems = found(schema, value)
        assert [(p.path, p.keyword) for p in problems] == told, value
        assert fits(schema, value, Budget(AMPLE)) is False
        for p in problems:
            assert p.rule == (p.schema[p.keyword] if isinstance(p.schema, dict) else False)


def test_every_supported_keyword_has_a_case() -> None:
    assert {keyword for schema, _, _ in CASES for keyword in schema} >= set(KEYWORDS)


def test_a_boolean_schema() -> None:
    assert found(True, 1) == []
    assert found(False, 1) == [Problem((), "", False, 1, False)]
    # The library's place for a property or an item refused by `false`: the object or list that holds it.
    assert found({"properties": {"a": False}}, {"a": 1}) == [Problem((), "", False, 1, False)]
    assert found({"items": {"prefixItems": [False]}}, [[1]]) == [Problem((0,), "", False, 1, False)]
    assert found({"items": {"allOf": [False]}}, [1]) == [Problem((0,), "", False, 1, False)]


def test_a_problem_refers_to_the_value_and_the_schema() -> None:
    inner = {"items": {"maxProperties": 0}}
    value = {"rows": [{}, {"a": 1}]}
    (problem,) = found({"properties": {"rows": inner}}, value)
    assert problem.path == ("rows", 1)
    assert problem.instance is value["rows"][1]
    assert problem.schema is inner["items"]


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        (1, 1.0, True), (0, -0.0, True), (True, 1, False), (False, 0, False), (None, False, False), ("1", 1, False),
        ([1, [2]], [1.0, [2.0]], True), ([True], [1], False), ([1, 2], [2, 1], False), ([], {}, False),
        ({"a": 1, "b": [0]}, {"b": [0.0], "a": 1.0}, True), ({"a": 0}, {"a": False}, False), ({"a": 1}, {"b": 1},
         False),
        ({"a": None}, {}, False), (2**53 + 1, float(2**53), False), (10**300, 1e300, False), (1e300, int(1e300), True),
        (0.1, 0.1, True), (0.5, 1, False), (BIG, BIG + 1, False), ("null", None, False), ("0x1", 1, False),
        ([None], ["null"], False), ("é", "e\u0301", False), ([[]], [{}], False), ("a" * 200, "a" * 199 + "b", False),
    ],
)  # fmt: skip
def test_equality(one: Any, other: Any, same: bool) -> None:
    for a, b in ((one, other), (other, one)):
        assert fits({"const": a}, b, Budget(AMPLE)) is same
        assert fits({"enum": ["no", 77, [], {"z": 1}, a]}, b, Budget(AMPLE)) is (same or b == [])
        assert fits({"enum": [*range(100, 120), a]}, b, Budget(AMPLE)) is same
        assert fits({"uniqueItems": True}, [a, b], Budget(AMPLE)) is not same
        assert fits({"uniqueItems": True}, [{"k": [a]}, 5, {"k": [b]}], Budget(AMPLE)) is not same


def test_an_enum_of_mixed_kinds_answers_for_each_value_in_one_check() -> None:
    entries = [1, "1", False, None, [1, [True]], {"a": [0.0], "b": 2}, "null", 1.5]
    good = [1.0, 1, "1", False, None, [1.0, [True]], {"b": 2.0, "a": [0]}, "null", 1.5]
    bad = [True, 0, "", [1, [1]], [True, [True]], {"a": [False], "b": 2}, {"a": [0]}, "1.5", [], {}, [None]]
    schema = {"items": {"enum": entries}}
    assert found(schema, good) == []
    assert [p.path for p in found(schema, [*good, *bad])] == [(len(good) + i,) for i in range(len(bad))]
    two = {"prefixItems": [{"enum": [1]}, {"enum": [2]}, {"enum": [1]}]}  # each list has keys of its own
    assert [p.path for p in found(two, [2, 2, 1])] == [(0,)]


@pytest.mark.parametrize(
    ("rule", "value", "multiple"),
    [
        (0.5, BIG, True), (0.5, BIG + 1, True), (0.1, BIG, False), (BIG, 1.5, False), (BIG, 0.0, True), (BIG, BIG * 3,
         True),
        (BIG, BIG + 1, False), (3, BIG, False), (1e-300, 10**400, False), (2.0**-1074, 1e308, True), (1e300, BIG,
         False),
        (0.1, 0.5, True), (0.1, 1.1, True), (0.01, 19.99, False), (1.0, 3, True), (1, 2.5, False),
        (0.5, float("inf"), False), (2, float("nan"), False), (0.5, float("nan"), False),
    ],
)  # fmt: skip
def test_multiple_of_answers_whatever_the_numbers(rule: Any, value: Any, multiple: bool) -> None:
    assert fits({"multipleOf": rule}, value, Budget(AMPLE)) is multiple


def test_one_of_says_how_many_fit() -> None:
    schema = {"oneOf": [{"type": "integer"}, {"minimum": 3}, {"maximum": 9}, {"unread": 1}]}
    (two,) = found(schema, 5)
    assert (two.matched, two.branches) == (2, ())
    (none,) = found({"oneOf": [{"type": "string"}, {"minimum": 3}]}, 1)
    assert none.matched == 0
    (two,) = found({"oneOf": [{"type": "string"}, True, {}]}, 1, branches=True)
    assert (two.matched, two.branches) == (2, ())


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_branches_are_told_when_asked(keyword: str) -> None:
    nested = {"anyOf": [{"required": ["b"]}, {"maxProperties": 0}]}
    schema = {"properties": {"p": {keyword: [{"type": "string"}, {"minProperties": 2, "properties": {"a": nested}}]}}}
    value = {"p": {"a": {"x": 1}}}
    (problem,) = found(schema, value)
    assert problem.branches == ()
    (problem,) = found(schema, value, branches=True)
    assert [[(p.path, p.keyword) for p in branch] for branch in problem.branches] == [
        [(("p",), "type")],
        [(("p",), "minProperties"), (("p", "a"), "anyOf")],
    ]
    inner = problem.branches[1][1]
    assert [[p.keyword for p in branch] for branch in inner.branches] == [["required"], ["maxProperties"]]


def test_what_only_asks_whether_a_branch_fits_keeps_nothing() -> None:
    choice = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    for schema in ({"not": {"not": choice}}, {"contains": choice}, {"if": choice, "else": False}):
        (problem,) = found(schema, [1], branches=True)
        assert problem.branches == ()


def test_the_problems_kept_for_branches_run_out() -> None:
    wide = {"items": {"type": "string"}}
    (problem,) = found({"anyOf": [wide]}, [1] * MAX_KEPT, branches=True)
    assert len(problem.branches[0]) == MAX_KEPT
    with pytest.raises(TooCostly):
        found({"anyOf": [wide]}, [1] * (MAX_KEPT + 1), branches=True)
    with pytest.raises(TooCostly):  # those told already are kept too
        found({"items": {"anyOf": [wide]}}, [[1] * MAX_KEPT, [1]], branches=True)
    assert found({"anyOf": [wide]}, [1] * (MAX_KEPT + 1)) != []


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
@pytest.mark.parametrize("last", [True, {"type": "array"}])
def test_the_problems_of_a_choice_that_passes_are_let_go(last: Any, keyword: str) -> None:
    schema = {"items": {keyword: [{"items": {"anyOf": [{"type": "string"}]}}, last]}}
    assert found(schema, [[1] * 100] * 100, branches=True) == []


def test_a_name_is_told_as_a_name() -> None:
    schema = {"propertyNames": {"allOf": [{"maxLength": 1}]}, "properties": {"abc": {"type": "string"}}}
    name, value = found({"properties": {"p": schema}}, {"p": {"abc": 1}})
    assert (name.path, name.keyword, name.instance, name.in_names) == (("p",), "maxLength", "abc", True)
    assert (value.path, value.keyword, value.in_names) == (("p", "abc"), "type", False)
    (choice,) = found({"propertyNames": {"anyOf": [False]}}, {"a": 1}, branches=True)
    assert choice.in_names and choice.branches[0][0].in_names


def test_a_missing_name_is_told_once_for_its_place() -> None:
    assert len(found({"required": ["a", "b", "c"]}, {})) == 1
    assert len(found({"dependentRequired": {"a": ["b", "c"], "d": ["e"]}}, {"a": 1, "d": 1})) == 1


def test_no_more_problems_than_the_limit() -> None:
    schema, value = {"items": {"type": "string"}}, list(range(1000))
    assert [p.path for p in found(schema, value)] == [(i,) for i in range(MAX_ERRORS)]
    assert [p.path for p in found(schema, value, limit=3)] == [(0,), (1,), (2,)]
    assert spent(schema, value, limit=3) < 20


@pytest.mark.parametrize("limit", [0, -1])
def test_a_limit_below_one_is_refused(limit: int) -> None:
    with pytest.raises(ValueError):
        found({"type": "string"}, 1, limit=limit)


def test_the_properties_present_are_told_whichever_side_is_walked() -> None:
    schema = {"properties": {f"p{i}": {"type": "string", "minimum": 5} for i in range(9)}}
    for value in ({"p3": 1, "z": 1, "p1": 2}, {**{f"z{i}": 1 for i in range(20)}, "p3": 1, "p1": 2}):
        told = [(p.path, p.keyword) for p in found(schema, value)]
        assert {path for path, _ in told} == {("p1",), ("p3",)}
        assert [k for path, k in told if path == ("p1",)] == ["type", "minimum"]


def deep(levels: int) -> Any:
    value: Any = 1
    for _ in range(levels):
        value = {"x": value}
    return value


NODE = {"$ref": "#/$defs/N", "$defs": {"N": {"type": "object", "properties": {"x": {"$ref": "#/$defs/N"}}}}}


def test_a_value_deeper_than_the_limit_is_too_costly() -> None:
    for check in (found, lambda s, v: fits(s, v, Budget(AMPLE))):
        with pytest.raises(TooCostly):
            check(NODE, deep(300))
    with pytest.raises(TooCostly):
        found({"const": deep(300)}, deep(300))
    with pytest.raises(TooCostly):
        found({"uniqueItems": True}, [deep(100_000)])


def test_a_reference_to_itself_is_too_costly() -> None:
    with pytest.raises(TooCostly):
        found({"$ref": "#/$defs/A", "$defs": {"A": {"allOf": [{"$ref": "#/$defs/A"}] * 2}}}, 1)


def under(frames: int, work: Callable[[], Any]) -> Any:
    """`work` done with `frames` calls already on the stack."""

    def call(more: int) -> Any:
        return work() if more <= 0 else call(more - 1)

    return call(frames - len(inspect.stack(0)) - 1)


def nested(levels: int, leaf: Any) -> tuple[Any, Any]:
    """A schema of `levels` applications one inside another, by every keyword that nests, the last `leaf`; its value."""
    schema, value = leaf, 1
    for i in range(levels - 1):
        kind = i % 8
        if kind == 0:
            schema, value = {"properties": {"x": schema}}, {"x": value}
        elif kind == 1:
            schema, value = {"items": schema}, [value]
        elif kind == 2:
            schema, value = {"prefixItems": [schema]}, [value]
        elif kind == 3:
            schema, value = {"additionalProperties": schema}, {"x": value}
        else:
            schema = [{"allOf": [schema]}, {"anyOf": [schema]}, {"if": True, "then": schema},
                      {"dependentSchemas": {"x": schema}}][kind - 4]  # fmt: skip
    return schema, value


@pytest.mark.parametrize("branches", [False, True])
def test_the_counted_depth_stops_a_check_and_not_the_stack(branches: bool) -> None:
    schema, value = nested(MAX_DEPTH, {"const": [1, {"a": 2}]})
    assert sys.getrecursionlimit() == 1000
    assert len(under(300, lambda: found(schema, value, branches=branches))) == 1
    assert under(300, lambda: fits(schema, value, Budget(AMPLE))) is False
    schema, value = nested(MAX_DEPTH + 1, {"type": "string"})
    with pytest.raises(TooCostly):
        found(schema, value, branches=branches)


def test_a_full_stack_is_too_costly_and_never_a_recursion_error() -> None:
    schema, value = nested(MAX_DEPTH, {"type": "string"})
    for check in (lambda: found(schema, value), lambda: fits(schema, value, Budget(AMPLE))):
        with pytest.raises(TooCostly):
            under(700, check)


@pytest.mark.parametrize(
    ("schema", "keyword"),
    [
        ({"made-up": 1}, "made-up"), ({"unevaluatedProperties": False}, "unevaluatedProperties"),
        ({"minimum": "1"}, "minimum"), ({"type": "str"}, "type"), ({"type": ["string", 1]}, "type"),
        ({"type": []}, "type"), ({"required": "a"}, "required"), ({"required": [1]}, "required"),
        ({"dependentRequired": {"a": "b"}}, "dependentRequired"), ({"dependentRequired": {"a": [1]}},
         "dependentRequired"),
        ({"allOf": []}, "allOf"), ({"anyOf": [1]}, "anyOf"), ({"properties": {"a": None}}, "properties"),
        ({"properties": []}, "properties"), ({"items": [{}]}, "items"), ({"not": 1}, "not"), ({"enum": "a"}, "enum"),
        ({"uniqueItems": 1}, "uniqueItems"), ({"multipleOf": 0}, "multipleOf"), ({"minLength": -1}, "minLength"),
        ({"pattern": "("}, "pattern"), ({"if": True, "then": 1}, "then"), ({"then": 1}, "then"),
        ({"contains": True, "minContains": "1"}, "minContains"), ({"items": True, "prefixItems": {}}, "prefixItems"),
        ({"additionalProperties": False, "properties": 1}, "properties"), ({"$defs": []}, "$defs"),
        ({"$ref": "#/$defs/A"}, "$ref"), ({"$ref": "#"}, "$ref"), ({"$ref": 1}, "$ref"),
        ({"$ref": "#/$defs/a~1b", "$defs": {"a~1b": {}, "a/b": {}}}, "$ref"), ({"$schema": "urn:other"}, "$schema"),
        ({"properties": {"a": {"$schema": schema_check.DIALECT}}}, "$schema"), ({"items": {"items": {"nope": 1}}},
         "nope"),
    ],
)  # fmt: skip
def test_a_schema_that_does_not_read_is_not_checked_against(schema: Any, keyword: str) -> None:
    for value in ({"a": "x"}, ["x", [1]], "x", 1):
        try:
            assert found(schema, value) == []  # the keyword wasn't come to, so the answer doesn't rest on it
        except ValueError as e:
            assert f"`{keyword}`" in str(e)
            break
    else:
        raise AssertionError("never refused")


@pytest.mark.parametrize("schema", [None, 1, "a", []])
def test_what_is_no_schema_is_not_checked_against(schema: Any) -> None:
    with pytest.raises(ValueError):
        found(schema, 1)
    with pytest.raises(ValueError):
        fits(schema, 1, Budget(9))


WORKING: tuple[Any, Any] = (
    {"oneOf": [{"type": "integer"}, {"not": {"contains": {"const": 9}}}], "if": {"minItems": 9},
     "else": {"uniqueItems": True},
     "anyOf": [False, {"items": {"enum": [*range(30), {"a": [1]}]}}], "maxItems": 9},
    [1, 29, {"a": [1]}],
)  # fmt: skip


def test_a_check_short_of_steps_never_says_the_value_fits() -> None:
    schema, value = WORKING
    need = spent(schema, value)
    assert found(schema, value) == []
    for steps in range(need):
        for check in (lambda b: fits(schema, value, b), lambda b: list(errors(schema, value, b, branches=True))):
            budget = Budget(steps)
            with pytest.raises(TooCostly):
                check(budget)
            assert budget.left == 0
    assert fits(schema, value, Budget(need))


def test_the_problems_found_are_told_before_the_steps_run_out() -> None:
    check = errors({"items": {"type": "string"}}, list(range(50)), Budget(20))
    assert next(check).path == (0,)
    with pytest.raises(TooCostly):
        list(check)


def test_a_budget_is_shared_and_never_goes_below_nothing() -> None:
    budget = Budget(10)
    budget.spend()
    budget.spend(4)
    assert budget.left == 5
    with pytest.raises(TooCostly):
        budget.spend(6)
    assert budget.left == 0
    with pytest.raises(TooCostly):
        fits(True, 1, budget)


def test_values_are_counted() -> None:
    assert values_in({"a": [1, "x", None], "b": {}}) == 6
    assert [values_in(v) for v in ("text", 1.5, True, None, [], {})] == [1] * 6
    value: Any = 1
    for _ in range(50_000):
        value = {"x": [value]}
    assert values_in(value) == 100_001


def test_an_inputs_budget_grows_with_it_up_to_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    per_value = schema_check.STEPS_PER_VALUE
    assert input_budget([1, 2]).left == schema_check.INPUT_STEPS + 3 * per_value
    monkeypatch.setattr(schema_check, "MAX_INPUT_STEPS", schema_check.INPUT_STEPS + 2 * per_value)
    assert input_budget([1, 2]).left == schema_check.INPUT_STEPS + 2 * per_value
