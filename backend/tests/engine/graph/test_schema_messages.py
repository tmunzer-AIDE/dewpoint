# SPDX-License-Identifier: Apache-2.0
"""A value's schema problem said without the value (ledger M25, the owner's ruling): jsonschema's own messages quote
the instance (`'…' is too short`), and a literal written into a field marked sensitive would reach the problems panel
and the API's answers. Each case's value holds a sentinel that must never appear in what's said."""

import random
import tracemalloc
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from dewpoint.engine.graph.schema_messages import explain, problems
from dewpoint.engine.schema_check import Budget, Problem, TooCostly, errors, unread
from tests.engine.graph.library_messages import problems as said_by_the_library
from tests.engine.test_schema_check_agrees import Generated

SECRET, NUMBER = "tok-9f2c", 41713


def found(schema: Any, instance: Any) -> list[Problem]:
    return list(errors(schema, instance, Budget(10_000)))


CASES: list[tuple[Any, Any, str]] = [
    ({"type": "integer"}, SECRET, "Must be an integer."),
    ({"type": ["string", "null"]}, NUMBER, "Must be a string or null."),
    ({"type": "object"}, [SECRET], "Must be an object."),
    ({"minLength": 12}, SECRET, "Must be at least 12 characters long."),
    ({"maxLength": 1}, SECRET, "Must be at most 1 character long."),
    ({"pattern": "^[0-9]+$"}, SECRET, "Must match the pattern `^[0-9]+$`."),
    ({"enum": ["sent", "unknown"]}, SECRET, 'Must be one of "sent", "unknown".'),
    ({"const": "sent"}, SECRET, 'Must be "sent".'),
    ({"minimum": NUMBER + 1}, NUMBER, f"Must be at least {NUMBER + 1}."),
    ({"maximum": 10}, NUMBER, "Must be at most 10."),
    ({"exclusiveMinimum": NUMBER + 5}, NUMBER, f"Must be greater than {NUMBER + 5}."),
    ({"exclusiveMaximum": 3}, NUMBER, "Must be less than 3."),
    ({"multipleOf": 5}, NUMBER, "Must be a multiple of 5."),
    ({"minItems": 3}, [SECRET], "Must have at least 3 items."),
    ({"maxItems": 1}, [SECRET, SECRET + "x"], "Must have at most 1 item."),
    ({"uniqueItems": True}, [SECRET, SECRET], "Must not repeat an item."),
    ({"contains": {"type": "integer"}}, [SECRET], "Must hold an item its schema asks for."),
    ({"minProperties": 2}, {"a": SECRET}, "Must have at least 2 properties."),
    ({"maxProperties": 0}, {"a": SECRET}, "Must have at most 0 properties."),
    ({"required": ["token", "outcome"]}, {"outcome": SECRET}, "Needs `token`."),
    (
        {"properties": {"a": {}}, "additionalProperties": False}, {"a": 1, "extra": SECRET},
        "Has a property its schema doesn't allow: `extra`.",
    ),
    ({"propertyNames": {"maxLength": 2}}, {SECRET: 1}, "Has a property whose name its schema doesn't allow."),
    ({"dependentRequired": {"user": ["password"]}}, {"user": SECRET}, "Needs `password` beside `user`."),
    ({"anyOf": [{"type": "integer"}, {"type": "boolean"}]}, SECRET, "Matches none of the forms its schema allows."),
    ({"oneOf": [{"type": "integer"}, {"type": "boolean"}]}, SECRET, "Matches none of the forms its schema allows."),
    (
        {"oneOf": [{"type": "string"}, {"minLength": 1}]}, SECRET,
        "Matches more than one of the forms its schema allows.",
    ),
    ({"not": {"type": "string"}}, SECRET, "Matches a form its schema rules out."),
    (False, SECRET, "Isn't allowed here."),
]  # fmt: skip


@pytest.mark.parametrize(("schema", "instance", "said"), CASES)
def test_a_schema_problem_is_said_without_the_value(schema: Any, instance: Any, said: str) -> None:
    told = found(schema, instance)
    assert told, "the case must fail its schema"
    for p in told:
        assert SECRET not in explain(p) and str(NUMBER) not in explain(p)
    assert explain(told[0]) == said


def test_a_property_named_like_a_keyword_is_still_a_property() -> None:
    schema = {"properties": {"propertyNames": {"maxLength": 2}}}
    [p] = found(schema, {"propertyNames": SECRET})
    assert explain(p) == "Must be at most 2 characters long."


def test_every_property_whose_dependencies_are_missing_is_named() -> None:
    """`dependentRequired` is told once at its place: the sentence names each present property missing some of its
    dependencies, and only the missing ones (the owner's ruling)."""
    schema = {"dependentRequired": {"a": ["x"], "b": ["y", "v", "z"], "c": ["w"], "d": ["v"]}}
    told = found(schema, {"a": SECRET, "b": 2, "d": 3, "v": 4})
    assert [explain(p) for p in told] == ["Needs `x` beside `a`; `y`, `z` beside `b`."]


def test_a_keyword_without_words_of_its_own_still_says_nothing_of_the_value() -> None:
    [p] = found({"maxContains": 1, "contains": {}}, [SECRET, SECRET])
    assert SECRET not in explain(p) and explain(p) == "Doesn't satisfy its schema's `maxContains`."


@pytest.mark.parametrize(
    ("schema", "instance", "said"),
    [
        ({"required": ["a", "b"]}, {}, [((), "Needs `a`, `b`.")]),
        (
            {"dependentRequired": {"user": ["password", "otp"]}}, {"user": SECRET},
            [((), "Needs `password`, `otp` beside `user`.")],
        ),
        (
            {"propertyNames": {"maxLength": 2}}, {SECRET: 1, SECRET + "x": 2},
            [((), "Has a property whose name its schema doesn't allow.")],
        ),
        (
            {"properties": {"x": {"required": ["a", "b"]}, "y": {"required": ["a", "b"]}}}, {"x": {}, "y": {}},
            [(("x",), "Needs `a`, `b`."), (("y",), "Needs `a`, `b`.")],
        ),
    ],
)  # fmt: skip
def test_a_problem_jsonschema_reports_per_property_is_said_once_per_place(
    schema: Any, instance: Any, said: list[tuple[tuple[Any, ...], str]]
) -> None:
    # jsonschema reports these keywords once per property they find wanting; the sentence covers the keyword, so
    # each would read the same as the last.
    assert len(list(Draft202012Validator(schema).iter_errors(instance))) > len(said)
    assert problems(schema, instance, Budget(10_000)) == said


def test_jsonschemas_own_words_quote_the_value() -> None:
    # The regression these guard: what `config.invalid` said before M25.
    assert SECRET in next(Draft202012Validator({"maxLength": 1}).iter_errors(SECRET)).message


# ---- as before, and what it costs


def test_the_sentences_and_their_order_are_those_said_of_the_librarys_errors() -> None:
    made = Generated(20261226)
    compared, sentences = 0, set()
    for _ in range(6_000):
        schema, value = made.pair()
        if unread(schema):
            continue
        try:
            before = said_by_the_library(schema, value)
        except OverflowError:  # the library's `multipleOf` can't divide a number past a float's range
            continue
        said = problems(schema, value, Budget(1_000_000))
        assert said == before, (schema, value)
        compared += bool(said)
        sentences |= {message.split("`")[0] for _, message in said}
    assert compared > 1_000 and len(sentences) > 20


def test_places_are_told_in_the_order_of_their_paths_text() -> None:
    r = random.Random(7)  # noqa: S311  # test data
    names = ["", "a", "ab", "a'", 'a"', "a'\"", "a, 'b", "'", "\\", "é", "1", "10", "]", "a']", "\n"]

    def value(depth: int) -> Any:
        kind = r.random() if depth else 1
        if kind < 0.4:
            return {name: value(depth - 1) for name in r.sample(names, r.randint(0, 4))}
        return [value(depth - 1) for _ in range(r.choice([0, 2, 12]))] if kind < 0.6 else 1

    every = {"type": "string", "additionalProperties": {"$ref": "#/$defs/t"}, "items": {"$ref": "#/$defs/t"}}
    several = 0
    for _ in range(500):
        paths = [path for path, _ in problems({**every, "$defs": {"t": every}}, value(3), Budget(1_000_000))]
        assert paths == sorted(paths, key=lambda path: str(list(path)))
        several += len(paths) > 10
    assert several > 50


def test_ordering_the_places_writes_no_text_for_each() -> None:
    name = "k" * 1_000_000
    schema = {"additionalProperties": {"items": {"type": "string"}}}
    value, budget = {name: [1] * 100}, Budget(100_000_000)
    tracemalloc.start()
    try:
        assert len(problems(schema, value, budget)) == 100
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 10_000_000


def test_leaving_out_computed_places_is_paid_for() -> None:
    def spent(depths: int) -> int:
        budget = Budget(1_000_000)
        computed = [("x",) * n for n in range(1, depths + 1)]
        assert len(problems({"items": {"type": "string"}}, [1] * 500, budget, computed=computed)) == 100
        return 1_000_000 - budget.left

    assert spent(60) - spent(1) == 500 * 59


@pytest.mark.parametrize("keyword", ["required", "dependentRequired"])
def test_every_name_read_to_say_a_problem_is_paid_for(keyword: str) -> None:
    needed = ["gone", *["a"] * 200_000]
    schema = {"items": {keyword: needed if keyword == "required" else {"a": needed}}}
    with pytest.raises(TooCostly):
        problems(schema, [{"a": 1}] * 100, Budget(1_000_000))
