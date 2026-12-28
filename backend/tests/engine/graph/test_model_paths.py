# SPDX-License-Identifier: Apache-2.0
"""The format check of a workflow document walks every value: it writes a path only for a problem, and a name has a
limit, since a path is as long as the names above it."""

import math
import random
import tracemalloc
from collections.abc import Mapping
from typing import Any

import pytest

from dewpoint.engine.graph.diagnostics import Diagnostic
from dewpoint.engine.graph.model import (
    MAX_DEPTH,
    MAX_DIAGNOSTICS,
    MAX_NAME,
    MAX_VALUES,
    _admission_problems,
)

NAME = "A name can be at most 256 characters long."


def before(data: Any) -> list[Diagnostic]:
    """The check as it was before a path was written only for a problem, verbatim."""
    problems: list[Diagnostic] = []
    values = 0
    stack: list[tuple[Any, str, int]] = [(data, "", 1)]
    while stack and len(problems) < MAX_DIAGNOSTICS:
        value, path, depth = stack.pop()
        if isinstance(value, float) and not math.isfinite(value):
            message = "Numbers must be finite: NaN and infinity aren't valid JSON."
            problems.append(Diagnostic(code="graph.format", field=path or "/", message=message))
            continue
        if not isinstance(value, Mapping | list | tuple):
            continue
        if depth > MAX_DEPTH:
            message = f"Values can be nested at most {MAX_DEPTH} levels deep."
            problems.append(Diagnostic(code="graph.format", field=path or "/", message=message))
            continue
        if isinstance(value, Mapping):
            if "$value" in value:
                values += 1
            stack.extend((item, f"{path}/{_escaped(key)}", depth + 1) for key, item in value.items())
        else:
            stack.extend((item, f"{path}/{index}", depth + 1) for index, item in enumerate(value))
    if values > MAX_VALUES:
        message = f"A workflow can hold at most {MAX_VALUES} references, templates and expressions."
        problems.append(Diagnostic(code="graph.format", field="/", message=message))
    return problems


def _escaped(key: Any) -> str:
    return str(key).replace("~", "~0").replace("/", "~1")


def peak(data: Any) -> float:
    """What the check holds at most while it reads `data`, in MB."""
    tracemalloc.start()
    try:
        _admission_problems(data)
        return tracemalloc.get_traced_memory()[1] / 1e6
    finally:
        tracemalloc.stop()


def told(data: Any) -> list[tuple[str | None, str]]:
    return [(d.field, d.message) for d in _admission_problems(data)]


def test_the_check_doesnt_write_a_path_for_every_value() -> None:
    wide = {"x": {"k" * MAX_NAME: [0] * 200_000}}
    assert peak(wide) < 1  # plain values are never queued; their paths would have been 51 MB
    assert told(wide) == []
    nested = {"x": {"k" * MAX_NAME: [[]] * 200_000}}
    assert peak(nested) < 45  # 200,000 queued lists, each with a link and no path


def test_a_document_as_deep_as_allowed_with_long_names_is_checked() -> None:
    doc: Any = [0] * 20_000
    for _ in range(MAX_DEPTH - 1):
        doc = {"n" * MAX_NAME: doc}
    assert told(doc) == []
    assert peak(doc) < 5  # each of the 20,000 values would have had a path of 16 KB: 330 MB


@pytest.mark.parametrize("holder", ["a step's config", "a schema", "the outputs", "the root"])
def test_a_name_at_the_limit_is_taken_and_one_past_it_refused(holder: str) -> None:
    def document(name: str) -> tuple[Any, str]:
        if holder == "a step's config":
            return {"nodes": [{"config": {"body": {name: 1}}}]}, "/nodes/0/config/body"
        if holder == "a schema":
            return {"settings": {"input_schema": {"properties": {name: {}}}}}, "/settings/input_schema/properties"
        if holder == "the outputs":
            return {"settings": {"outputs": {name: 1}}}, "/settings/outputs"
        return {name: 1}, "/"

    taken, _ = document("n" * MAX_NAME)
    refused, where = document("n" * (MAX_NAME + 1))
    assert told(taken) == []
    assert told(refused) == [(where, NAME)]


def test_a_long_text_value_is_not_a_name() -> None:
    assert told({"note": "x" * 100_000, "list": ["y" * 100_000]}) == []


def test_a_long_name_is_told_once_at_its_parent_without_quoting_it() -> None:
    long = "secret" * 100
    found = _admission_problems({"a": {long: 1, long + "2": 2, "ok": 3}})
    assert [(d.field, d.message) for d in found] == [("/a", NAME)]
    assert "secret" not in repr(found)


def test_nothing_told_of_what_lies_under_a_long_name_writes_it_out() -> None:
    """The object is refused for the name; a problem below it would be told at a place that spells the name."""
    long = "S" * 300
    found = _admission_problems({long: {"x": float("nan")}, "ok": [float("nan")]})
    assert sorted((d.field or "") for d in found) == ["/", "/ok/0"]
    assert long not in repr(found)


def test_a_version_published_before_names_had_a_limit_is_read_as_it_was() -> None:
    """What runs a published version doesn't apply the name rule: such a version must keep running, and a run
    replayed must build the program it built. There every problem is told as before, long names included."""
    long = "S" * 300
    document = {long: {"x": float("nan"), long: [1]}, "ok": [float("nan")]}
    now = [(d.field, d.message) for d in _admission_problems(document, names=False)]
    assert now == before_told(document) and len(now) == 2


def _generated(rng: random.Random, depth: int = 0) -> Any:
    roll = rng.random()
    if depth > rng.choice([2, 4, 70]) or roll < 0.25:
        return rng.choice([0, 1.5, "s", None, True, float("nan"), float("inf"), -float("inf")])
    if roll < 0.6:
        names = ["a", "", "~", "/", "a/b", "~1", "$value", "0", "é", "n" * MAX_NAME]
        return {rng.choice(names): _generated(rng, depth + 1) for _ in range(rng.randint(0, 4))}
    return [_generated(rng, depth + 1) for _ in range(rng.randint(0, 4))]


def test_problems_are_told_at_the_same_places_as_before() -> None:
    rng = random.Random(20261228)  # noqa: S311 - a fixed seed for generated documents
    compared = with_problems = 0
    for _ in range(3000):
        document = _generated(rng)
        was = [(d.field, d.message) for d in before(document)]
        assert told(document) == was
        compared += 1
        with_problems += bool(was)
    assert compared == 3000 and with_problems > 500  # the comparison isn't of clean documents alone


def test_the_check_still_stops_at_its_number_of_problems() -> None:
    assert len(_admission_problems([float("nan")] * 1000)) == MAX_DIAGNOSTICS


def test_too_many_values_are_still_counted() -> None:
    document = [{"$value": {"kind": "literal", "value": 1}}] * (MAX_VALUES + 1)
    assert told(document) == before_told(document)


def before_told(data: Any) -> list[tuple[str | None, str]]:
    return [(d.field, d.message) for d in before(data)]
