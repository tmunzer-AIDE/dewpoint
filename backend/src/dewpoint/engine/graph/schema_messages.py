# SPDX-License-Identifier: Apache-2.0
"""A value's schema problem, said without the value (ledger M25, the owner's ruling): a literal written into a field
marked sensitive would otherwise reach the problems panel and the API's answers. Each message here is built from the
failing keyword and the schema's own constraint; a property is named by its name, which is structure, never by its
value. A keyword without words of its own is named, still without the value."""

import json
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from dewpoint.engine.graph.values import Pointer
from dewpoint.engine.schema_check import MAX_ERRORS, Budget, Problem, errors

_TYPES = {
    "string": "a string", "integer": "an integer", "number": "a number", "boolean": "true or false",
    "object": "an object", "array": "a list", "null": "null",
}  # fmt: skip
_MANY = 8  # an enum's values said in full up to this many


def _types(value: Any) -> str:
    kinds = [value] if isinstance(value, str) else list(value)
    return " or ".join(_TYPES.get(k, f"`{k}`") for k in kinds)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _names(names: Sequence[str]) -> str:
    return ", ".join(f"`{n}`" for n in names)


def _plural(n: Any, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _extra(p: Problem) -> list[str]:
    """The properties `additionalProperties: false` refused: the instance's own keys that its schema doesn't declare."""
    declared = (p.schema.get("properties") if isinstance(p.schema, Mapping) else None) or {}
    return [k for k in p.instance if k not in declared] if isinstance(p.instance, Mapping) else []


def explain(p: Problem) -> str:  # noqa: PLR0911, PLR0912 - one sentence per keyword
    k, v = p.keyword, p.rule
    if p.in_names:  # a property name's own check reports its own keyword
        return "Has a property whose name its schema doesn't allow."
    if k == "type":
        return f"Must be {_types(v)}."
    if k == "enum":
        values = list(v)
        return (
            f"Must be one of {', '.join(map(_json, values))}." if len(values) <= _MANY else "Must be one of its values."
        )
    if k == "const":
        return f"Must be {_json(v)}."
    if k in ("minLength", "maxLength"):
        return f"Must be at {'least' if k == 'minLength' else 'most'} {_plural(v, 'character')} long."
    if k == "pattern":
        return f"Must match the pattern `{v}`."
    bounds = {
        "minimum": "at least", "maximum": "at most",
        "exclusiveMinimum": "greater than", "exclusiveMaximum": "less than",
    }  # fmt: skip
    if k in bounds:
        return f"Must be {bounds[k]} {v}."
    if k == "multipleOf":
        return f"Must be a multiple of {v}."
    if k in ("minItems", "maxItems"):
        return f"Must have at {'least' if k == 'minItems' else 'most'} {_plural(v, 'item')}."
    if k == "uniqueItems":
        return "Must not repeat an item."
    if k == "contains":
        return "Must hold an item its schema asks for."
    if k in ("minProperties", "maxProperties"):
        side = "least" if k == "minProperties" else "most"
        return f"Must have at {side} {v} {'property' if v == 1 else 'properties'}."
    if k == "required":
        present = p.instance.keys() if isinstance(p.instance, Mapping) else ()
        return f"Needs {_names([n for n in v if n not in present])}."
    if k == "additionalProperties":
        extra = _extra(p)
        return (
            f"Has a property its schema doesn't allow: {_names(extra)}."
            if extra
            else "Has a property it doesn't allow."
        )
    if k == "dependentRequired":
        present = p.instance.keys() if isinstance(p.instance, Mapping) else ()
        pairs = []  # every present property missing some of its dependencies, not only the first (the owner's ruling)
        for name, needs in v.items():
            missing = [n for n in needs if n not in present] if name in present else []
            if missing:
                pairs.append(f"{_names(missing)} beside `{name}`")
        return f"Needs {'; '.join(pairs)}." if pairs else "Needs a property its schema asks for."
    if k in ("anyOf", "oneOf"):
        if p.matched:  # `oneOf` also fails when the value matches more than one form
            return "Matches more than one of the forms its schema allows."
        return "Matches none of the forms its schema allows."
    if k == "not":
        return "Matches a form its schema rules out."
    if not k:  # the `false` schema: nothing is allowed here
        return "Isn't allowed here."
    return f"Doesn't satisfy its schema's `{k}`."


def _order() -> Callable[[Pointer], tuple[str, ...]]:
    """The key that sorts paths as `str(list(path))` does, without writing each: a part's text is written once,
    however many paths hold it. What follows a part goes with it (", ", or the closing bracket), so no part's text
    begins another's, and comparing part by part compares the whole text."""
    written: dict[tuple[str | int, str], str] = {}

    def text(part: str | int, after: str) -> str:
        if (part, after) not in written:
            written[part, after] = repr(part) + after
        return written[part, after]

    def key(path: Pointer) -> tuple[str, ...]:
        if not path:
            return ("]",)
        return (*(text(part, ", ") for part in path[:-1]), text(path[-1], "]"))

    return key


def _size(value: Any) -> int:
    return len(value) if isinstance(value, Mapping | list) else 0


def _said(p: Problem, budget: Budget) -> str:
    """`explain`, paid for: it reads the keyword's value and the names beside the place, which may be long and are read
    again for each problem, and what it says may be as long."""
    needed = sum(_size(names) for names in p.rule.values()) if p.keyword == "dependentRequired" else 0
    budget.spend(1 + _size(p.rule) + needed + _size(p.instance))
    said = explain(p)
    budget.spend((len(said) + sum(len(step) for step in p.path if isinstance(step, str))) // 64)
    return said


def problems(
    schema: Mapping[str, Any], instance: Any, budget: Budget, *, computed: Collection[Pointer] = ()
) -> list[tuple[Pointer, str]]:
    """Each of `instance`'s schema problems by place, ordered by its path's text, and said once: `propertyNames` is
    told once per refused name, but `explain` words the keyword at its place, so each would say the same. At most
    MAX_ERRORS are read. `computed`: the places of what a run computes, where nothing stands yet: a problem at or
    under one is none, and takes no other's room. Raises as `schema_check.errors` does, and TooCostly also when
    saying the problems takes the steps left."""
    places = frozenset(computed)
    lengths = {len(place) for place in places}
    # With places to leave out, every problem is read: the budget bounds them.
    told = errors(schema, instance, budget, limit=sys.maxsize if places else MAX_ERRORS)
    kept: list[Problem] = []
    for p in told:
        budget.spend(len(lengths))
        if not any(p.path[:n] in places for n in lengths):
            kept.append(p)
    order = _order()
    found: dict[tuple[Pointer, str], None] = {}
    for p in sorted(kept[:MAX_ERRORS], key=lambda p: order(p.path)):
        found.setdefault((p.path, _said(p, budget)), None)
    return list(found)
