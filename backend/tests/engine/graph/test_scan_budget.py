# SPDX-License-Identifier: Apache-2.0
"""Looking for values typed into sensitive fields has a budget of its own in one validation. Out of it, the draft is
invalid, says so once, and nothing else it says may quote a value: what was typed at a sensitive place isn't all
known. The work is counted, never timed."""

import json
import uuid
from typing import Any

import pytest

from dewpoint.engine import sensitive
from dewpoint.engine.graph import scope as scopes
from dewpoint.engine.graph import seeds, sensitive_writes
from dewpoint.engine.graph import validate as validation
from dewpoint.engine.graph.sensitive_writes import SCAN_STEPS
from dewpoint.engine.graph.validate import ValidationContext, ValidationResult
from tests.engine.graph.test_validate_budget import (
    CAT,
    CHILD,
    ECHO,
    MIST,
    RUN,
    SEND,
    SET,
    check,
    picking,
    reading_and_picking,
    told,
)
from tests.support.graphs import G, cel, nid, ref

TOO_COSTLY = (
    "Looking for values typed into sensitive fields takes too much work here. Simplify the schema, or the value."
)
HIDDEN = "This value isn't valid. Details aren't shown for a field marked sensitive."
TRANSFORM = "flow.transform@1"


def wide(names: int = 46, others: int = 1_000) -> dict[str, Any]:
    """A type within every limit whose values are fast to check. Those of its first names fill what a reader of marks
    remembers, and each value after them is read against thousands of schemas again."""
    declared = {f"f{i}": {} for i in range(names)} | {f"s{i}": {} for i in range(others)}
    return {
        "type": "object",
        "properties": {**declared, "zz": {"x-sensitive": True}, "list": {}},
        "allOf": [{"additionalProperties": {"$ref": "#/$defs/T"}}],
    }


def defs(width: int = 8_800) -> dict[str, Any]:
    return {"T": {"anyOf": [{} for _ in range(width)], "items": {"$ref": "#/$defs/T"}}}


def filled(size: int, names: int = 46, others: int = 1_000) -> dict[str, Any]:
    return {f"f{i}": [] for i in range(names)} | {f"s{i}": 1 for i in range(others)} | {"list": [1] * size}


def assigning(value: Any) -> G:
    g = G().node("n", SET, {"assignments": {"v": value}})
    properties = {"v": {**wide(), "default": {}}}
    g.settings = {"vars_schema": {"type": "object", "properties": properties, "$defs": defs()}}
    return g


def running(value: Any) -> tuple[G, dict[str, Any]]:
    return G().node("n", RUN, {"workflow_id": str(CHILD), "input": value}), {**wide(), "$defs": defs()}


def a_reference_default() -> G:
    g = G().node("n", SET, {"assignments": {"v": ref("trigger.x", default=filled(200))}})
    g.settings = {**assigning({}).settings, "input_schema": {"type": "object", "properties": {"x": {}}}}
    return g


@pytest.fixture
def visits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many schemas the readers of marks followed."""
    count, followed = [0], sensitive._same_value

    def counted(schema: Any, root: Any) -> Any:
        count[0] += 1
        return followed(schema, root)

    monkeypatch.setattr(sensitive, "_same_value", counted)
    return count


def costly(result: ValidationResult) -> list[tuple[str, uuid.UUID | None, str | None]]:
    return [(d.message, d.node, d.field) for d in result.diagnostics if d.code == "sensitive.too_costly"]


def fresh(g: G) -> G:
    """Each schema an object of its own, as one read from JSON."""
    g.settings = json.loads(json.dumps(g.settings))
    return g


@pytest.mark.parametrize("shape", ["an assignment", "a child's input", "a reference's default"])
def test_a_scan_that_takes_too_much_work_is_one_error_at_its_place(shape: str, visits: list[int]) -> None:
    child = None
    if shape == "an assignment":
        g, field = assigning(filled(200)), "/assignments"
    elif shape == "a child's input":
        (g, child), field = running(filled(200)), "/input"
    else:
        g, field = a_reference_default(), "/assignments"
    result = check(fresh(g), child=json.loads(json.dumps(child)))
    assert costly(result) == [(TOO_COSTLY, nid("n"), field)]
    assert not result.ok and result.scan_spent == SCAN_STEPS
    assert result.steps_spent < validation.VALIDATION_STEPS / 20  # the checks of values don't see it
    assert visits[0] <= SCAN_STEPS + 9_000  # and at most the place it was reading


def test_a_wide_default_in_the_settings_doesnt_stop_the_scan() -> None:
    """What a schema writes itself is looked through by position (`covered_literals`), not value by value."""
    g = assigning({})
    g.settings["vars_schema"]["properties"]["v"]["default"] = filled(200)
    result = check(fresh(g))
    assert result.ok and result.diagnostics == ()
    assert result.scan_spent < SCAN_STEPS / 2


def test_everything_else_a_draft_says_is_hidden_when_the_scan_stops() -> None:
    typed = "s3cret-typed"
    g = assigning(filled(200))
    g.node("m", SEND, {"token": typed, typed: typed}).node("e", ECHO, {"value": ref("steps.nobody.output")})
    g.node("f", ECHO, {"value": cel("1 + 1")}).node("w", SET, {"assignments": {typed: 1}})
    g.node("in", ECHO, {"value": 1}).node("d", "flow.delay@1", {"duration_s": typed})
    g.settings["input_schema"] = {"type": "object", "properties": {typed: {"minLenght": typed}}}
    g.settings["outputs"] = {typed.upper(): 1}
    g.node("n2", SET, {"assignments": {"v": {typed: ref("steps.nobody.output")}}})
    result = check(fresh(g))
    [stopped] = [d for d in result.diagnostics if d.code == "sensitive.too_costly"]
    others = [d for d in result.diagnostics if not d.code.startswith("sensitive.")]
    assert len(others) > 4 and any(d.node is None for d in others)
    for d in others:
        assert d.code in validation._QUOTES_NOTHING or (d.message, d.fix) == (HIDDEN, None), d
        assert d.node is None or d.field is None or d.field.count("/") <= 1, d
        assert typed not in d.message
    assert stopped.message == TOO_COSTLY
    assert result.expressions == () and not result.ok


def test_what_was_found_before_the_scan_stopped_is_still_told() -> None:
    g = G().node("s", SEND, {"token": "tok"})
    first = assigning(filled(200))
    g.node("n", SET, {"assignments": {"v": filled(200)}}).edge("s", "n")
    g.settings = first.settings
    codes = [(d.code, d.node) for d in check(fresh(g)).diagnostics]
    assert codes == [("sensitive.literal", nid("s")), ("sensitive.too_costly", nid("n"))]


def test_steps_no_structure_holds_are_scanned_within_the_same_budget() -> None:
    """Every step of a draft whose structure can't be read is looked through too."""
    g = assigning(filled(200)).node("a", ECHO, {"value": 1}).node("b", ECHO, {"value": 1}).edge("a", "b").edge("b", "a")
    result = check(fresh(g))
    assert costly(result) == [(TOO_COSTLY, nid("n"), "/assignments")]
    assert {d.message for d in result.diagnostics if not d.code.startswith("sensitive.")} == {HIDDEN}


def test_out_of_check_steps_a_typed_value_is_still_found_and_out_of_scan_steps_the_checks_go_on() -> None:
    g = G().node("s", SEND, {"token": "tok"}).node("d", "flow.delay@1", {"duration_s": "soon"}).edge("s", "d")
    assert ("sensitive.literal", nid("s"), "/token") in told(check(g, steps=0))
    result = check(g, scan_steps=0)
    assert [d.code for d in result.diagnostics if d.code != "sensitive.too_costly"] == ["config.invalid"]
    assert costly(result) == [(TOO_COSTLY, None, "/settings/input_schema")]  # the first place it looks


def test_wherever_the_scan_stops_no_valid_draft_misses_a_redaction() -> None:
    """A step whose row needs redacting: with every budget, either it is stored, or the draft is refused."""
    secret = {"type": "string", "x-sensitive": True}
    g = G().node(
        "t", TRANSFORM, {"fields": {"a": ref("trigger.pin"), "b": ref("vars.v", default=None), "c": cel("trigger.pin")}}
    )
    g.settings = {
        "input_schema": {"type": "object", "properties": {"pin": secret}, "required": ["pin"]},
        "vars_schema": {"type": "object", "properties": {"v": {"type": ["string", "null"], "x-sensitive": True}}},
    }
    whole = check(g)
    assert whole.ok and set(whole.step_schemas) == {str(nid("t"))} and 50 < whole.scan_spent < 400
    for steps in range(whole.scan_spent):
        result = check(g, scan_steps=steps)
        assert not result.ok and len(costly(result)) == 1 and result.scan_spent == steps
    assert check(g, scan_steps=whole.scan_spent) == whole


# ---- ordinary drafts -------------------------------------------------------------------------------------------------


def ordinary() -> G:
    g = G()
    fields = {f"f{i}": {"type": "string", "maxLength": 200, "default": "a"} for i in range(50)}
    g.settings = {"vars_schema": {"type": "object", "properties": fields}}
    for i in range(20):
        g.node(f"s{i}", SET, {"assignments": {f"f{i}": "some text"}}).node(f"e{i}", ECHO, {"value": {"a": [1, 2, 3]}})
        g.edge(f"s{i}", f"e{i}")
        if i:
            g.edge(f"e{i - 1}", f"s{i}")
    return g


def test_an_ordinary_draft_spends_under_a_hundredth_of_the_scans_budget() -> None:
    result = check(ordinary())
    assert result.ok and 0 < result.scan_spent < SCAN_STEPS / 100


@pytest.mark.parametrize(
    ("draft", "part"),
    [(picking(45, 0), 100), (picking(10, 5), 100), (picking(7, 7), 100), (reading_and_picking(29), 20)],
    ids=["45", "10-5", "7-7", "29"],
)
def test_a_draft_that_reads_a_large_output_spends_little_of_it(draft: G, part: int) -> None:
    """The last makes 580 references into an output of 4,100 parts that marks some."""
    result = check(draft, MIST)
    assert result.diagnostics == () and 0 < result.scan_spent < SCAN_STEPS / part


def test_a_childs_schema_is_looked_over_once_however_many_steps_run_it(monkeypatch: pytest.MonkeyPatch) -> None:
    looks, unread = [0], sensitive_writes.unread_marks

    def counted(schema: Any) -> Any:
        looks[0] += 1
        return unread(schema)

    monkeypatch.setattr(sensitive_writes, "unread_marks", counted)
    g = G()
    for i in range(30):
        g.node(f"r{i}", RUN, {"workflow_id": str(CHILD), "input": {"a": 1}})
    assert check(g, child={"type": "object", "properties": {"a": {}}}).ok
    assert looks[0] == 1


# ---- what asks the analysis afterwards -------------------------------------------------------------------------------


def test_a_seed_contract_and_a_data_tree_have_steps_of_their_own() -> None:
    """Validation may have left little: reading a type with what is left would give "any value"."""
    g = G().node("n", ECHO, {"value": ref("trigger.a")})
    g.settings = {"input_schema": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}}
    ctx = ValidationContext(catalog=CAT, subflows={})
    a = validation.analyze(g.build(), ctx)
    assert a.validator is not None
    a.validator.reads = validation._Reads()  # nothing remembered: each read is made again
    a.validator.checks.budget.left = a.validator.scan.budget.left = 0  # just enough, and nothing over
    [entry] = seeds.contract_of(a, nid("n")).entries
    assert (entry.types, entry.sensitive) == (("string",), False)
    a.validator.reads = validation._Reads()  # nothing remembered: each read is made again
    a.validator.checks.budget.left = a.validator.scan.budget.left = 0
    found = scopes._Reader(a, nid("n"), "/value").at("trigger.a")
    assert found.problem is None and [e.types for e in found.entries] == [("string",)]


@pytest.mark.parametrize("which", ["VALIDATION_STEPS", "SCAN_STEPS"])
def test_a_seed_contract_that_runs_out_is_refused(which: str, monkeypatch: pytest.MonkeyPatch) -> None:
    g = G().node("n", ECHO, {"value": ref("trigger.a")})
    ways = {"anyOf": [{"type": "string"}, {"type": "integer"}], "x-sensitive": True}
    g.settings = {"input_schema": {"type": "object", "properties": {"a": ways}, "required": ["a"]}}
    a = validation.analyze(g.build(), ValidationContext(catalog=CAT, subflows={}))
    assert a.validator is not None
    a.validator.reads = validation._Reads()  # nothing remembered: each read is made again
    monkeypatch.setattr(validation, which, 0)
    assert seeds.contract_of(a, nid("n")).refused == seeds.TOO_MUCH


@pytest.mark.parametrize("out_of", ["steps", "scan_steps"])
def test_a_seed_contract_of_an_analysis_that_ran_out_is_refused(out_of: str) -> None:
    g = G().node("n", ECHO, {"value": ref("trigger.a", default=1)})
    g.settings = {"input_schema": {"type": "object", "properties": {"a": {"anyOf": [{}, {"type": "string"}]}}}}
    a = validation.analyze(g.build(), ValidationContext(catalog=CAT, subflows={}), **{out_of: 0})
    for _ in range(2):  # and asked again
        assert seeds.contract_of(a, nid("n")).refused == seeds.TOO_MUCH


def test_an_assignment_under_a_refused_schema_isnt_said_to_be_undeclared() -> None:
    g = G().node("n", SET, {"assignments": {"w": 1}})
    g.settings = {"vars_schema": {"type": "object", "properties": {"w": {"minLenght": 3, "default": 1}}}}
    assert [d.code for d in check(g).diagnostics] == ["settings.unsupported_keyword"]
    g.settings = {"vars_schema": {"type": "object", "properties": {"v": {"default": 1}}}}
    assert [d.code for d in check(g).diagnostics] == ["vars.undeclared"]


def test_a_reference_is_looked_up_once_in_a_validation_however_many_steps_read_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refs, resolve = [], sensitive.resolve

    def counted(root: Any, ref: str) -> Any:
        refs.append(ref)
        return resolve(root, ref)

    monkeypatch.setattr(sensitive, "resolve", counted)
    name = "B" * 200
    typed = {
        "properties": {"v": {"$ref": f"#/$defs/{name}"}},
        "$defs": {name: {"properties": {"pw": {"x-sensitive": True}}}},
    }
    looks = []
    for steps in (3, 30):
        g = G()
        for i in range(steps):
            value = {"a": ref("trigger.v.a", default=1), "b": ref("trigger.v.b", default=1), "c": i}
            g.node(f"s{i}", SET, {"assignments": {"v": value}})
            if i:
                g.edge(f"s{i - 1}", f"s{i}")
        open_ = {"type": "object", **typed}
        g.settings = {
            "vars_schema": {**open_, "properties": {"v": {**open_["properties"]["v"], "default": {}}}},
            "input_schema": {**open_, "properties": {"v": {"$ref": f"#/$defs/{name}"}}},
        }
        refs.clear()
        assert "sensitive.too_costly" not in {d.code for d in check(fresh(g)).diagnostics}
        looks.append(len(refs))
    assert looks[0] == looks[1]
