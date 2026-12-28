# SPDX-License-Identifier: Apache-2.0
"""Splitting a value into claims by size: values over 64 KiB, innermost first; then, while the envelope passes its
limit, its largest subtree, and the root last. What's left is the envelope, with handles in place of claims. Nothing
is claimed for being sensitive or undeclared."""

import itertools
import json
import random
import tracemalloc
import uuid
from typing import Any

import ahocorasick_rs
import pytest
from hypothesis import given
from hypothesis import strategies as st

from dewpoint.engine import split as split_module
from dewpoint.engine.handles import ClaimRef, contains_marker, escape, handles_in
from dewpoint.engine.matcher import Matcher
from dewpoint.engine.split import TRIGGER_INLINE, ForgedHandleError, json_bytes, sized, split


def ids() -> Any:
    counter = itertools.count(1)
    return lambda pointer: str(uuid.UUID(int=next(counter)))


def size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":")))


# --- the matcher ----------------------------------------------------------------------------------------------------


def test_the_matcher_finds_and_masks_the_longest_secret_and_ignores_short_ones() -> None:
    matcher = Matcher(["s3cret", "s3cret-key", "abc"])  # "abc" is under 4 characters: never a secret
    assert matcher.found("id s3cret-key and s3cret, abc") == {"s3cret-key", "s3cret"}
    assert matcher.mask("id s3cret-key, abc", "[redacted]") == "id [redacted], abc"
    assert not Matcher([]).found("anything") and Matcher([]).mask("anything", "x") == "anything"


# --- splitting ------------------------------------------------------------------------------------------------------


def test_a_value_within_the_limits_claims_nothing_whatever_it_holds() -> None:
    value = {"name": "ann", "token": "t0ken-1", "login": {"password": "pw-123"}, "extra": {"k": [1, "two"]}}
    done = split(value, ids())
    assert done.claims == () and done.envelope == value


def test_a_value_over_64_kib_is_claimed_whole_when_each_of_its_parts_fits() -> None:
    value = {"doc": {"a": "x" * 40_000, "b": "x" * 40_000, "key": "k3y-value"}}
    done = split(value, ids())
    assert [c.pointer for c in done.claims] == ["/doc"]  # each part fits; together they don't
    doc = done.claims[0]
    assert doc.value == value["doc"] and size(doc.value) > 65_536
    assert done.envelope == {"doc": ClaimRef(doc.id).to_json()}


def test_the_innermost_part_over_64_kib_goes_first() -> None:
    done = split({"doc": {"body": "x" * 70_000, "n": 1}}, ids())
    assert [c.pointer for c in done.claims] == ["/doc/body"] and done.envelope["doc"]["n"] == 1


def test_while_the_envelope_is_too_large_its_largest_subtrees_go_ties_by_pointer() -> None:
    fields = {f"f{i:02d}": "y" * 10_000 for i in range(12)}  # 12 x 10 KB: past 64 KiB, each under it
    done = split(fields, ids())
    assert size(done.envelope) <= TRIGGER_INLINE
    claimed = [c.pointer for c in done.claims]
    assert claimed == [f"/f{i:02d}" for i in range(len(claimed))]  # equal sizes: by pointer
    assert len(claimed) == 6


def test_when_no_subtree_is_worth_claiming_the_root_is_claimed_last() -> None:
    many = {f"k{i:05d}": i for i in range(9_000)}  # small entries: a handle each would weigh more
    done = split(many, ids())
    assert [c.pointer for c in done.claims] == [""]
    assert ClaimRef.of(done.envelope) == ClaimRef(done.claims[0].id)


def test_a_value_holding_the_marker_is_refused() -> None:
    with pytest.raises(ForgedHandleError):
        split({"a": {"$claim": str(uuid.UUID(int=1))}}, ids())


def test_the_runs_own_handles_stay_where_they_are_and_a_forged_marker_is_still_refused() -> None:
    held = ClaimRef(str(uuid.UUID(int=9)), "/rows/0").to_json()
    done = split({"a": held, "n": 1}, ids(), handles=True)
    assert done.claims == () and done.envelope == {"a": held, "n": 1}
    with pytest.raises(ForgedHandleError):
        split({"a": held, "b": {"$claim": "not-a-handle"}}, ids(), handles=True)


plain = st.recursive(
    st.integers() | st.text(max_size=8),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.sampled_from("abcxyz"), inner, max_size=3),
    max_leaves=12,
)


def reassembled(value: Any, claims: dict[str, Any]) -> Any:
    ref = ClaimRef.of(value)
    if ref is not None:
        return reassembled(claims[ref.id], claims)
    if isinstance(value, dict):
        return {k: reassembled(v, claims) for k, v in value.items()}
    if isinstance(value, list):
        return [reassembled(v, claims) for v in value]
    return value


@given(st.dictionaries(st.sampled_from("abcosxyz"), plain, max_size=6))
def test_the_envelope_fits_its_limit_and_reads_back_whole_through_its_claims(value: dict[str, Any]) -> None:
    done = split(value, ids(), envelope=64)
    assert size(done.envelope) <= 64
    by_id: dict[str, Any] = {}
    for c in done.claims:  # a claim's handles name claims made before it
        assert {r.id for _, r in handles_in(c.value)} <= set(by_id)
        by_id[c.id] = c.value
    assert reassembled(done.envelope, by_id) == value
    assert not contains_marker(without_handles(done.envelope))  # no marker but the handles it made
    assert {r.id for _, r in handles_in(done.envelope)} <= set(by_id)


def without_handles(value: Any) -> Any:
    if ClaimRef.of(value) is not None:
        return None
    if isinstance(value, dict):
        return {k: without_handles(v) for k, v in value.items()}
    if isinstance(value, list):
        return [without_handles(v) for v in value]
    return value


def test_the_matcher_builds_an_nfa_so_a_long_secret_costs_its_length() -> None:
    """The automaton's default for few patterns is a DFA, whose construction grows with a long secret's length squared
    (20,000 characters took seconds; a step's output hung). The index holds strings up to 8 MiB, so the matcher
    always builds the contiguous NFA: its cost is the length of what it's given, to build and to scan."""
    assert Matcher.IMPLEMENTATION is ahocorasick_rs.Implementation.ContiguousNFA
    long = "s" * 1_000_000
    assert Matcher([long]).found("x" + long + "x") == {long}


def test_an_envelope_limit_claims_down_to_it() -> None:
    """A step's output is split to the inline threshold the workflow sent, not the trigger's."""
    value = {"a": "x" * 3_000, "b": "y" * 500, "c": 1}
    done = split(value, ids(), envelope=1_024)
    assert size(done.envelope) <= 1_024
    assert [c.pointer for c in done.claims] == ["/a"]


def test_a_spill_claims_parts_no_larger_than_its_bound_and_keeps_handles() -> None:
    """The workflow's own values, spilled before a command goes: every part fits one spill chunk, the envelope fits
    its limit, and a handle already there stays."""
    held = ClaimRef(str(uuid.UUID(int=99))).to_json()
    value = {"list": ["x" * 9_000] * 8, "deep": {"a": {"b": ["y" * 6_000] * 5}}, "held": held, "n": 1}
    done = sized(value, ids(), envelope=2_000, part=10_000)
    assert size(done.envelope) <= 2_000
    assert all(size(c.value) <= 10_000 for c in done.claims)
    assert done.envelope["held"] == held
    made: set[str] = set()
    for c in done.claims:  # a claim's handles name claims made before it, or the run's own
        assert {h.id for _, h in handles_in(c.value)} <= made | {held["$claim"]}
        made.add(c.id)


def test_a_spill_of_a_value_that_fits_claims_nothing() -> None:
    done = sized({"a": "x" * 100}, ids(), envelope=2_000, part=10_000)
    assert (done.envelope, done.claims) == ({"a": "x" * 100}, ())


# --- where a part is, written only when it's claimed ------------------------------------------------------------------


class Written(str):
    """Text that counts the characters written each time it's joined to more."""

    characters = 0

    def __add__(self, other: str) -> "Written":
        out = Written(str.__add__(self, other))
        Written.characters += len(out)
        return out

    def __radd__(self, other: str) -> "Written":
        out = Written(str.__add__(other, self))
        Written.characters += len(out)
        return out


def test_a_parts_place_is_written_only_when_it_is_claimed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name of 500,000 characters above 250,000 numbers: one part is claimed, not a place written for each number."""
    escape = split_module.escape
    monkeypatch.setattr(split_module, "escape", lambda token: Written(escape(token)))
    name = "k" * 500_000
    Written.characters = 0
    tracemalloc.start()
    try:
        done = split({name: [1] * 250_000}, ids())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert [c.pointer for c in done.claims] == ["/" + name, ""]
    assert Written.characters < 10 * len(name)
    assert peak < 20_000_000


class _AsItWas(split_module._Splitter):
    """`by_size` before it carried its place as parts, word for word."""

    def by_size(self, value: Any, pointer: str) -> int:  # type: ignore[override]
        if ClaimRef.of(value) is not None:
            return json_bytes(value)
        if isinstance(value, dict):
            for k in list(value):
                at = pointer + "/" + escape(k)
                if self.by_size(value[k], at) > split_module.SIZE_CLAIM:
                    self.claim(at)
        elif isinstance(value, list):
            for i in range(len(value)):
                at = pointer + "/" + str(i)
                if self.by_size(value[i], at) > split_module.SIZE_CLAIM:
                    self.claim(at)
        return json_bytes(value)


def _split_as_it_was(value: Any, new_id: Any, *, envelope: int) -> Any:
    s = _AsItWas(value, new_id)
    if ClaimRef.of(s.doc) is None:
        s.by_size(s.doc, "")
        s.envelope(envelope)
    return split_module.Split(s.doc, tuple(s.claims))


def _some_value(rng: random.Random, depth: int, limit: int) -> Any:
    kind = rng.random()
    if depth == 0 or kind < 0.3:
        around = "x" * max(
            0, limit - 2 + rng.randint(-2, 2)
        )  # as JSON, its quotes too: at the limit, or just beside it
        handle = ClaimRef(str(uuid.UUID(int=rng.randint(1, 9)))).to_json()
        return rng.choice([around, "é" * (limit // 6), "", 1, 2.5, None, True, {}, [], handle, "y" * (2 * limit)])
    if kind < 0.7:
        names = rng.sample(["a", "a/b", "~", "~1", "", "0", "10", "k" * 90, "é", "x~/y"], rng.randint(0, 5))
        return {name: _some_value(rng, depth - 1, limit) for name in names}
    return [_some_value(rng, depth - 1, limit) for _ in range(rng.choice([0, 1, 3, 12]))]


@pytest.mark.parametrize(("limit", "cases"), [(120, 4_000), (400, 1_500), (65_536, 60)])
def test_the_claims_are_those_made_when_every_place_was_written(
    limit: int, cases: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The envelope, the claims, their order, and the places their ids are derived from, byte for byte."""
    monkeypatch.setattr(split_module, "SIZE_CLAIM", limit)
    rng = random.Random(limit)  # noqa: S311 - generates test cases
    made = nested = 0
    for _ in range(cases):
        value = _some_value(rng, 5 if limit < 1_000 else 3, limit)
        envelope = rng.choice([limit, 4 * limit])
        asked: list[list[str]] = [[], []]

        def new_id(into: list[str]) -> Any:
            return lambda pointer: into.append(pointer) or str(uuid.uuid5(uuid.NAMESPACE_OID, pointer))

        before = _split_as_it_was(value, new_id(asked[0]), envelope=envelope)
        now = split(value, new_id(asked[1]), handles=True, envelope=envelope)
        assert json.dumps([now.envelope, [[c.id, c.pointer, c.value] for c in now.claims]]) == json.dumps(
            [before.envelope, [[c.id, c.pointer, c.value] for c in before.claims]]
        )
        assert asked[0] == asked[1]
        made += len(now.claims)
        nested += any(c.pointer.count("/") > 1 for c in now.claims)
    assert made > cases and nested > cases // 10


class _FitAsItWas(split_module._Splitter):
    """`fit` before it chose a part by its own key, word for word: a place written for every child."""

    def fit(self, pointer: str, limit: int, part: int) -> None:
        node = self._at(pointer)
        while json_bytes(node) > limit:
            pairs = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
            kids = [(json_bytes(v), pointer + "/" + escape(k)) for k, v in pairs if ClaimRef.of(v) is None]
            kids = [kw for kw in kids if kw[0] > split_module.HANDLE_BYTES]
            if not kids:
                return
            weight, at = min(kids, key=lambda kw: (-kw[0], kw[1]))
            if weight > part and isinstance(self._at(at), (dict, list)):
                self.fit(at, part, part)
                if json_bytes(self._at(at)) < weight:
                    node = self._at(pointer)
                    continue
            self.claim(at)
            node = self._at(pointer)


def _sized_as_it_was(value: Any, new_id: Any, *, envelope: int, part: int) -> Any:
    s = _FitAsItWas(value, new_id)
    if ClaimRef.of(s.doc) is None and json_bytes(s.doc) > envelope:
        s.fit("", envelope, part)
        if json_bytes(s.doc) > envelope:
            s.claim("")
    return split_module.Split(s.doc, tuple(s.claims))


def _written(done: Any) -> str:
    return json.dumps([done.envelope, [[c.id, c.pointer, c.value] for c in done.claims]])


@pytest.mark.parametrize(("limit", "cases"), [(300, 4_000), (1_200, 1_500)])
def test_a_spill_claims_what_it_claimed_when_every_childs_place_was_written(limit: int, cases: int) -> None:
    """What workflow code keeps of a value that doesn't fit a command: byte for byte, ids and order too."""
    rng = random.Random(limit + 1)  # noqa: S311 - generates test cases
    made = fitted = 0
    for _ in range(cases):
        value = _some_value(rng, 5, limit // 3)
        envelope, part = rng.choice([(limit, limit // 2), (limit, limit), (limit // 2, limit // 4)])
        asked: list[list[str]] = [[], []]

        def new_id(into: list[str]) -> Any:
            return lambda pointer: into.append(pointer) or str(uuid.uuid5(uuid.NAMESPACE_OID, pointer))

        before = _sized_as_it_was(value, new_id(asked[0]), envelope=envelope, part=part)
        now = sized(value, new_id(asked[1]), envelope=envelope, part=part)
        assert _written(now) == _written(before)
        assert asked[0] == asked[1]
        made += len(now.claims)
        fitted += len(now.claims) > 1
    assert made > cases // 2 and fitted > cases // 10


def test_parts_that_weigh_the_same_go_in_the_order_of_their_places() -> None:
    """Ties were broken by the whole place; children of one part differ only by their own key, as written in it."""
    same = "v" * 200
    for keys in (["a/b", "a~", "a", "", "~", "b"], ["10", "2", "1", "02"]):
        value = {"deep": {key: same for key in keys}}
        before = _sized_as_it_was(value, ids(), envelope=300, part=300)
        now = sized(value, ids(), envelope=300, part=300)
        assert [c.pointer for c in now.claims] == [c.pointer for c in before.claims] and len(now.claims) > 2
    listed = {"deep": [same] * 12}  # indexes compare as text: 10 and 11 before 2
    assert [c.pointer for c in sized(listed, ids(), envelope=300, part=300).claims] == [
        c.pointer for c in _sized_as_it_was(listed, ids(), envelope=300, part=300).claims
    ]


def test_a_spill_writes_a_place_only_for_the_part_it_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name of 5,000 characters above 40,000 numbers: a place for each number each round was 200 MB a round."""
    escape_ = split_module.escape
    monkeypatch.setattr(split_module, "escape", lambda token: Written(escape_(token)))
    name = "k" * 5_000
    value = {name: list(range(100_000, 140_000))}
    Written.characters = 0
    tracemalloc.start()
    try:
        done = sized(value, ids(), envelope=200_000, part=100_000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert done.claims and json_bytes(done.envelope) <= 200_000
    assert Written.characters < 2_000_000  # a few places of 5,000 characters each, not 40,000 of them a round
    assert peak < 20_000_000
