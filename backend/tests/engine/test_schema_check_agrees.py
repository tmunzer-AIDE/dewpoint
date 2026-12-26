# SPDX-License-Identifier: Apache-2.0
"""The check agrees with the JSON Schema library: the same values fit, and the same rules are broken at the same places.

Where the two differ, on purpose or by a fault of the library's:

- a problem is told once for a place and keyword where the library repeats it: `required` for each missing name,
  `dependentRequired` for each missing dependency (the pairs are compared as sets);
- a choice tells its branches' problems only when asked, and no check tells more than `limit` problems;
- the `false` schema is told with the keyword "", the library's None;
- `format` is never asserted, as the library doesn't without a format checker;
- `multipleOf` answers where the library raises OverflowError (`LIBRARY_RAISES`): by exact arithmetic;
- `uniqueItems` finds equal lists the library misses (`LIBRARY_MISSES`): it compares only neighbors once sorted, and
  Python sorts `[true]` among the `[1]`s."""

import random
import re
from collections.abc import Iterable
from itertools import combinations
from typing import Any

import pytest
from jsonschema import Draft202012Validator, validators
from jsonschema._utils import equal
from jsonschema.exceptions import ValidationError

from dewpoint.engine.registry.catalog import spec_from_manifest
from dewpoint.engine.schema_check import KEYWORDS, Budget, Problem, errors, fits, unread
from dewpoint.engine.schema_refs import PREFIX, ref_problems
from dewpoint.plugins.email import PLUGIN as EMAIL
from dewpoint.plugins.flow import PLUGIN as FLOW
from dewpoint.plugins.http import PLUGIN as HTTP
from dewpoint.plugins.mist import PLUGIN as MIST
from dewpoint.plugins.syslog import PLUGIN as SYSLOG
from dewpoint.plugins.webhook import PLUGIN as WEBHOOK
from tests.support.plugins.testkit import TESTKIT

AMPLE = 1_000_000_000
PAIRS = 8_000
Told = set[tuple[tuple[str | int, ...], str]]

SCALARS: list[Any] = [0, 1, 2, 3, -1, 1.0, 2.0, 1.5, 0.1, 0.3, -0.0, True, False, None, "", "a", "ab", "abc", "1",
                      "\U0001f600", 2**53 + 1, float(2**53), 1e300, 10**300, 10**400]  # fmt: skip
NAMES = ["a", "b", "c", "dd"]
BOUNDS: list[Any] = [0, 1, 1.0, 1.5, 2, -1, 10**400, 1e300]
COUNTS: list[Any] = [0, 1, 1.0, 2, 3]
DIVISORS: list[Any] = [1, 2, 0.5, 0.1, 1.5, 3, 1e-5, 10**400, 1e300]
ONE = ("items", "contains", "additionalProperties", "propertyNames", "not", "if", "then", "else")
MANY = ("allOf", "anyOf", "oneOf", "prefixItems")
NAMED = ("properties", "dependentSchemas")


class Generated:
    """Schemas and values from a fixed seed. Of the definitions, P refers to itself, and P and Q to one another; a
    schema whose references never descend into the data is made again."""

    def __init__(self, seed: int) -> None:
        self.r = random.Random(seed)  # noqa: S311  # test data

    def value(self, depth: int = 3) -> Any:
        r = self.r
        kind = r.random()
        if depth and kind < 0.35:
            return {r.choice(NAMES): self.value(depth - 1) for _ in range(r.randint(0, 4))}
        if depth and kind < 0.65:
            return [self.value(depth - 1) for _ in range(r.randint(0, 4))]
        return r.choice(SCALARS)

    def plain(self, keyword: str) -> Any:
        r = self.r
        match KEYWORDS[keyword]:
            case "type":
                kinds = ["string", "integer", "number", "boolean", "null", "object", "array"]
                return r.choice(kinds) if r.random() < 0.7 else r.sample(kinds, r.randint(1, 3))
            case "list":
                return [self.value(2) for _ in range(r.choice([0, 2, 3, 12]))]
            case "any":
                return self.value(2)
            case "number":
                return r.choice(BOUNDS)
            case "divisor":
                return r.choice(DIVISORS)
            case "count":
                return r.choice(COUNTS)
            case "names":
                return r.sample(NAMES, r.randint(0, 2))
            case "names_map":
                return {n: r.sample(NAMES, r.randint(0, 2)) for n in r.sample(NAMES, 2)}
            case "pattern":
                return r.choice(["^a", "b$", "", "^.$"])
            case "boolean":
                return r.random() < 0.8
            case "text":
                return PREFIX + r.choice("PQ")
        raise AssertionError(keyword)

    def schema(self, depth: int = 3) -> Any:
        r = self.r
        if r.random() < 0.12:
            return r.choice([True, False, {}, {"title": "t", "format": "date"}])
        out: dict[str, Any] = {}
        plain = [k for k in KEYWORDS if k not in (*ONE, *MANY, *NAMED, "$defs")]
        for _ in range(r.randint(1, 4)):
            if depth <= 0 or r.random() < 0.45:
                keyword = r.choice(plain)
                out[keyword] = self.plain(keyword)
                continue
            keyword = r.choice([*ONE, *MANY, *NAMED])
            if keyword in ONE:
                out[keyword] = self.schema(depth - 1)
                if keyword == "contains":
                    out |= {k: self.plain(k) for k in ("minContains", "maxContains") if r.random() < 0.5}
                if keyword == "if":
                    out |= {k: self.schema(depth - 1) for k in ("then", "else") if r.random() < 0.7}
            elif keyword in MANY:
                out[keyword] = [self.schema(depth - 1) for _ in range(r.randint(1, 3))]
            else:
                out[keyword] = {n: self.schema(depth - 1) for n in r.sample(NAMES, 2)}
        return out

    def pair(self) -> tuple[Any, Any]:
        while True:
            schema = self.schema()
            if isinstance(schema, dict):
                schema["$defs"] = {"P": self.schema(2), "Q": self.schema(1)}
            if not ref_problems(schema):
                return schema, self.value()


def told_by(library: Any, schema: Any, value: Any) -> Told:
    return {(tuple(e.absolute_path), e.validator or "") for e in library(schema).iter_errors(value)}


def told(schema: Any, value: Any) -> Told:
    return {(p.path, p.keyword) for p in errors(schema, value, Budget(AMPLE), limit=AMPLE)}


def library_branches(found: Iterable[ValidationError]) -> set[Any]:
    """Each place and keyword, a choice with those of each branch that failed."""
    told = set()
    for e in found:
        branches: dict[Any, list[ValidationError]] = {}
        for inner in e.context or ():
            # a branch that is `false` has no path, and one problem
            index = inner.relative_schema_path[0] if inner.relative_schema_path else object()
            branches.setdefault(index, []).append(inner)
        each = tuple(frozenset(library_branches(b)) for b in branches.values())
        told.add((tuple(e.absolute_path), e.validator or "", each))
    return told


def our_branches(found: Iterable[Problem]) -> set[Any]:
    return {(p.path, p.keyword, tuple(frozenset(our_branches(b)) for b in p.branches)) for p in found}


def unique_by_pairs(_: Any, unique: bool, instance: Any, __: Any) -> Any:
    if unique and isinstance(instance, list) and any(equal(a, b) for a, b in combinations(instance, 2)):
        yield ValidationError("")


# The library, comparing every two items with its own equality.
ByPairs = validators.extend(Draft202012Validator, {"uniqueItems": unique_by_pairs})


def test_generated_schemas_and_values() -> None:
    made = Generated(20_261_226)
    raised = missed = fitting = 0
    broken: set[str] = set()
    for _ in range(PAIRS):
        schema, value = made.pair()
        assert unread(schema) == []
        ours = told(schema, value)
        assert fits(schema, value, Budget(AMPLE)) is not bool(ours), (schema, value)
        try:
            library = told_by(Draft202012Validator, schema, value)
            valid = Draft202012Validator(schema).is_valid(value)
        except OverflowError:
            raised += 1
            continue
        if ours != library:  # only by what the library's `uniqueItems` misses
            library = told_by(ByPairs, schema, value)
            valid = ByPairs(schema).is_valid(value)
            missed += 1
        else:
            asked = errors(schema, value, Budget(AMPLE), limit=AMPLE, branches=True)
            assert our_branches(asked) == library_branches(Draft202012Validator(schema).iter_errors(value))
        assert ours == library, (schema, value)
        assert valid is not bool(ours), (schema, value)
        fitting += valid
        broken |= {keyword for _, keyword in ours}
    assert PAIRS - raised >= 5_000
    assert PAIRS // 5 < fitting < PAIRS * 4 // 5
    assert missed <= PAIRS // 1000
    # These tell no problem of their own: the schemas they hold do.
    holders = {"$defs", "$ref", "allOf", "if", "then", "else", "properties", "prefixItems", "propertyNames",
               "dependentSchemas"}  # fmt: skip
    assert broken == set(KEYWORDS) - holders | {""}


LIBRARY_RAISES: list[tuple[Any, Any, bool]] = [
    (0.5, 10**400, True),
    (0.1, 10**400, False),
    (1.5, 10**400, False),
    (10**400, 1.5, False),
    (10**400, 0.0, True),
]


@pytest.mark.parametrize(("rule", "value", "multiple"), LIBRARY_RAISES)
def test_multiple_of_answers_where_the_library_raises(rule: Any, value: Any, multiple: bool) -> None:
    with pytest.raises(OverflowError):
        Draft202012Validator({"multipleOf": rule}).is_valid(value)
    assert fits({"multipleOf": rule}, value, Budget(AMPLE)) is multiple


LIBRARY_MISSES: list[Any] = [
    [[1], [True], [1]],
    [[0], [False], [0.0]],
    [{"a": 1}, [[1]], [[True]], [[1]]],
    [[[1]], [[True]], [[1]]],
]


def test_unique_items_finds_what_the_library_misses() -> None:
    schema = {"uniqueItems": True}
    missed = [v for v in LIBRARY_MISSES if Draft202012Validator(schema).is_valid(v)]
    assert len(missed) == 3
    for value in LIBRARY_MISSES:
        assert not ByPairs(schema).is_valid(value)
        assert not fits(schema, value, Budget(AMPLE))


STEP_TYPES = [
    spec_from_manifest(n) for p in (FLOW, MIST, HTTP, EMAIL, SYSLOG, WEBHOOK, TESTKIT) for n in p.manifest()["nodes"]
]


# Texts for the patterns the step types ask for: a name, an identifier, a MAC address, a path.
WRITTEN = ["x", "0f0e0d0c-0b0a-4908-8706-050403020100", "0a0b0c0d0e0f", "/api/v1/self"]


def config_for(schema: Any, root: Any, r: random.Random, depth: int = 0) -> Any:
    """A value made to fit `schema` as far as its commoner keywords say."""
    if not isinstance(schema, dict) or depth > 12:
        return "x"
    if "$ref" in schema:
        return config_for(root["$defs"][schema["$ref"].removeprefix(PREFIX)], root, r, depth + 1)
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return r.choice(schema["enum"])
    for keyword in ("oneOf", "anyOf"):
        if keyword in schema and "properties" not in schema:
            return config_for(r.choice(schema[keyword]), root, r, depth + 1)
    kind = schema.get("type", "object" if "properties" in schema else "string")
    kind = r.choice(kind) if isinstance(kind, list) else kind
    if kind == "object":
        needed = schema.get("required", [])
        return {
            name: config_for(sub, root, r, depth + 1)
            for name, sub in schema.get("properties", {}).items()
            if name in needed or r.random() < 0.5
        }
    if kind == "array":
        return [config_for(schema.get("items"), root, r, depth + 1) for _ in range(schema.get("minItems", 1))]
    least = schema.get("minimum", 1)
    text = next((t for t in WRITTEN if re.search(schema.get("pattern", ""), t)), "x")
    text = text.ljust(schema.get("minLength", 0), "x")
    return {"integer": least, "number": least, "boolean": True, "null": None}.get(kind, text)


def spoiled(config: Any, r: random.Random) -> Any:
    """`config` with some of its values replaced, and a name of no schema's."""
    if isinstance(config, dict):
        return {"zz": 1, **{k: spoiled(v, r) for k, v in config.items()}}
    if isinstance(config, list):
        return [*(spoiled(v, r) for v in config), None]
    return config if r.random() < 0.4 else r.choice([None, 1.5, "", [], {}, True, "x" * 300])


def test_every_installed_step_types_configs() -> None:
    r = random.Random(20_261_226)  # noqa: S311  # test data
    assert len(STEP_TYPES) > 300
    fitting = 0
    for spec in STEP_TYPES:
        schema = spec.config_schema
        config = config_for(schema, schema, r)
        for value in (config, spoiled(config, r), {}):
            library = told_by(Draft202012Validator, schema, value)
            assert told(schema, value) == library, (spec.type, value)
            assert fits(schema, value, Budget(AMPLE)) is not bool(library), (spec.type, value)
            fitting += not library
    assert fitting > len(STEP_TYPES) // 2
