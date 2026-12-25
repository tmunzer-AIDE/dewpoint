# SPDX-License-Identifier: Apache-2.0
"""Dewpoint supports only local `$ref`s (`#/$defs/<name>`) that resolve, and no reference chain that recurses without
descending into the data. Anything else would make validation depend on base-URI rules, network fetches or unbounded
recursion, so it is reported as a problem instead of raising during validation."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final

PREFIX = "#/$defs/"
# JSON Pointer escapes (~0 ~1) and percent-encoding would make validators resolve a different name than we look up.
DEF_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
UNSUPPORTED = ("$id", "$anchor", "$dynamicRef", "$dynamicAnchor", "$recursiveRef", "$recursiveAnchor")
_SAME_INSTANCE_LISTS = ("allOf", "anyOf", "oneOf")
_SAME_INSTANCE_ONE = ("not", "if", "then", "else")

# Schema positions (JSON Schema 2020-12): the only keywords whose values are schemas. Everything else is data or a
# non-schema keyword (`default`, `const`, `enum`, `examples`, `required`, `dependentRequired`, vendor `x-*` keys, ...)
# and must be treated verbatim: never searched for `$ref`, never stripped of annotation-like names.
SCHEMA_ONE = frozenset(
    {
        "additionalProperties",
        "items",
        "contains",
        "propertyNames",
        "not",
        "if",
        "then",
        "else",
        "unevaluatedItems",
        "unevaluatedProperties",
        "contentSchema",
    }
)
SCHEMA_LIST = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
SCHEMA_MAP = frozenset({"properties", "patternProperties", "$defs", "dependentSchemas"})


def subschemas(schema: Mapping[str, Any]) -> Iterator[tuple[str, Any]]:
    """(relative JSON pointer, subschema) for every schema-valued keyword of `schema`, and nothing else."""
    for key, value in schema.items():
        if key in SCHEMA_ONE:
            yield f"/{key}", value
        elif key in SCHEMA_LIST and isinstance(value, list):
            for index, sub in enumerate(value):
                yield f"/{key}/{index}", sub
        elif key in SCHEMA_MAP and isinstance(value, Mapping):
            for name, sub in value.items():
                yield f"/{key}/{name}", sub


def _same_instance_refs(node: Any) -> set[str]:
    """Definitions applied to the *same* instance as `node`, so recursion through them consumes no data."""
    if not isinstance(node, Mapping):
        return set()
    out: set[str] = set()
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith(PREFIX):
        out.add(ref[len(PREFIX) :])
    for key in _SAME_INSTANCE_LISTS:
        value = node.get(key)
        if isinstance(value, list):
            for sub in value:
                out |= _same_instance_refs(sub)
    for key in _SAME_INSTANCE_ONE:
        out |= _same_instance_refs(node.get(key))
    dependent = node.get("dependentSchemas")
    if isinstance(dependent, Mapping):
        for sub in dependent.values():
            out |= _same_instance_refs(sub)
    return out


def ref_problems(schema: Any) -> list[str]:
    if not isinstance(schema, Mapping):
        return []
    defs = schema.get("$defs", {})
    if not isinstance(defs, Mapping):
        return ["`$defs` must be an object"]
    problems: list[str] = [
        f"/$defs/{name}: `$defs` names may use only letters, digits, '_', '.' and '-'"
        for name in defs
        if not isinstance(name, str) or not DEF_NAME.fullmatch(name)
    ]
    if problems:
        return problems

    def walk(node: Any, path: str) -> None:
        if not isinstance(node, Mapping):
            return  # a boolean schema
        for key in UNSUPPORTED:
            if key in node:
                problems.append(f"{path or '/'}: `{key}` isn't supported")
        if "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str) or not ref.startswith(PREFIX) or ref[len(PREFIX) :] not in defs:
                problems.append(f"{path or '/'}: `$ref` must name an entry of this schema's `$defs` (#/$defs/<name>)")
        for suffix, sub in subschemas(node):  # schema positions only: data such as `default` is never inspected
            walk(sub, path + suffix)

    walk(schema, "")
    if problems:
        return problems
    edges = {name: _same_instance_refs(sub) for name, sub in defs.items()}
    state: dict[str, int] = {}  # 1 = on the current path, 2 = finished

    def cyclic(name: str) -> bool:
        if state.get(name) == 1:
            return True
        if state.get(name) == 2:
            return False
        state[name] = 1
        found = any(cyclic(target) for target in sorted(edges.get(name, ())))
        state[name] = 2
        return found

    for name in sorted(defs):
        if cyclic(name):
            return [f"/$defs/{name}: `$ref` cycle that never descends into the data"]
    return []


MAX_PARTS: Final = 10_000
MAX_DEPTH: Final = 64  # the nesting cap of the document itself (`graph.model.MAX_DEPTH`)


@dataclass(frozen=True)
class Extent:
    parts: int  # subschemas once every local `$ref` is written out; exact up to MAX_PARTS, then MAX_PARTS + 1
    depth: int  # deepest nesting once written out; exact up to MAX_DEPTH, then MAX_DEPTH + 1


def _own(body: Any, defs: Mapping[str, Any]) -> tuple[int, int, list[tuple[str, int]]]:
    """The parts and depth of one schema as written, and each reference it holds to a definition with the depth it
    is written at. `$defs` is not walked: a definition counts where a reference reaches it."""
    parts, depth, refs = 0, 0, []
    pending = [(body, 1)]
    while pending:
        node, level = pending.pop()
        parts, depth = parts + 1, max(depth, level)
        if not isinstance(node, Mapping) or level > MAX_DEPTH or parts > MAX_PARTS:
            continue  # over a limit already: what lies deeper changes nothing
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(PREFIX) and ref[len(PREFIX) :] in defs:
            refs.append((ref[len(PREFIX) :], level))
        pending += [(sub, level + 1) for suffix, sub in subschemas(node) if not suffix.startswith("/$defs/")]
    return parts, depth, refs


def extent(schema: Any) -> Extent:
    """The size of `schema` written out in full: what a validator walks for a value, and a reader for the schema.
    Definitions that refer to one another several times multiply (two references at each of 40 levels write out
    2**40 parts from 1 KB), so each definition is sized once, after those it refers to. A reference back to a
    definition being written out is one part and goes no deeper: a type that holds itself is as large as its data
    (so a definition first sized inside such a loop may count for less than it writes out elsewhere). A definition
    nothing refers to is measured too, and the largest wins: some readers walk every definition, used or not.
    Linear in the schema, without recursion, and it takes any JSON."""
    found = schema.get("$defs") if isinstance(schema, Mapping) else None
    defs: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
    own: dict[str | None, tuple[int, int, list[tuple[str, int]]]] = {}
    sized: dict[str | None, tuple[int, int]] = {}
    # a definition's name, None for the schema itself, which is sized first
    todo: list[tuple[str | None, bool]] = [*((name, False) for name in defs), (None, False)]
    while todo:
        unit, referred = todo.pop()
        if unit in sized or (unit in own and not referred):
            continue
        if not referred:  # first those it refers to, then itself
            own[unit] = _own(schema if unit is None else defs[unit], defs)
            todo.append((unit, True))
            todo += [(name, False) for name, _ in own[unit][2] if name not in own]
            continue
        parts, depth, refs = own[unit]
        for name, level in refs:
            more, deeper = sized.get(name, (1, 1))  # not sized yet: it is being written out above this one
            parts, depth = parts + more, max(depth, level + deeper)
        sized[unit] = min(parts, MAX_PARTS + 1), min(depth, MAX_DEPTH + 1)
    return Extent(max(parts for parts, _ in sized.values()), max(depth for _, depth in sized.values()))
