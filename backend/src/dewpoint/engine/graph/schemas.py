# SPDX-License-Identifier: Apache-2.0
"""Just enough JSON Schema to type references: navigation, nullability, type compatibility and markers.

Schemas returned by `navigate`, `target_schema` and `element_schema` are *standalone*: they carry the root's
`$defs`, so they can be navigated again on their own."""

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, NamedTuple

from dewpoint.engine.schema_check import Budget, fits
from dewpoint.engine.schema_refs import PREFIX, SCHEMA_LIST, SCHEMA_MAP, SCHEMA_ONE
from dewpoint.sdk.fields import KINDS, LITERAL

Schema = Mapping[str, Any]
_PY_TYPES: tuple[tuple[type, str], ...] = (
    (bool, "boolean"),  # before int: bool is a subclass of int
    (int, "integer"),
    (float, "number"),
    (str, "string"),
    (list, "array"),
    (dict, "object"),
    (type(None), "null"),
)


class PathError(ValueError):
    """The path names something the schema says can't exist."""


@dataclass(frozen=True)
class Resolved:
    schema: Schema | None  # None: unknown, any value
    conditional: bool  # may be missing or null at run time
    sensitive: bool = False  # a read at, under or over a part its schema marks `x-sensitive` (the validator says)
    marked: bool = False  # a read at or under a marked part: sensitive whole, whatever `schema` says of it
    missing: bool = False  # may be absent: `navigate` and the resolver say; elsewhere `conditional` says it all
    nullable: bool = False  # the value itself may be null


def literal_type(value: Any) -> str:
    for py, name in _PY_TYPES:
        if isinstance(value, py):
            return name
    return "object"


def _deref(root: Schema, schema: Any) -> Schema | None:
    hops = 0
    while isinstance(schema, Mapping) and "$ref" in schema:
        ref = schema["$ref"]
        defs = root.get("$defs")
        if not isinstance(ref, str) or not ref.startswith("#/$defs/") or not isinstance(defs, Mapping) or hops > 32:
            return None
        schema = defs.get(ref[len("#/$defs/") :])
        hops += 1
    return schema if isinstance(schema, Mapping) else None


def _strip_null(schema: Schema) -> tuple[Schema, bool]:
    for key in ("anyOf", "oneOf"):
        options = schema.get(key)
        if isinstance(options, list):
            non_null = [o for o in options if not (isinstance(o, Mapping) and o.get("type") == "null")]
            if len(non_null) == 1 and len(options) > 1 and isinstance(non_null[0], Mapping):
                rest = {k: v for k, v in schema.items() if k != key}
                return {**rest, **non_null[0]}, True
    t = schema.get("type")
    if isinstance(t, list) and "null" in t:
        others = [x for x in t if x != "null"]
        return {**schema, "type": others[0] if len(others) == 1 else others}, True
    return schema, False


def standalone[S: Schema | bool](root: Schema, schema: S) -> S | Schema:
    """`schema` with the root's definitions, in place of any of its own: a `$ref` names one of the root's. `true` and
    `false`, which refer to none, as they are."""
    defs = root.get("$defs")
    if isinstance(schema, Mapping) and isinstance(defs, Mapping):
        return {**schema, "$defs": defs}
    return schema


def json_types(schema: Any) -> frozenset[str] | None:
    """The JSON types a (standalone) schema admits, or None for 'anything'."""
    if not isinstance(schema, Mapping):
        return None
    s = _deref(schema, schema)
    if s is None:
        return None
    if "const" in s:
        return frozenset({literal_type(s["const"])})
    if isinstance(s.get("enum"), list):
        return frozenset(literal_type(v) for v in s["enum"])
    t = s.get("type")
    if isinstance(t, str):
        return frozenset({t})
    if isinstance(t, list):
        return frozenset(x for x in t if isinstance(x, str))
    for key in ("anyOf", "oneOf"):
        options = s.get(key)
        if isinstance(options, list):
            out: set[str] = set()
            for option in options:
                inner = standalone(schema, option) if isinstance(option, Mapping) else option
                types = json_types(inner)
                if types is None:
                    return None
                out |= types
            return frozenset(out)
    members = s.get("allOf")
    if isinstance(members, list):  # every member applies: what they all allow (4c-2a ruling 1)
        common: frozenset[str] | None = None
        for member in members:
            types = json_types(standalone(schema, member)) if isinstance(member, Mapping) else None
            if types is not None:
                common = types if common is None else meet(common, types)
        return common
    return None


def meet(a: frozenset[str], b: frozenset[str]) -> frozenset[str]:
    """The JSON types both allow. An integer is a number: `number` and `integer` meet in `integer`."""
    out = set(a & b)
    if ("integer" in a and "number" in b) or ("number" in a and "integer" in b):
        out.add("integer")
    return frozenset(out)


def compatible(source: Any, target: Any) -> bool:
    """True when every type the source admits fits the target. Unknown on either side: the runtime check decides."""
    s, t = json_types(source), json_types(target)
    if s is None or t is None:
        return True
    return all(kind in t or (kind == "integer" and "number" in t) for kind in s)


def describe(schema: Any) -> str:
    types = json_types(schema)
    return "any value" if types is None else " or ".join(sorted(types))


MAX_ALTERNATIVES = 64  # ways a value may match at one position, duplicates merged; past it, any value
MAX_UNION_DEPTH = 8  # unions and `allOf` nested in one another, unfolded
MAX_STEPS = 4096  # schemas one read unfolds in all, every position counted; past it, any value
Way = tuple[Schema, ...]  # one way a value may match: schemas that all apply to it (a branch, and what surrounds it)


def _key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


class Work:
    """The work of comparing the ways values may match, spent from the budget of a validation: a step for each way made,
    one for each 16 schemas those hold, and one for each 64 characters written to compare schemas. What a schema's
    keyword holds is written once, and known by identity: it's kept here, so that no other object ever has it."""

    def __init__(self, budget: Budget | None = None) -> None:
        self._budget = budget
        self._texts: dict[int, tuple[Any, bytes]] = {}
        self._keys: dict[int, tuple[Schema, tuple[tuple[str, bytes], ...]]] = {}
        self._types: dict[tuple[int, int], tuple[Schema, Schema, frozenset[str] | None]] = {}

    def spend(self, steps: int) -> None:
        if self._budget is not None:
            self._budget.spend(steps)

    def _text(self, value: Any) -> bytes:
        """The same for two values that are the same JSON, and for no others."""
        if id(value) not in self._texts:
            self.spend(1)
            text = _key(value)
            self._texts[id(value)] = (value, hashlib.sha256(text.encode()).digest())
            self.spend(len(text) // 64)
        return self._texts[id(value)][1]

    def key(self, schema: Schema) -> tuple[tuple[str, bytes], ...]:
        if id(schema) not in self._keys:
            self._keys[id(schema)] = (schema, tuple(sorted((k, self._text(v)) for k, v in schema.items())))
        return self._keys[id(schema)][1]

    def types(self, root: Schema, schema: Schema) -> frozenset[str] | None:
        """`json_types` of a schema of `root`'s."""
        key = (id(root), id(schema))
        if key not in self._types:
            self._types[key] = (root, schema, json_types(standalone(root, schema)))
        return self._types[key][2]


class _Budget:
    """The work one read may do (4c-2a ruling 1): shared by every position it unfolds. Past it, any value."""

    def __init__(self, work: Work | None = None) -> None:
        self.left = MAX_STEPS
        self.work = work or Work()

    def spend(self, n: int = 1) -> bool:
        self.left -= n
        return self.left >= 0


def _merged(ways: list[Way], work: Work) -> list[Way]:
    """Each way once: by the identity of its schemas, then by what they say."""
    if len(ways) > 1:
        ways = list({tuple(map(id, way)): way for way in ways}.values())
    if len(ways) > 1:
        ways = list({tuple(map(work.key, way)): way for way in ways}.values())
    return ways


def _product(left: list[Way], right: list[Way], budget: _Budget) -> list[Way] | None:
    """Every way of both: what one allows and the other allows too (a conjunction)."""
    if not budget.spend(len(left) * len(right)):
        return None
    held = len(right) * sum(map(len, left)) + len(left) * sum(map(len, right))
    budget.work.spend(len(left) * len(right) + held // 16)
    out = _merged([a + b for a in left for b in right], budget.work)
    return out if len(out) <= MAX_ALTERNATIVES else None


def _ways(root: Schema, schema: Any, depth: int, budget: _Budget) -> list[Way] | None:
    """The ways a value may match `schema`, each a conjunction of schemas with no union or `allOf` left on top. The
    schema around a union or an `allOf` is kept beside each branch, never overwritten by it."""
    if not budget.spend():
        return None
    s = _deref(root, schema)
    if s is None or depth > MAX_UNION_DEPTH:
        return None
    key = next((k for k in ("allOf", "anyOf", "oneOf") if k in s), None)
    if key is None:
        return [(s,)]
    options = s[key]
    if not isinstance(options, list) or not options:
        return None
    ways = _ways(root, {k: v for k, v in s.items() if k != key}, depth + 1, budget)
    if ways is None:
        return None
    if key == "allOf":  # every member applies
        for option in options:
            member = _ways(root, option, depth + 1, budget)
            ways = None if member is None else _product(ways, member, budget)
            if ways is None:
                return None
        return ways
    branches: list[Way] = []  # one of them applies
    for option in options:
        branch = _ways(root, option, depth + 1, budget)
        if branch is None:
            return None
        branches += branch
    return _product(ways, _merged(branches, budget.work), budget)


def _types(root: Schema, way: Way, work: Work) -> frozenset[str] | None:
    """The JSON types a value matching every schema of `way` may have; None: any."""
    out: frozenset[str] | None = None
    for schema in way:
        types = work.types(root, schema)
        if types is not None:
            out = types if out is None else meet(out, types)
    return out


def alternatives(root: Schema, schemas: Any, budget: _Budget | None = None) -> tuple[list[Way], bool] | None:
    """The ways a value matching every schema of `schemas` (one schema, or a conjunction) may match, and whether it may
    also be null. A way only null is dropped and counted as "may be null"; one no value matches (its types
    contradict) is dropped. A position that is only null gives no way and "may be null": its reader decides. None:
    unknown (a `$ref` that doesn't resolve, an alternative that isn't a schema, an empty union, past the bounds)."""
    budget = budget or _Budget()
    ways: list[Way] = [()]
    for schema in schemas if isinstance(schemas, tuple) else (schemas,):
        found = _ways(root, schema, 0, budget)
        ways = None if found is None else _product(ways, found, budget)  # type: ignore[assignment]
        if ways is None:
            return None
    out: list[Way] = []
    nulls = False
    for way in ways:
        types = _types(root, way, budget.work)
        if types is not None and not types:
            continue
        if types is not None and "null" in types:
            nulls = True
            if types == {"null"}:
                continue
            way = (*way, {"type": sorted(types - {"null"})})
        out.append(way)
    return out, nulls


def _step(root: Schema, way: Way, seg: str | int, work: Work) -> tuple[Way, bool] | PathError | None:
    """One way, one segment: the schemas there (all apply) and whether it may be absent; a PathError when this way
    can't hold it; None when it says nothing about it (any value). Object keywords (`properties`, `required`) speak only
    of objects, and `items` only of lists: a field is sure to be there only when the value is sure to be an object."""
    types = _types(root, way, work)
    if isinstance(seg, int):
        if types is not None and "array" not in types:
            return PathError(f"[{seg}] indexes a value that isn't a list")
        items = tuple(s["items"] for s in way if isinstance(s.get("items"), Mapping) and s["items"])
        return (items, True) if items else None  # the list may be shorter, or the value not a list
    if types is not None and "object" not in types:
        return PathError(f"`{seg}` reads a field of a value that isn't an object")
    surely_object = types == frozenset({"object"})
    declared = tuple(
        s["properties"][seg] for s in way if isinstance(s.get("properties"), Mapping) and seg in s["properties"]
    )
    if declared:
        required = any(isinstance(s.get("required"), list) and seg in s["required"] for s in way)
        return declared, not (required and surely_object)
    extra = tuple(
        s["additionalProperties"]
        for s in way
        if isinstance(s.get("additionalProperties"), Mapping) and s["additionalProperties"]
    )
    if extra:
        return extra, True
    if any(s.get("additionalProperties") is False for s in way):  # only a closed object rules the field out
        return PathError(f"there is no field `{seg}`")
    return None


def navigate(root: Any, path: Sequence[str | int], start: Any = None, work: Work | None = None) -> Resolved:
    """Follow a reference path through an output schema. Raises PathError for a field no alternative can hold.

    Alternatives are followed together, on the safe side (engine-core spec §4.3; 4c-2a ruling 1): the value may be
    anything one of them allows there; it may be missing when one of them may lack it; it is any value when one of them
    says nothing about it. What surrounds a union, and every member of an `allOf`, applies to each of its branches.
    With a `work` that has a budget, raises TooCostly when it runs out."""
    if not isinstance(root, Mapping):
        return Resolved(None, bool(path), missing=bool(path))
    budget = _Budget(work)
    frontier: list[Way] = [(root if start is None else start,)]
    missing = False
    for seg in path:
        found: list[Way] = []
        refused: PathError | None = None
        for position in frontier:
            unfolded = alternatives(root, position, budget)
            if unfolded is None:
                return Resolved(None, True, missing=True)
            ways, nullable = unfolded
            missing |= nullable  # a null value has no fields and no items
            for way in ways or [({"type": "null"},)]:  # only null: it refuses the read, as before
                step = _step(root, way, seg, budget.work)
                if step is None:
                    return Resolved(None, True, missing=True)
                if isinstance(step, PathError):
                    missing, refused = True, refused or step  # when the value is this way, it's missing
                    continue
                found.append(step[0])
                missing |= step[1]
        if not found:
            raise refused or PathError(f"there is no field `{seg}`")
        frontier = _merged(found, budget.work)
        if len(frontier) > MAX_ALTERNATIVES:
            return Resolved(None, True, missing=True)
    return _end(root, frontier, missing, budget)


def _inner(schema: Schema) -> Schema:
    """`schema` written inside another: only a root may hold `$schema`."""
    return {k: v for k, v in schema.items() if k != "$schema"} if "$schema" in schema else schema


def without_nested_dialects(schema: Schema) -> Schema:
    """A copy of `schema` whose subschemas name no `$schema`, which only a root may hold. Schema positions only: data
    (`default`, `const`, ...) is copied as is, and what isn't written as a schema is left for `unread` to say."""

    def inner(node: Any) -> Any:
        return below(_inner(node)) if isinstance(node, Mapping) else node

    def below(node: Schema) -> dict[str, Any]:
        out = dict(node)
        for key, value in node.items():
            if key in SCHEMA_ONE:
                out[key] = inner(value)
            elif key in SCHEMA_LIST and isinstance(value, list):
                out[key] = [inner(sub) for sub in value]
            elif key in SCHEMA_MAP and isinstance(value, Mapping):
                out[key] = {name: inner(sub) for name, sub in value.items()}
        return out

    return below(schema)


def _end(root: Schema, frontier: list[Way], missing: bool, budget: _Budget) -> Resolved:
    found: list[Way] = []
    nullable = False
    for position in frontier:
        known = tuple(s for s in position if _deref(root, s) is not None)
        if not known:  # a boolean schema, or one that doesn't resolve: any value, as before
            return Resolved(None, missing, missing=missing)
        unfolded = alternatives(root, known, budget)
        if unfolded is None:
            return Resolved(None, True, missing=True)
        ways, maybe_null = unfolded
        nullable |= maybe_null
        found += [way if len(way) == 1 else tuple(_inner(s) for s in way) for way in ways]
    if not found:  # only null: null is its value, as before
        return Resolved(standalone(root, {"type": "null"}), missing, missing=missing)
    unique = [way[0] if len(way) == 1 else {"allOf": list(way)} for way in _merged(found, budget.work)]
    merged = unique[0] if len(unique) == 1 else {"anyOf": [_inner(s) for s in unique]}
    return Resolved(standalone(root, merged), missing or nullable, missing=missing, nullable=nullable)


Obligation = Literal["optional", "nullable", "non_object"]


def _declared(root: Any, path: Sequence[str | int], start: Any, mode: Obligation, work: Work | None) -> tuple[int, ...]:
    """Positions in `path` of declared fields a read can fail at: one that may be absent (`optional`), null
    (`nullable`), or something other than an object (`non_object`: a scalar or a list beside an object, which has no
    fields to read).

    Every way of the value is followed (4c-2a ruling 1). A way that can't be an object, or a closed one without the
    field, lacks it. It stops where the schema stops describing the data: an open way that doesn't declare the field, a
    type it doesn't say, a list index, past the bounds. Data the schema doesn't declare carries no such promise, and
    needs no guard (spec §4.3)."""
    if not isinstance(root, Mapping):
        return ()
    budget = _Budget(work)
    frontier: list[Way] = [(root if start is None else start,)]
    out: list[int] = []
    for i, seg in enumerate(path):
        if isinstance(seg, int):
            break
        ways: list[Way] = []
        for position in frontier:
            unfolded = alternatives(root, position, budget)
            if unfolded is None:
                return tuple(out)
            ways += unfolded[0]
        fields: list[Way] = []
        absent = False
        for way in ways:
            types = _types(root, way, budget.work)
            if types is not None and "object" not in types:
                absent = True  # a scalar or a list here: no fields
                continue
            declared = tuple(
                s["properties"][seg] for s in way if isinstance(s.get("properties"), Mapping) and seg in s["properties"]
            )
            if not declared:
                if any(s.get("additionalProperties") is False for s in way):
                    absent = True  # closed without it
                    continue
                return tuple(out)  # open: undeclared from here
            fields.append(declared)
            required = any(isinstance(s.get("required"), list) and seg in s["required"] for s in way)
            absent |= not (required and types == frozenset({"object"}))
        if not fields:
            return tuple(out)
        if mode == "optional":
            flagged = absent
        else:
            flagged = False
            for field in fields:
                found = alternatives(root, field, budget)
                if found is None:
                    continue
                if mode == "nullable":
                    flagged |= found[1]
                else:
                    flagged |= any(
                        (t := _types(root, w, budget.work)) is not None and bool(t - {"object"}) for w in found[0]
                    )
        if flagged:
            out.append(i)
        frontier = _merged(fields, budget.work)
        if len(frontier) > MAX_ALTERNATIVES:
            return tuple(out)
    return tuple(out)


def declared_optional(
    root: Any, path: Sequence[str | int], start: Any = None, work: Work | None = None
) -> tuple[int, ...]:
    """Positions in `path` of fields the schema declares but that may be absent: CEL guards them with `has()`."""
    return _declared(root, path, start, "optional", work)


def declared_nullable(
    root: Any, path: Sequence[str | int], start: Any = None, work: Work | None = None
) -> tuple[int, ...]:
    """Positions in `path` of fields the schema declares may be null: CEL guards reads below them with `!= null`."""
    return _declared(root, path, start, "nullable", work)


def declared_non_object(
    root: Any, path: Sequence[str | int], start: Any = None, work: Work | None = None
) -> tuple[int, ...]:
    """Positions in `path` of fields the schema declares may be something other than an object (a scalar or a list,
    beside an object): CEL guards reads below them, `has()` included, with `type(x) == type({})`."""
    return _declared(root, path, start, "non_object", work)


def element_schema(schema: Schema | None, work: Work | None = None) -> Schema | None:
    """The item schema of a list schema, or None when unknown."""
    if schema is None:
        return None
    types = json_types(schema)
    if types is not None and "array" not in types:
        return None
    try:
        return navigate(schema, [0], None, work).schema
    except PathError:
        return None


def _steps(root: Schema, pointer: Sequence[str | int]) -> list[tuple[Schema, Schema]] | None:
    """For each pointer segment in a *config* schema: the subschema as written and after $ref resolution.
    None when the pointer leaves the schema."""
    out: list[tuple[Schema, Schema]] = []
    current: Schema = root
    for seg in pointer:
        base = _deref(root, _strip_null(current)[0])
        if base is None:
            return None
        if isinstance(seg, int):
            nxt = base.get("items")
        else:
            props = base.get("properties")
            if isinstance(props, Mapping) and seg in props:
                nxt = props[seg]
            else:
                extra = base.get("additionalProperties")
                nxt = extra if isinstance(extra, Mapping) else None
        if not isinstance(nxt, Mapping):
            return None
        resolved = _deref(root, nxt)
        if resolved is None:
            return None
        out.append((nxt, resolved))
        current = resolved
    return out


def target_schema(root: Any, pointer: Sequence[str | int]) -> Schema | None:
    """The schema a value written at `pointer` in a config must satisfy (nullability kept), or None if unknown."""
    if not isinstance(root, Mapping):
        return None
    if not pointer:
        return root
    steps = _steps(root, pointer)
    return standalone(root, steps[-1][1]) if steps else None


def literal_on_path(root: Any, pointer: Sequence[str | int]) -> bool:
    if not isinstance(root, Mapping):
        return False
    steps = _steps(root, pointer) or []
    return any(raw.get(LITERAL) is True or resolved.get(LITERAL) is True for raw, resolved in steps)


def contains_literal(root: Any, schema: Any, _seen: frozenset[str] = frozenset()) -> bool:
    """True when `schema` or anything nested in it must be written literally."""
    if not isinstance(root, Mapping) or not isinstance(schema, Mapping):
        return False
    if schema.get(LITERAL) is True:
        return True
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref not in _seen:
        if contains_literal(root, _deref(standalone(root, schema), {"$ref": ref}), _seen | {ref}):
            return True
    children: list[Any] = []
    props = schema.get("properties")
    if isinstance(props, Mapping):
        children += list(props.values())
    for key in ("items", "additionalProperties"):
        if isinstance(schema.get(key), Mapping):
            children.append(schema[key])
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        if isinstance(schema.get(key), list):
            children += schema[key]
    return any(contains_literal(root, child, _seen) for child in children)


def allowed_kinds(root: Any, pointer: Sequence[str | int]) -> frozenset[str] | None:
    if not isinstance(root, Mapping) or not pointer:
        return None
    steps = _steps(root, pointer)
    if not steps:
        return None
    raw, resolved = steps[-1]
    kinds = raw.get(KINDS, resolved.get(KINDS))
    return frozenset(kinds) if isinstance(kinds, list) else None


def _rename_refs(node: Any, names: Mapping[str, str]) -> Any:
    """Rewrite `#/$defs/<old>` to `#/$defs/<new>` in schema positions. Data (defaults, enums, ...) is copied as is."""
    if not isinstance(node, Mapping):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "$ref" and isinstance(value, str) and value.startswith(PREFIX) and value[len(PREFIX) :] in names:
            out[key] = PREFIX + names[value[len(PREFIX) :]]
        elif key in SCHEMA_ONE:
            out[key] = _rename_refs(value, names)
        elif key in SCHEMA_LIST and isinstance(value, list):
            out[key] = [_rename_refs(sub, names) for sub in value]
        elif key in SCHEMA_MAP and isinstance(value, Mapping):
            out[key] = {name: _rename_refs(sub, names) for name, sub in value.items()}
        else:
            out[key] = value
    return out


ROOT_ONLY = frozenset({"$defs", "$schema"})  # what a schema loses when it's written inside another


def moved(schema: Schema, prefix: str, defs: dict[str, Any]) -> dict[str, Any]:
    """A copy of `schema` to write inside another. Its definitions go to `defs`, the new root's, each under its name
    after `prefix`, and its `$ref`s follow them. It loses its `$schema`, which only a root may hold."""
    local = schema.get("$defs")
    names = {key: prefix + key for key in local} if isinstance(local, Mapping) else {}
    body: dict[str, Any] = _rename_refs({k: v for k, v in schema.items() if k not in ROOT_ONLY}, names)
    for key, sub in local.items() if isinstance(local, Mapping) else ():
        defs[names[key]] = _rename_refs(sub, names)
    return body


def object_schema(props: Mapping[str, Mapping[str, Any]], required: Sequence[str]) -> dict[str, Any]:
    """A closed object schema built from per-field schemas that may each carry their own `$defs`.
    Each field keeps its reference scope: its definitions move under a per-field name (`f<index>.<name>`) and its
    `$ref`s are rewritten to match, so two fields may both define `Item` differently."""
    defs: dict[str, Any] = {}
    out = closed_object({n: moved(s, f"f{i}.", defs) for i, (n, s) in enumerate(props.items())}, required)
    if defs:
        out["$defs"] = defs
    return out


def closed_object(fields: Mapping[str, Any], required: Sequence[str]) -> dict[str, Any]:
    return {"type": "object", "properties": fields, "required": list(required), "additionalProperties": False}


MAX_BUILT_PARTS: Final = 100_000  # of a type made of others: the largest a step type installed declares has 2,358
MAX_BUILT_DEPTH: Final = 64  # the nesting cap of the document itself (`graph.model.MAX_DEPTH`)
MAX_BUILT_TOTAL: Final = 1_000_000  # parts of every type one validation builds, together


class TooLarge(Exception):
    """A type that isn't built: past a limit itself, or (`in_all`) past what one validation builds."""

    def __init__(self, *, in_all: bool) -> None:
        super().__init__()
        self.in_all = in_all


class Size(NamedTuple):
    """How large a type is as it's written, which is what writing it inside another copies. Its definitions are counted
    apart: `object_schema` moves them to the new root, so they go no deeper with it."""

    parts: int  # subschemas, itself included
    depth: int  # the deepest one's level; itself: 1
    defs: int  # its definitions' subschemas
    defs_depth: int  # the deepest one's level in its definition

    @property
    def too_large(self) -> bool:
        return self.parts + self.defs > MAX_BUILT_PARTS or max(self.depth, 1 + self.defs_depth) > MAX_BUILT_DEPTH


ONE_PART: Final = Size(1, 1, 0, 0)


def holding(sizes: Iterable[Size]) -> Size:
    """The size of a schema that holds these, their definitions moved to its root."""
    parts, depth, defs, defs_depth = ONE_PART
    for size in sizes:
        parts, defs = parts + size.parts, defs + size.defs
        depth, defs_depth = max(depth, 1 + size.depth), max(defs_depth, size.defs_depth)
    return Size(parts, depth, defs, defs_depth)


def object_size(fields: Iterable[Size]) -> Size:
    """The size of what `object_schema` makes of fields of these sizes. Its `additionalProperties` is a part."""
    return holding([ONE_PART, *fields])


def _under(key: str, value: Any) -> Iterable[Any] | None:
    """The schemas the keyword `key` holds, or None when it holds data."""
    if key in SCHEMA_ONE:
        return (value,)
    if key in SCHEMA_LIST and isinstance(value, list):
        return value
    return value.values() if key in SCHEMA_MAP and isinstance(value, Mapping) else None


def _named(schema: Schema) -> tuple[str, ...]:
    """The definition `schema`'s own `$ref` names, if any."""
    ref = schema.get("$ref")
    return (ref[len(PREFIX) :],) if isinstance(ref, str) and ref.startswith(PREFIX) else ()


class _Walk(NamedTuple):
    """What schemas written side by side hold, as written."""

    parts: int
    depth: int
    refs: tuple[str, ...]  # the definitions they refer to, each once


class Sizes:
    """The size of each type that others are made of, so that one is measured before it's built, in the work of its
    fields; and how many parts may still be built, in all. Made for one validation.

    A type read from a schema comes with all of that schema's definitions. It takes along only those it reaches, by its
    `$ref`s and theirs in turn: those are measured, and copied.

    Each schema is walked once and known by identity, as is what each keyword of it holds: another read of a type gives,
    at most, a new root around the same. Each is kept here, so that no other object ever has its identity, and nothing
    changes a type once it's built or read. A walk goes no further than the limits."""

    def __init__(self) -> None:
        self._known: dict[tuple[Any, ...], tuple[Any, Any]] = {}
        self._left = MAX_BUILT_TOTAL

    def _once[T](self, key: tuple[Any, ...], held: Any, read: Callable[[], T]) -> T:
        """What `read` gives, read once for `key`, which holds the identity of `held`."""
        if key not in self._known:
            self._known[key] = (held, read())
        return self._known[key][1]  # type: ignore[no-any-return]

    def of(self, schema: Schema) -> Size:
        """The size of `carried(schema)`: exact up to the limits; past one, more than it."""
        return self._type(schema)[0]

    def carried(self, schema: Schema) -> Schema:
        """`schema` with only the definitions it reaches; as it is when it can't be built, being too large."""
        return self._type(schema)[1]

    def _type(self, schema: Schema) -> tuple[Size, Schema]:
        return self._once((id(schema),), schema, lambda: self._measured(schema))

    def _measured(self, schema: Schema) -> tuple[Size, Schema]:
        parts, depth = 1, 1
        refs = dict.fromkeys(_named(schema))
        for key, value in schema.items():
            if key != "$defs" and _under(key, value) is not None:
                below = self._below(key, value)
                parts, depth = parts + below.parts, max(depth, 1 + below.depth)
                refs |= dict.fromkeys(below.refs)
        defs = schema.get("$defs")
        if not isinstance(defs, Mapping):
            return Size(parts, depth, 0, 0), schema
        names = tuple(refs)
        found, reached = self._once((names, id(defs)), defs, lambda: self._reached(names, defs))
        size = Size(parts, depth, found.parts, found.depth)
        if size.too_large or reached is None or len(reached) == len(defs):
            return size, schema
        rest = {k: v for k, v in schema.items() if k != "$defs"}
        return size, {**rest, "$defs": reached} if reached else rest

    def _reached(self, names: tuple[str, ...], defs: Mapping[str, Any]) -> tuple[_Walk, dict[str, Any] | None]:
        """The definitions that `names` lead to, and what they hold. It stops once they can't be built, past a
        limit of a type or past what is left in all, with None for the definitions: some weren't reached."""
        parts, depth = 0, 0
        reached: dict[str, Any] = {}
        pending = list(reversed(names))
        while pending:
            name = pending.pop()
            if name in reached or name not in defs:
                continue
            reached[name] = defs[name]
            below = self._below("items", defs[name])  # one schema
            parts, depth = parts + below.parts, max(depth, below.depth)
            if parts > min(MAX_BUILT_PARTS, self._left) or depth >= MAX_BUILT_DEPTH:
                return _Walk(parts, depth, ()), None
            pending += reversed(below.refs)
        return _Walk(parts, depth, ()), reached

    def _below(self, key: str, value: Any) -> _Walk:
        """What the keyword `key` holds."""
        return self._once((id(value), key in SCHEMA_ONE), value, lambda: self._walk(_under(key, value) or ()))

    def _walk(self, schemas: Iterable[Any]) -> _Walk:
        parts, depth = 0, 0
        refs: dict[str, None] = {}
        pending = [(schema, 1) for schema in schemas]
        while pending:
            node, level = pending.pop()
            parts, depth = parts + 1, max(depth, level)
            if parts > MAX_BUILT_PARTS or level > MAX_BUILT_DEPTH:
                break  # over a limit already: the rest changes nothing
            if not isinstance(node, Mapping):
                continue
            refs |= dict.fromkeys(_named(node))
            for key, value in node.items():
                known = self._known.get((id(value), key in SCHEMA_ONE))
                if known is not None:
                    parts, depth = parts + known[1].parts, max(depth, level + known[1].depth)
                    refs |= dict.fromkeys(known[1].refs)
                else:
                    pending += [(sub, level + 1) for sub in _under(key, value) or ()]
        return _Walk(parts, depth, tuple(refs))

    def take(self, size: Size) -> None:
        """Counts a type about to be built, or raises TooLarge: it isn't built then, and counts for nothing."""
        parts = size.parts + size.defs
        if size.too_large or parts > self._left:
            raise TooLarge(in_all=not size.too_large)
        self._left -= parts

    def build(self, props: Mapping[str, Mapping[str, Any]], required: Sequence[str]) -> dict[str, Any]:
        """`object_schema` of what each field carries. Raises TooLarge, with nothing copied, as `take` does."""
        self.take(object_size(self.of(schema) for schema in props.values()))
        return object_schema({name: self.carried(schema) for name, schema in props.items()}, required)


def parts(schema: Schema) -> int:
    """Every subschema of `schema` as written, itself and `$defs` included; past MAX_BUILT_PARTS, more than it."""
    return Sizes()._walk([schema]).parts


def widen(schema: Schema | None, default: Any, budget: Budget) -> Schema | None:
    """What a reference with a default can produce. When the default itself satisfies the referenced schema, that
    schema still describes every outcome. Otherwise the default adds an *open* alternative of its JSON type, so
    fields of the referenced schema (required ones included) become possibly missing, as they are when the default
    is used. Raises as `schema_check.fits` does."""
    if schema is None or fits(schema, default, budget):
        return schema
    kind = literal_type(default)
    out: dict[str, Any] = {"anyOf": [{k: v for k, v in schema.items() if k not in ROOT_ONLY}, {"type": kind}]}
    if "$defs" in schema:
        out["$defs"] = schema["$defs"]
    return out
