# SPDX-License-Identifier: Apache-2.0
"""A run's input refused at admission, or a sub-flow's at its crossing (engine 2b spec §3.5): each place it breaks and
the rule, never what's there. A place the data supplied, a map's key, shows as `*`: the key can be a secret."""

import json
import math
import threading
import tracemalloc
from typing import Any

import pytest

from dewpoint.apps.inputs import (
    MAX_MARKS_TEXT,
    NOT_FINITE,
    NOT_INT64,
    SCHEMA_NOT_READ,
    TOO_COSTLY_TO_CHECK,
    TOO_DEEP,
    TOO_DEEP_TO_CHECK,
    InputRefusedError,
    checked,
    holds_non_finite,
    holds_past_int64,
    nests_too_deep,
    reasons,
)
from dewpoint.core.ingress.parsing import MalformedError, parse
from dewpoint.engine import sensitive
from dewpoint.engine.graph.csv import trigger_schema
from dewpoint.engine.graph.model import MAX_DEPTH
from dewpoint.engine.schema_check import Budget, errors, input_budget

KEY = "".join(["canary", "-map-", "key"])  # a key the data supplied
CREDS = {
    "type": "object",
    "properties": {"creds": {"type": "object", "x-sensitive": True, "additionalProperties": {"type": "integer"}}},
    "required": ["creds"],
    "additionalProperties": False,
}
ROWS = {"type": "object", "properties": {"rows": {"type": "array", "items": {"type": "integer"}}}, "required": ["rows"]}
WHY = "The run's input doesn't match the workflow's input schema at {}: it breaks `{}`."


def test_a_refusal_names_a_map_key_as_a_star_never_the_key() -> None:
    assert reasons(CREDS, {"creds": {KEY: "not an integer"}}) == [WHY.format("creds.*", "type")]


def test_a_refusal_names_declared_properties_positions_and_the_root() -> None:
    assert reasons(ROWS, {"rows": [1, "x"]}) == [WHY.format("rows.1", "type")]
    assert reasons(ROWS, []) == [WHY.format("its root", "type")]
    assert reasons(CREDS, {"creds": {}, KEY: 1}) == [WHY.format("its root", "additionalProperties")]


def test_a_rule_broken_at_one_place_is_told_once() -> None:
    """jsonschema reports `required` once per missing property, `dependentRequired` once per missing dependency and a
    `propertyNames` rule once per name it refuses, and map keys breaking one rule show as one `*`: each place and rule
    is told once, so repeats never take the place of another reason."""
    schema = {
        "type": "object",
        "properties": {
            "rows": {"type": "array"},
            "creds": {"type": "object", "additionalProperties": {"type": "integer"}},
        },
        "required": ["a", "b"],
        "dependentRequired": {"rows": ["x", "y"]},
        "propertyNames": {"maxLength": 5},
    }
    value = {"rows": 1, "creds": {KEY: "x", f"{KEY}-2": "y"}, KEY: 0, f"{KEY}-2": 0}  # 9 errors, 5 places and rules
    assert reasons(schema, value) == [
        WHY.format("its root", "dependentRequired"),
        WHY.format("its root", "maxLength"),
        WHY.format("its root", "required"),
        WHY.format("creds.*", "type"),
        WHY.format("rows", "type"),
    ]


# Issue #88's schema: an object whose `n` is one of itself, without end.
RECURSIVE = {"type": "object", "properties": {"n": {"$ref": "#/$defs/n"}},
             "$defs": {"n": {"type": "object", "properties": {"n": {"$ref": "#/$defs/n"}}}}}  # fmt: skip


def objects(levels: int) -> dict[str, Any]:
    """`levels` objects, each the `n` of the one before: the root the first level."""
    value: dict[str, Any] = {}
    for _ in range(levels - 1):
        value = {"n": value}
    return value


def arrays(levels: int) -> Any:
    value: Any = []
    for _ in range(levels - 1):
        value = [value]
    return value


def test_the_limit_is_the_engines_for_a_document() -> None:
    assert MAX_DEPTH == 64


@pytest.mark.parametrize("build", [objects, arrays])
def test_an_input_nests_at_most_64_levels(build: Any) -> None:
    assert not nests_too_deep(build(63)) and not nests_too_deep(build(64))
    assert nests_too_deep(build(65))
    assert not nests_too_deep({"n": build(63)}) and nests_too_deep({"n": build(64)})


def test_scalars_are_no_level() -> None:
    """Objects and arrays nest; a string, a number, true, false or null at the 65th place doesn't add a level."""
    value: Any = "leaf"
    for _ in range(64):
        value = {"n": value}
    assert not nests_too_deep(value)


@pytest.mark.parametrize("build", [objects, arrays])
@pytest.mark.parametrize("levels", [63, 64, 65])
def test_the_count_is_the_webhook_parsers(build: Any, levels: int) -> None:
    """An event the ingress parser accepts is an input admission accepts: the same levels, counted the same way."""
    value = build(levels)
    try:
        parse(json.dumps(value).encode())
        parsed = True
    except MalformedError:
        parsed = False
    assert parsed is not nests_too_deep(value)


def test_any_depth_is_counted_without_error() -> None:
    assert nests_too_deep(objects(100_000))


def test_an_input_past_the_limit_is_refused_before_its_schema_is_read() -> None:
    """Under issue #88's recursive schema, 300 levels raised RecursionError: refused with the fixed reason instead."""
    with pytest.raises(InputRefusedError) as raised:
        checked(RECURSIVE, objects(300))
    assert raised.value.reasons == [TOO_DEEP] and raised.value.reason == "input_invalid"
    with pytest.raises(InputRefusedError) as raised:
        checked({"type": "object"}, objects(65))  # a permissive schema: refused all the same
    assert raised.value.reasons == [TOO_DEEP]
    assert TOO_DEEP == "The run's input nests deeper than 64 levels."


def test_reasons_never_raises_recursion_error() -> None:
    """A schema that spends many frames a level could still reach the recursion limit within 64 levels: told, not
    raised (defence in depth: every entry checks the depth first)."""
    assert reasons(RECURSIVE, objects(300)) == [TOO_DEEP_TO_CHECK]
    assert TOO_DEEP_TO_CHECK == "The run's input is nested too deeply to check against the workflow's input schema."


def test_the_recursive_schema_validates_at_the_limit_in_the_main_thread_and_a_worker_thread() -> None:
    assert reasons(RECURSIVE, objects(MAX_DEPTH)) == []
    found: list[Any] = []
    worker = threading.Thread(target=lambda: found.append(reasons(RECURSIVE, objects(MAX_DEPTH))))
    worker.start()
    worker.join()
    assert found == [[]]


def test_at_a_crossing_a_handle_is_a_leaf() -> None:
    """The review's L1: a value 64 levels deep whose deepest leaf a parent's step claimed holds the handle object at
    level 65; resolved, it's 64. At the crossing a handle counts as the leaf it stands for (the bounded resolver counts
    what it expands to); anywhere else an input holds no handle (the marker is refused), and it counts as an object."""
    from dewpoint.engine.handles import ClaimRef

    value: Any = ClaimRef("00000000-0000-0000-0000-000000000007").to_json()
    for _ in range(64):
        value = {"n": value}
    assert nests_too_deep(value) and not nests_too_deep(value, handles=True)
    assert nests_too_deep({"n": value}, handles=True)  # 65 levels without the handle


@pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf])
def test_nan_and_the_infinities_are_found_wherever_they_are(number: float) -> None:
    """Python's JSON parser, and so a request's body, accepts NaN, the infinities and a number past a float's range,
    which the idempotency digest, the claims and Postgres JSONB can't hold."""
    assert holds_non_finite(number)
    assert holds_non_finite({"a": [1, {"b": number}]})
    deep: Any = number
    for _ in range(100_000):  # any depth, without error
        deep = {"n": [deep]}
    assert holds_non_finite(deep)


def test_what_pythons_json_parser_reads_as_not_finite_is_found() -> None:
    for text in ("NaN", "Infinity", "-Infinity", "1e400", "-1e400"):
        assert holds_non_finite(json.loads(f'{{"a": [{text}]}}')), text


def test_finite_numbers_and_other_values_hold_none() -> None:
    """An integer past a float's range is finite, and JSON holds it; a string naming NaN is a string."""
    value = {"NaN": [0, -0.0, 1.5, 1e308, -(10**400), True, None, "NaN", "Infinity"], "inf": {}}
    assert not holds_non_finite(value)
    assert not holds_non_finite(objects(100_000))
    assert NOT_FINITE == "The run's input holds a number that isn't finite: NaN and infinity aren't valid JSON."


def picky(variants: int) -> dict[str, Any]:
    """An input schema whose rows each match one of `variants` forms."""
    forms = [{"type": "object", "properties": {"kind": {"const": f"k{i}"}}, "required": ["kind"]}
             for i in range(variants)]  # fmt: skip
    return {"type": "object", "properties": {"list": {"type": "array", "items": {"oneOf": forms}}}}


COSTLY = {"list": [{"kind": "k59"}] * 3_000}  # with `picky(60)`: over a million steps, and given about half


def test_an_input_too_costly_to_check_is_refused_with_its_reason() -> None:
    assert reasons(picky(60), COSTLY) == [TOO_COSTLY_TO_CHECK]
    assert reasons(picky(60), {"list": COSTLY["list"][:10]}) == []  # the same schema, an ordinary input
    with pytest.raises(InputRefusedError) as raised:
        checked(picky(60), COSTLY)
    assert raised.value.reasons == [TOO_COSTLY_TO_CHECK] and raised.value.reason == "input_invalid"
    assert TOO_COSTLY_TO_CHECK == ("The run's input takes too much work to check against the workflow's input schema.")


def test_a_costly_input_with_a_problem_found_is_refused_too() -> None:
    assert reasons(picky(60), {"list": [1, *COSTLY["list"]]}) == [TOO_COSTLY_TO_CHECK]


def test_the_largest_csv_is_checked_within_half_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """10,000 rows, the platform's cap, of as many short columns as 5 MB holds."""
    budgets: list[tuple[int, Budget]] = []

    def given(value: Any) -> Budget:
        budget = input_budget(value)
        budgets.append((budget.left, budget))
        return budget

    monkeypatch.setattr("dewpoint.apps.inputs.input_budget", given)
    columns = [{"name": f"c{i}", "header": f"C{i}", "type": "string", "required": True} for i in range(87)]
    rows = [{f"c{i}": "abcd" for i in range(87)} for _ in range(10_000)]
    schema = trigger_schema({"csv": {"columns": columns}})
    assert reasons(schema, {"rows": rows, "row_count": len(rows)}) == []
    [(steps, budget)] = budgets
    assert steps - budget.left <= steps // 2


def test_a_place_no_value_may_stand_reads_as_before() -> None:
    """The rule of a `false` schema has no name: the sentence says `None`, as it always has."""
    schema = {"type": "object", "properties": {"old": False, "pair": {"prefixItems": [{}, False]}}}
    assert reasons(schema, {"old": 1, "pair": [1, 2]}) == [WHY.format("its root", "None"), WHY.format("pair", "None")]


def test_an_input_schema_the_check_doesnt_read_refuses_the_input() -> None:
    """Publishing refuses such a schema: a version holding one all the same never lets an input through unchecked."""
    for schema in ({"patternProperties": {"^a": False}}, {"$ref": "#/$defs/gone"}, {"type": "text"}):
        assert reasons(schema, {"a": 1}) == [SCHEMA_NOT_READ], schema
    assert SCHEMA_NOT_READ == "The workflow's input schema can't be read; publish the workflow again."


def test_a_whole_number_past_64_bits_is_refused_wherever_it_is() -> None:
    """A workflow's expressions hold 64-bit whole numbers. `against_schema` False (a step's seeds) refuses it too."""
    for number in (2**63, -(2**63) - 1, 10**400):
        for value in ({"n": number}, {"a": [1, {"b": number}]}):
            for against in (True, False):
                with pytest.raises(InputRefusedError) as raised:
                    checked({"type": "object"}, value, against_schema=against)
                assert raised.value.reasons == [NOT_INT64] and raised.value.reason == "input_invalid"
    assert NOT_INT64 == "The run's input holds a whole number outside the range a workflow can use."


def test_a_whole_number_of_64_bits_a_boolean_and_a_float_are_taken() -> None:
    value = {"n": [2**63 - 1, -(2**63), 0, True, False, 1e30, -1.5, None, str(2**63)], str(2**63): {}}
    split, _, _ = checked({"type": "object"}, value)
    assert split.envelope == value


def test_the_whole_numbers_are_read_before_the_schema() -> None:
    with pytest.raises(InputRefusedError) as raised:
        checked({"type": "object", "properties": {"n": {"maximum": 5}}}, {"n": 2**63})
    assert raised.value.reasons == [NOT_INT64]


def test_whole_numbers_are_read_at_any_depth() -> None:
    deep: Any = 2**63
    for _ in range(100_000):
        deep = {"n": [deep]}
    assert holds_past_int64(deep) and not holds_past_int64(objects(100_000))


DIALECT = "https://json-schema.org/draft/2020-12/schema"
SITE = {"$schema": DIALECT, "type": "object", "properties": {"id": {"$schema": DIALECT, "type": "integer"}}}
# As an older version may hold it: `$schema` inside. One naming 2020-12 constrains nothing; one naming another dialect
# is left out too, and what it stands in is read as 2020-12.
STORED = {
    "$schema": DIALECT,
    "type": "object",
    "properties": {"site": SITE, "tags": {"items": {"$ref": "#/$defs/tag"}}, "extra": {"unevaluatedProperties": False}},
    "$defs": {"tag": {"$schema": DIALECT, "type": "string"}},
}


def test_a_stored_schema_naming_its_dialect_inside_is_checked_on_its_merits() -> None:
    before = json.dumps(STORED)
    assert reasons(STORED, {"site": {"id": 1}, "tags": ["a"]}) == []
    assert reasons(STORED, {"site": {"id": "x"}, "tags": ["a", 1]}) == [
        WHY.format("site.id", "type"),
        WHY.format("tags.1", "type"),
    ]
    assert json.dumps(STORED) == before


def test_a_stored_schema_with_a_keyword_refused_on_purpose_still_cant_be_read() -> None:
    assert reasons(STORED, {"extra": {}}) == [SCHEMA_NOT_READ]
    draft_07 = {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object"}  # at the root it has a meaning
    assert reasons(draft_07, {}) == [SCHEMA_NOT_READ]


def test_a_stored_schema_nested_too_deep_to_read_refuses_the_input() -> None:
    schema: dict[str, Any] = {}
    for _ in range(5_000):
        schema = {"properties": {"n": schema}}
    assert reasons(schema, {}) == [SCHEMA_NOT_READ]


def test_a_dialect_named_inside_is_read_as_2020_12_whatever_it_is() -> None:
    old = {"properties": {"n": {"$schema": "http://json-schema.org/draft-07/schema#", "exclusiveMinimum": 3}}}
    assert reasons(old, {"n": 4}) == [] and reasons(old, {"n": 3}) == [WHY.format("n", "exclusiveMinimum")]


class Read(dict[str, Any]):
    """A schema that counts how many times one of its kind is looked into."""

    times = 0

    def get(self, key: str, default: Any = None) -> Any:
        Read.times += 1
        return super().get(key, default)


LEVELS = 58


def branching(width: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """A recursive type of `width` branches that ask nothing, and an input holding 100 wrong items at its bottom."""
    link = {
        "allOf": [Read(title="t") for _ in range(width)],
        "properties": {"n": {"$ref": "#/$defs/link"}, "bad": {"items": {"type": "string"}}},
    }
    value: dict[str, Any] = {"bad": [1] * 100}
    for _ in range(LEVELS):
        value = {"n": value}
    return {"properties": {"v": {"$ref": "#/$defs/link"}}, "$defs": {"link": link}}, {"v": value}


def checking(schema: dict[str, Any], value: Any) -> int:
    """The steps the check alone takes."""
    budget = Budget(10_000_000)
    list(errors(schema, value, budget))
    return 10_000_000 - budget.left


def given(monkeypatch: pytest.MonkeyPatch, steps: int) -> Budget:
    budget = Budget(steps)
    monkeypatch.setattr("dewpoint.apps.inputs.input_budget", lambda value: budget)
    return budget


@pytest.mark.parametrize("width", [1_000, 4_000])
def test_a_hundred_problems_are_worded_by_one_walk_of_the_schema(width: int, monkeypatch: pytest.MonkeyPatch) -> None:
    schema, value = branching(width)
    given(monkeypatch, 10_000_000)
    Read.times = 0
    bottom = ".".join(["v", *["n"] * LEVELS, "bad"])
    assert reasons(schema, value) == [WHY.format(f"{bottom}.{i}", "type") for i in (0, 1, 10, 11, 12)]
    assert Read.times <= 20 * width * (LEVELS + 2)  # a branch is looked into a few times a visit; not a hundred walks


@pytest.mark.parametrize("width", [1_000, 4_000])
def test_wording_past_the_budget_is_too_costly(width: int, monkeypatch: pytest.MonkeyPatch) -> None:
    schema, value = branching(width)
    given(monkeypatch, checking(schema, value) + width)  # the check fits, and a level or so of the wording
    Read.times = 0
    assert reasons(schema, value) == [TOO_COSTLY_TO_CHECK]
    assert Read.times <= 20 * width * 3


def test_wording_an_ordinary_refusal_spends_a_handful_of_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = {"type": "object", "properties": {f"f{i}": {"type": "string", "maxLength": 3} for i in range(50)}}
    value: dict[str, Any] = {f"f{i}": "abc" for i in range(50)} | {
        "f1": 1,
        "f2": "long",
        "f3": 3,
        "f4": 4,
        "f5": "long",
    }
    before = 1_000_000
    budget = given(monkeypatch, before)
    assert reasons(schema, value) == [
        WHY.format("f1", "type"),
        WHY.format("f2", "maxLength"),
        WHY.format("f3", "type"),
        WHY.format("f4", "type"),
        WHY.format("f5", "maxLength"),
    ]
    assert 0 < before - budget.left - checking(schema, value) <= 20


def long_named(length: int, levels: int, wrong: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """A recursive type whose property has a name of `length` characters, and `wrong` wrong items `levels` below it."""
    name = "k" * length
    link = {"properties": {name: {"$ref": "#/$defs/link"}, "bad": {"items": {"type": "string"}}}}
    value: dict[str, Any] = {"bad": [1] * wrong}
    for _ in range(levels):
        value = {name: value}
    return {"$ref": "#/$defs/link", "$defs": {"link": link}}, value


LONG = WHY.format("k" * 299 + "…", "type")


@pytest.mark.parametrize(
    ("wrong", "expected"),
    [(100, [TOO_COSTLY_TO_CHECK]), (3, [LONG])],  # the places' text is paid for; three are within the budget, and cut
)
def test_long_places_are_paid_for_and_cut(wrong: int, expected: list[str]) -> None:
    schema, value = long_named(15_000, 62, wrong)
    tracemalloc.start()
    try:
        told = reasons(schema, value)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert [len(r) for r in told] == [len(r) for r in expected] and told == expected
    assert peak < 10_000_000


def test_a_place_is_cut_past_300_characters_and_told_once() -> None:
    fits, over = "a" * 300, "b" * 301
    schema = {"properties": {name: {"type": "string"} for name in (fits, over, over + "c")}}
    assert reasons(schema, {fits: 1, over: 1, over + "c": 1}) == [
        WHY.format(fits, "type"),
        WHY.format("b" * 299 + "…", "type"),
    ]


def test_a_places_text_is_paid_for_by_its_length(monkeypatch: pytest.MonkeyPatch) -> None:
    spent = []
    for length in (1, 64_000):
        schema, value = long_named(length, 1, 1)
        budget = given(monkeypatch, 1_000_000)
        reasons(schema, value)
        spent.append(1_000_000 - budget.left - checking(schema, value))
    assert 1_000 <= spent[1] - spent[0] <= 1_001


# ---- finding the sensitive values, within the same budget ------------------------------------------------------------


def hard_to_look_through(width: int = 8_890, names: int = 46, others: int = 1_000) -> dict[str, Any]:
    """A schema within every limit, against which any value is fast to check. The values of its first names fill what
    a reader of marks remembers, and each value after them is read against all `width` schemas again."""
    declared = {f"f{i}": {} for i in range(names)} | {f"s{i}": {} for i in range(others)}
    return {
        "type": "object",
        "properties": {**declared, "zz": {"x-sensitive": True}, "list": {}},
        "allOf": [{"additionalProperties": {"$ref": "#/$defs/T"}}],
        "$defs": {"T": {"anyOf": [{} for _ in range(width)], "items": {"$ref": "#/$defs/T"}}},
    }


def looked_through(size: int = 100, names: int = 46, others: int = 1_000) -> dict[str, Any]:
    """An input for it, of 9 KB."""
    return {f"f{i}": [] for i in range(names)} | {f"s{i}": 1 for i in range(others)} | {"list": [1] * size}


def visits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many schemas the readers of marks followed, kept up to date."""
    count, followed = [0], sensitive._same_value

    def counted(schema: Any, root: Any) -> Any:
        count[0] += 1
        return followed(schema, root)

    monkeypatch.setattr(sensitive, "_same_value", counted)
    return count


def test_an_input_too_costly_to_look_through_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """It fits its schema, and the check itself is cheap: finding what to encrypt is what costs."""
    schema, value = json.loads(json.dumps([hard_to_look_through(), looked_through()]))
    assert len(json.dumps(value, separators=(",", ":"))) < 10_000
    given = input_budget(value).left
    assert reasons(schema, value) == []
    read = visits(monkeypatch)
    for against_schema in (True, False):
        with pytest.raises(InputRefusedError) as raised:
            checked(schema, value, against_schema=against_schema)
        assert (raised.value.reasons, raised.value.reason) == ([TOO_COSTLY_TO_CHECK], "input_invalid")
        assert read[0] <= given + 8_900  # and at most the place it was reading
        read[0] = 0


def test_one_budget_checks_an_input_and_looks_through_it(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string", "x-sensitive": True}, "b": {"type": "string"}}}
    value = {"a": "s3cret", "b": "x"}
    whole = Budget(10_000)
    monkeypatch.setattr("dewpoint.apps.inputs.input_budget", lambda _: whole)
    assert checked(schema, value)[1:] == (["s3cret"], ["/a"])
    spent = 10_000 - whole.left
    whole.left = spent
    assert checked(schema, value)[1:] == (["s3cret"], ["/a"])
    assert whole.left == 0
    checking = Budget(10_000)
    list(errors(schema, value, checking))
    assert 0 < spent - (10_000 - checking.left) < 50  # an ordinary input's look through is a handful of schemas
    whole.left = spent - 1
    with pytest.raises(InputRefusedError) as raised:
        checked(schema, value)
    assert raised.value.reasons == [TOO_COSTLY_TO_CHECK]


def test_looking_through_the_largest_csv_costs_no_more_than_a_few_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    columns = [{"name": f"c{i}", "header": f"C{i}", "type": "string", "sensitive": i == 5} for i in range(20)]
    schema = trigger_schema({"csv": {"columns": columns}})
    read, spent = visits(monkeypatch), []
    for rows in (10, 5_000):
        read[0] = 0
        value = {"rows": [{f"c{i}": f"value{i}" for i in range(20)}] * rows, "row_count": rows}
        assert checked(schema, value)[1:] == (["value5"], [])
        spent.append(read[0])
    assert spent[0] == spent[1] < 500


def _listed(name: str) -> dict[str, Any]:
    return {"type": "object", "properties": {name: {"type": "array", "items": {"type": "string", "x-sensitive": True}}}}


def test_an_input_whose_sensitive_places_would_fill_a_record_past_its_limit_is_refused() -> None:
    """Each place repeats the names above it: 100,000 sensitive texts under a name of 300 characters are 30 MB of
    places, which the request would keep and every read-back of the input load."""
    name = "n" * 300
    with pytest.raises(InputRefusedError) as refused:
        checked(_listed(name), {name: ["x"] * 100_000})
    assert refused.value.reasons == [TOO_COSTLY_TO_CHECK]


def test_many_sensitive_places_under_ordinary_names_are_taken_and_kept() -> None:
    _, _, marks = checked(_listed("tokens"), {"tokens": ["x"] * 10_000})
    assert marks == [f"/tokens/{i}" for i in range(10_000)]
    assert sum(map(len, marks)) < MAX_MARKS_TEXT // 5


def test_the_sensitive_cells_of_a_csv_dont_count_toward_the_record() -> None:
    """A CSV's rows are never shown on a read-back, so their places aren't kept: 10,000 rows of five sensitive cells
    are taken, though their places are more than the record may hold."""
    columns = [f"{'credential_' * 3}{i}" for i in range(5)]
    row = {"type": "object", "properties": {c: {"type": "string", "x-sensitive": True} for c in columns}}
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": row}}}
    rows = [dict.fromkeys(columns, "x") for _ in range(10_000)]
    assert sum(len(f"/rows/{i}/{c}") for i in range(10_000) for c in columns) > MAX_MARKS_TEXT
    _, _, marks = checked(schema, {"rows": rows})
    assert marks == []
