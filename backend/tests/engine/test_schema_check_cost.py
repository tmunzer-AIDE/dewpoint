# SPDX-License-Identifier: Apache-2.0
"""What the check costs: every shape found to be costly stops within its budget, ordinary inputs use at most half of
theirs, and the work done stays in proportion to the steps spent. Steps are counted, never time."""

import json
import os
import subprocess
import sys
import tracemalloc
from collections.abc import Callable
from typing import Any

import pytest

from dewpoint.engine.schema_check import (
    INPUT_STEPS,
    MAX_INPUT_STEPS,
    STEPS_PER_VALUE,
    Budget,
    TooCostly,
    _Check,
    errors,
    fits,
    input_budget,
    values_in,
)
from tests.engine.test_schema_check_agrees import Generated

AMPLE = 1_000_000_000
VALIDATION_STEPS = 1_000_000  # one validation of a draft


def steps(schema: Any, value: Any) -> int:
    budget = Budget(AMPLE)
    list(errors(schema, value, budget))
    return AMPLE - budget.left


def chain(leaf: Any, links: int) -> dict[str, Any]:
    """Definitions that each refer to the next, d0 first, the last `leaf`."""
    return {**{f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(links)}, f"d{links}": leaf}


def doubled(leaf: Any, levels: int) -> dict[str, Any]:
    """`leaf` applied 2**levels times to the same value, by definitions that each apply the next one twice."""
    defs = {f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}] * 2} for i in range(levels)}
    return {"$ref": "#/$defs/d0", "$defs": {**defs, f"d{levels}": leaf}}


def deep(levels: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(levels):
        value = {"x": value}
    return value


TWICE = {
    "$ref": "#/$defs/A",
    "$defs": {"A": {"allOf": [{"properties": {"x": {"$ref": "#/$defs/A"}}}] * 2}},
}
D0 = {"$ref": "#/$defs/d0"}
DIGITS = 10**4299  # as many digits as a request's number can have
NAMES_1000 = {"required": [f"r{i}" for i in range(1000)]}
LONG = "k" * 200_000
ROWS = [[i] for i in range(4_000)]

COSTLY: dict[str, tuple[Any, Any]] = {
    "a type applied twice to the same data": (TWICE, deep(30)),
    "nested allOf": (doubled({"items": {}}, 10), [1] * 1000),
    "a thousand branches for each of a thousand items": ({"allOf": [{"items": {}}] * 1000}, [1] * 1000),
    "thousands of branches for each of thousands of items": ({"items": {"anyOf": [*[False] * 3000, True]}}, [1] * 3000),
    "a 4,300-digit number under `not`, over and over": (doubled({"items": {"not": {"const": DIGITS}}}, 9),
     [DIGITS + 1] * 8),
    "4,300-digit numbers divided": (doubled({"items": {"multipleOf": 10**2000}}, 9), [DIGITS] * 8),
    "60 references for each of 68,000 objects": ({"items": {"anyOf": [D0, True]}, "$defs": chain(NAMES_1000, 60)},
     [{}] * 68_000),
    "a large const for each of 500 branches": ({"allOf": [{"const": ROWS}] * 500}, ROWS),
    "a const of empty objects for each of 700 branches": ({"allOf": [{"const": [{}] * 10_000}] * 700}, [{}] * 10_000),
    "a long name looked for by each of 500 branches": ({"allOf": [{"properties": {LONG: {}}}] * 500}, {LONG: 1}),
    "a long name refused by each of 500 branches": ({"allOf": [{"not": {"additionalProperties": False}}] * 500},
     {LONG: 1}),
    "a long text compared by each of 500 branches": ({"allOf": [{"const": LONG}] * 500}, "".join([LONG[:-1], "k"])),
    "unique lists alike but at their end": (doubled({"uniqueItems": True}, 10),
     [[[0]] * 200 + [i] for i in range(100)]),
    "long unique texts": (doubled({"uniqueItems": True}, 9), [LONG[:50_000] + str(i) for i in range(20)]),
    "a long text searched by each of 500 branches": ({"allOf": [{"pattern": "k$"}] * 500}, LONG),
    "missing names asked for by each of 500 branches": ({"allOf": [{"not": {"not": True}, **NAMES_1000}] * 500},
     dict.fromkeys(NAMES_1000["required"], 1)),
}  # fmt: skip


@pytest.mark.parametrize("name", COSTLY)
def test_a_costly_shape_runs_out_of_its_budget(name: str) -> None:
    schema, value = COSTLY[name]
    with pytest.raises(TooCostly):
        fits(schema, value, input_budget(value))
    with pytest.raises(TooCostly):
        fits(schema, value, Budget(min(VALIDATION_STEPS, input_budget(value).left)))


CHEAP: dict[str, tuple[Any, Any, int]] = {
    "a megabyte of text under a choice of 100 `false`": ({"anyOf": [False] * 100}, "x" * 1_000_000, 110),
    "a 4,300-digit number under `not`": ({"not": {}}, DIGITS, 10),
    "1,000 names missing from an object under 60 references": ({**D0, "$defs": chain(NAMES_1000, 60)}, {}, 1200),
    "10,000 unique objects": ({"uniqueItems": True}, [{"a": i} for i in range(10_000)], 40_000),
    "a megabyte of text among 200 short ones": ({"enum": [f"v{i}" for i in range(200)]}, "x" * 1_000_000, 210),
    "an enum of 9,000 for each of 68,000 numbers": (
        {"items": {"enum": list(range(1000, 10_000))}},
        [9999] * 68_000,
        9_002 + 3 * 68_000,
    ),
    "an enum of 3,000 objects for each of 1,000": (
        {"items": {"enum": [{"a": i} for i in range(3000)]}},
        [{"a": 2999}] * 1000,
        3 * 3000 + 2 + 5 * 1000,
    ),
}


@pytest.mark.parametrize("name", CHEAP)
def test_a_shape_that_cost_the_library_much_costs_little(name: str) -> None:
    schema, value, most = CHEAP[name]
    assert steps(schema, value) <= most


def test_an_enum_is_keyed_once_in_a_check(monkeypatch: pytest.MonkeyPatch) -> None:
    keyed: list[Any] = []
    key = _Check.key

    def noted(check: _Check, value: Any) -> Any:
        keyed.append(value)
        return key(check, value)

    monkeypatch.setattr(_Check, "key", noted)
    names = [f"v{i}" for i in range(200)]
    schema, value = {"items": {"enum": names}}, [f"v{i % 200}" for i in range(10_000)]
    # The list and `items`; each value: the schema applied, `enum`, its key; the entries' keys.
    assert steps(schema, value) == 2 + 10_000 * 3 + 200
    assert len(keyed) == 10_000 + 200
    assert steps(schema, value) == 2 + 10_000 * 3 + 200  # nothing stays from one check to the next
    assert len(keyed) == 2 * (10_000 + 200)


def test_a_huge_enum_is_paid_for() -> None:
    schema = {"enum": list(range(200_000))}
    assert steps(schema, 0) == 200_000 + 3
    with pytest.raises(TooCostly):
        fits(schema, 0, input_budget(0))
    # the schema, `enum` and the problem told; the entry: its list, text, object and number
    assert steps({"enum": [["x" * 6400, {"a": 1}]]}, 0) == 3 + 2 + 101 + 2 + 1


def test_a_value_unlike_every_entry_is_not_read() -> None:
    """No entry has its kind and length, so it costs the schema, `enum` and the problem told, beside the entries."""
    schema = {"enum": [1, "ab", [1, 2], {"a": 1}]}
    entries = 1 + 1 + 4 + 3
    for value in ("x" * 1_000_000, [0] * 1000, dict.fromkeys(map(str, range(1000))), None, True):
        assert steps(schema, value) == 3 + entries
    assert steps(schema, "xy") == 4 + entries


def test_each_type_tried_is_paid_for() -> None:
    names = ["null", "boolean", "object", "array", "integer", "string", "number"]
    assert steps({"type": names}, 1.5) == 2 + 7
    assert steps({"type": names}, None) == 2 + 1
    assert steps({"type": "number"}, 1.5) == 2


def test_a_whole_float_weighs_what_the_whole_number_does() -> None:
    """It is keyed as that number, so 1e308 takes 1,024 bits: 16 steps more than 1.5."""
    for schema in ({"uniqueItems": True}, {"const": [0]}, {"enum": [[0]]}):
        small = steps(schema, [1.5])
        for large in (1e308, -1e308, int(1e308)):
            assert steps(schema, [large]) == small + 16, schema
        assert steps(schema, [2.0**63]) == small + 1
        assert steps(schema, [2.0**62]) == steps(schema, [1e-300]) == small


def test_an_exact_division_is_paid_for_by_its_size() -> None:
    assert steps({"multipleOf": 0.5}, 1.5) == 2
    assert steps({"multipleOf": 2.0**-1074}, 1.7e308) == 2 + 1024 // 64 + (1024 + 1 + 1 + 1075) // 64
    assert steps({"multipleOf": 0.5}, 2**1100) == 2 + 1101 // 64 + (1101 + 1 + 1 + 2) // 64


def test_numbers_cannot_be_chosen_to_collide() -> None:
    """Python gives these one hash, and a set of them would compare every two."""
    alike = [i * (2**61 - 1) for i in range(1, 1000)]
    assert len({hash(n) for n in alike}) == 1
    for wrapped in (lambda n: n, lambda n: [n], lambda n: {"a": [n]}):
        check = _Check(True, Budget(AMPLE), 1, branches=False)
        assert len({hash(check.key(wrapped(n))) for n in alike}) == len(alike)


VARIANTS = [
    {"type": "object", "properties": {"kind": {"const": f"k{i}"}, "a": {"type": "string"}}, "required": ["kind"]}
    for i in range(20)
]


def csv(rows: int, column: dict[str, Any], cell: Callable[[int], str]) -> tuple[Any, Any]:
    row = {
        "type": "object",
        "properties": {f"c{i}": column for i in range(87)},
        "required": [f"c{i}" for i in range(87)],
    }
    return {"type": "array", "items": row}, [{f"c{i}": cell(i + r) for i in range(87)} for r in range(rows)]


def variants(kind: Callable[[int], str]) -> tuple[Any, Any]:
    return {"items": {"oneOf": VARIANTS}}, [{"kind": kind(i), "a": "x"} for i in range(5000)]


DEVICE = {
    "type": "object",
    "properties": {
        "id": {"type": "integer", "minimum": 0},
        "name": {"type": "string", "minLength": 1, "maxLength": 200},
        "tags": {"type": "array", "items": {"enum": ["a", "b", "c"]}},
        "port": {
            "type": "object",
            "properties": {"vlan": {"type": "integer", "minimum": 1, "maximum": 4094}, "on": {"type": "boolean"}},
            "additionalProperties": False,
        },
    },
    "required": ["id", "name"],
    "additionalProperties": False,
}

# Measured, the budget being INPUT_STEPS + STEPS_PER_VALUE for each value, before and after the cap:
#
#   input                                           values       steps   of the budget   of the capped one
#   a CSV of 10,000 rows by 87 texts               880,001   3,520,003         5.0%               32.0%
#   the same, each an enum of 200                  880,001   5,260,203         7.5%               47.8%
#   5,000 rows against 20 variants                  15,001     635,002        48.8%               48.8%
#   a text of 1 MB                                       2           9         0.0%                0.0%
#   150,000 numbers                                150,001     450,003         3.7%                4.1%
#   10,000 rows of 10 columns that may be null     110,001     720,002         8.1%                8.1%
#   5,000 devices                                   45,001     225,006         6.1%                6.1%
#   5,000 rows of 2 values of the 500 declared      15,001      45,002         3.5%                3.5%
#   a form of 50 fields                                 51         355         0.3%                0.3%
#
# The third sets STEPS_PER_VALUE, the second MAX_INPUT_STEPS.
ORDINARY: dict[str, Callable[[], tuple[Any, Any]]] = {
    "a CSV of 10,000 rows by 87 texts": lambda: csv(10_000, {"type": "string"}, lambda i: "abcd"),
    "the same, each an enum of 200": lambda: csv(
        10_000, {"type": "string", "enum": [f"v{i}" for i in range(200)]}, lambda i: f"v{i % 200}"
    ),
    "5,000 rows against 20 variants": lambda: variants(lambda i: f"k{i % 20}"),
    "a text of 1 MB": lambda: (
        {"type": "object", "properties": {"t": {"type": "string", "minLength": 1}}, "required": ["t"]},
        {"t": "x" * 1_000_000},
    ),
    "150,000 numbers": lambda: ({"type": "array", "items": {"type": "number", "minimum": 0}}, list(range(150_000))),
    "10,000 rows of 10 columns that may be null": lambda: (
        {"items": {"additionalProperties": {"anyOf": [{"type": "null"}, {"type": "string"}]}}},
        [{f"c{i}": "x" for i in range(10)}] * 10_000,
    ),
    "5,000 devices": lambda: (
        {"type": "array", "items": DEVICE},
        [{"id": i, "name": f"ap {i}", "tags": ["a", "b"], "port": {"vlan": 1, "on": True}} for i in range(5000)],
    ),
    "5,000 rows of 2 values of the 500 declared": lambda: (
        {"items": {"type": "object", "properties": {f"p{i}": {"type": "integer"} for i in range(500)}}},
        [{f"p{i % 500}": 1, f"p{(i + 7) % 500}": 2} for i in range(5000)],
    ),
    "a form of 50 fields": lambda: (
        {
            "type": "object",
            "properties": {f"f{i}": {"type": "string", "enum": ["a", "b"]} for i in range(50)},
            "required": ["f0"],
        },
        {f"f{i}": "a" for i in range(50)},
    ),
}


@pytest.mark.parametrize("name", ORDINARY)
def test_an_ordinary_input_uses_at_most_half_its_budget(name: str) -> None:
    schema, value = ORDINARY[name]()
    budget = Budget(AMPLE)
    assert fits(schema, value, budget)
    spent = AMPLE - budget.left
    assert spent <= input_budget(value).left // 2
    assert spent <= (INPUT_STEPS + STEPS_PER_VALUE * values_in(value)) // 2
    assert spent <= MAX_INPUT_STEPS // 2


def calls(work: Callable[[], object]) -> int:
    """How many times `work` enters or resumes a Python function."""
    count = 0

    def seen(_: Any, event: str, __: Any) -> None:
        nonlocal count
        count += event == "call"

    before = sys.getprofile()
    sys.setprofile(seen)
    try:
        work()
    finally:
        sys.setprofile(before)
    return count


CALLS_PER_STEP = 8  # twice the most seen (3.8)


@pytest.mark.parametrize("branches", [False, True])
def test_no_work_goes_unpaid(branches: bool) -> None:
    made = Generated(7)
    for schema, value in [*(made.pair() for _ in range(1_000)), WIDE_KEYWORDS]:
        budget = Budget(AMPLE)
        entered = calls(lambda s=schema, v=value, b=budget: list(errors(s, v, b, branches=branches)))  # type: ignore[misc]
        assert entered <= CALLS_PER_STEP * (AMPLE - budget.left) + 50, (schema, value)


WIDE_KEYWORDS: tuple[Any, Any] = (
    {"allOf": [{"title": "t", **{f"x-{i}": i for i in range(500)}, "$defs": {}, "enum": [[i] for i in range(500)],
     **NAMES_1000,
                "dependentRequired": {f"k{i}": ["k0"] for i in range(500)}, "maxProperties": 3}] * 5},
    {f"k{i}": i for i in range(500)},
)  # fmt: skip


def peak(work: Callable[[], object]) -> int:
    """The most memory `work` holds at once, in bytes."""
    tracemalloc.start()
    try:
        work()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("keyword", ["const", "enum", "uniqueItems"])
def test_nothing_is_built_before_it_is_paid_for(keyword: str) -> None:
    value = [0] * 500_000
    schema = {"const": {"const": [1] * 500_000}, "enum": {"enum": [value]}, "uniqueItems": {"uniqueItems": True}}

    def run() -> None:
        with pytest.raises(TooCostly):
            fits(schema[keyword], [value] if keyword == "uniqueItems" else value, Budget(10))

    assert peak(run) < 1_000_000


def test_a_value_unlike_every_entry_takes_no_memory() -> None:
    value: list[Any] = [{} for _ in range(333_333)]  # 1 MB as JSON
    assert peak(lambda: fits({"not": {"enum": [1]}}, value, input_budget(value))) < 8_000_000


def test_a_long_text_is_never_copied() -> None:
    text = "x" * 1_000_000
    schema = {"properties": {"t": {"anyOf": [False] * 100}}}
    for branches in (False, True):
        tracemalloc.start()
        try:
            (problem,) = errors(schema, {"t": text}, input_budget({"t": text}), branches=branches)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert problem.instance is text
        assert peak < 8_000_000


SPEND = """
import json, sys
from dewpoint.engine.schema_check import Budget, errors
for schema, value in json.load(sys.stdin):
    budget = Budget(10**9)
    told = [(p.path, p.keyword) for p in errors(schema, value, budget, branches=True)]
    print(10**9 - budget.left, told)
"""


def test_the_same_check_spends_the_same_steps_in_any_process() -> None:
    made = Generated(11)
    pairs = json.dumps([*(made.pair() for _ in range(300)), WIDE_KEYWORDS])
    said = [
        subprocess.run(
            [sys.executable, "-c", SPEND],
            input=pairs, capture_output=True, text=True, check=True, env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout
        for seed in ("1", "2")
    ]  # fmt: skip
    assert said[0] == said[1]
    assert len(said[0].splitlines()) == 301
