# SPDX-License-Identifier: Apache-2.0
"""Where a JSON Schema puts sensitive values (`x-sensitive`), read without running anything on the data: behind local
`$ref`s, in any branch of `anyOf`, `oneOf` or `allOf` (sensitive in one branch, sensitive in all), under any
`patternProperties` schema of its object (no regex runs: over-marking, never a leak), at a tuple's position
(`prefixItems`); a map whose keys are sensitive (`propertyNames`) is sensitive whole.

The projection and the run's input read back redact with it (`engine.runtime.projection`), the strings at those
positions join the run tree's secret index, and publish checks literals with it. A position the schema doesn't declare
isn't sensitive.

A caller bounds a reader's work with `spend`, which is told every schema come to, a value's or its parent's; what it
raises passes through, and there is no answer. Without it a reader has no bound: for schemas Dewpoint trusts."""

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from functools import cached_property
from typing import Any

from dewpoint.engine.handles import escape, tokens
from dewpoint.engine.schema_refs import PREFIX, subschemas

SENSITIVE = "x-sensitive"
SECRET_INDEX_LIMIT = "secret_index_limit"  # noqa: S105 - a code: as core.claims.secret_index's (a test keeps them equal)
MIN_SECRET = 4  # a secret's characters, at least: shorter values would match ordinary text ("1", "yes") everywhere
_MAX_DEPTH = 64  # a schema that refers to itself ends here


Part = str | int
Spend = Callable[[int], object]  # told how many schemas were come to; what it raises stops the reader


def resolve(root: Mapping[str, Any], ref: str) -> Any:
    """A local JSON pointer (`#/$defs/Name`); anything else resolves to nothing (schemas are local-only, spec §4.1)."""
    if not ref.startswith("#/"):
        return None
    node: Any = root
    for part in ref[2:].split("/"):
        node = node.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(node, Mapping) else None
    return node


class Root:
    """A root schema, and what its references name: following one takes its length, so each place that holds one is
    looked up once. Made for one call of a reader, or for several that read the same schema while it doesn't change."""

    __slots__ = ("_named", "schema")

    def __init__(self, schema: Mapping[str, Any]) -> None:
        self.schema = schema
        # by the identity of the schema holding the reference, which is kept here so that no other object has it
        self._named: dict[int, tuple[Mapping[str, Any], Any]] = {}

    @classmethod
    def of(cls, root: "Mapping[str, Any] | Root") -> "Root":
        return root if isinstance(root, Root) else cls(root)

    def named(self, holder: Mapping[str, Any], ref: str) -> Any:
        """What `ref`, the reference of `holder`, names."""
        known = self._named.get(id(holder))
        if known is None:
            known = self._named[id(holder)] = (holder, resolve(self.schema, ref))
        return known[1]


type AnyRoot = Mapping[str, Any] | Root


class Roots:
    """The `Root` of each schema read, for many calls that read the same few: known by identity, and kept."""

    def __init__(self) -> None:
        self._known: dict[int, Root] = {}

    def of(self, schema: Mapping[str, Any]) -> Root:
        return self._known.setdefault(id(schema), Root(schema))


def _same_value(schema: Mapping[str, Any], root: Root) -> Iterator[Any]:
    """The schemas `schema` applies to the value it describes itself: its `$ref`'s, then its branches."""
    ref = schema.get("$ref")
    if isinstance(ref, str):
        yield root.named(schema, ref)
    for key in ("anyOf", "oneOf", "allOf"):
        subs = schema.get(key)
        yield from subs if isinstance(subs, list) else ()


def expand(schema: Any, root: AnyRoot, depth: int = 0) -> list[Mapping[str, Any]]:
    """`schema` and everything it stands for: its `$ref` followed, its `anyOf`/`oneOf`/`allOf` branches expanded. A
    schema reached by several paths is there once for each: a reader of marks uses `applying`, which gives it once."""
    if not isinstance(schema, Mapping) or depth > _MAX_DEPTH:
        return []
    out: list[Mapping[str, Any]] = [schema]
    root = Root.of(root)
    for sub in _same_value(schema, root):
        out += expand(sub, root, depth + 1)
    return out


def _follow(schema: Any, root: Root, depth: int, out: dict[int, Mapping[str, Any]], followed: dict[int, int]) -> int:
    """Adds what `expand` gives for `schema` to `out`, and says how many schemas it came to, those that gave nothing
    included. `followed`: the smallest depth each was followed from, to the end."""
    if not isinstance(schema, Mapping) or depth > _MAX_DEPTH:
        return 1
    if followed.get(id(schema), depth + 1) <= depth:
        return 1  # all it leads to from here is in `out`; from a smaller depth it would lead further
    out.setdefault(id(schema), schema)
    visits = 1
    for sub in _same_value(schema, root):
        visits += _follow(sub, root, depth + 1, out, followed)
    followed[id(schema)] = depth
    return visits


def _applied(schemas: Iterable[Any], root: AnyRoot) -> tuple[list[Mapping[str, Any]], int]:
    """`applying`, and how many schemas it came to."""
    root = Root.of(root)
    out: dict[int, Mapping[str, Any]] = {}
    followed: dict[int, int] = {}
    visits = 0
    for schema in schemas:
        visits += _follow(schema, root, 0, out, followed)
    return list(out.values()), visits


def applying(schemas: Iterable[Any], root: AnyRoot, spend: Spend | None = None) -> list[Mapping[str, Any]]:
    """What `expand` gives for each of `schemas`, together, in its order, but each schema object once, where it first
    comes: the work is in the number of schemas, not of the paths that lead to them."""
    found, visits = _applied(schemas, root)
    if spend is not None:
        spend(visits)
    return found


def once(schemas: Iterable[Any]) -> list[Any]:
    """Each schema object once, where it first comes. By identity: two that are equal are two."""
    return list({id(s): s for s in schemas}.values())


def patterns(branch: Mapping[str, Any]) -> list[Any]:
    """Every `patternProperties` schema, matched or not: no regex runs on data in the workflow, so a sensitive
    pattern redacts every key's value in its object, declared keys included (over-redaction, never a leak)."""
    patterns = branch.get("patternProperties")
    return list(patterns.values()) if isinstance(patterns, Mapping) else []


def map_values(branches: list[Mapping[str, Any]]) -> list[Any]:
    """The schemas that may govern an undeclared key's value: `additionalProperties` and every pattern, each
    once."""
    out: list[Any] = []
    for b in branches:
        if isinstance(b.get("additionalProperties"), Mapping):
            out.append(b["additionalProperties"])
        out.extend(patterns(b))
    return once(out)


def children(branches: list[Mapping[str, Any]], key: str) -> list[Any]:
    """The schemas that may govern `key`'s value. JSON Schema applies a declared property and every matching pattern
    together; `additionalProperties` only to keys neither covers. Each schema once: a type applied twice to the same
    data would otherwise be carried twice, then four times a level further down, and so on."""
    out: list[Any] = []
    for b in branches:
        props = b.get("properties")
        if isinstance(props, Mapping) and key in props:
            out += [props[key], *patterns(b)]
        else:
            out += map_values([b])
    return once(out)


def elements(branches: list[Mapping[str, Any]], index: int) -> list[Any]:
    """The schemas that may govern a list's element `index`: its tuple position (`prefixItems`), and `items`, each
    once, as `children`."""
    out: list[Any] = [b["items"] for b in branches if isinstance(b.get("items"), Mapping)]
    for b in branches:
        prefix = b.get("prefixItems")
        if isinstance(prefix, list) and index < len(prefix):
            out.append(prefix[index])
    return once(out)


def _keys(branches: list[Mapping[str, Any]], root: AnyRoot) -> tuple[bool, int]:
    """`keys_sensitive`, and how many schemas it came to."""
    names = [b["propertyNames"] for b in branches if isinstance(b.get("propertyNames"), Mapping)]
    found, visits = _applied(names, root)
    return any(n.get(SENSITIVE) is True for n in found), len(branches) + visits


def keys_sensitive(branches: list[Mapping[str, Any]], root: AnyRoot, spend: Spend | None = None) -> bool:
    marked, visits = _keys(branches, root)
    if spend is not None:
        spend(visits)
    return marked


class Place:
    """The schemas that govern a value, and what they say of it. `Places` makes them. `read` and `keys_read` are how
    many schemas each reading came to: the same for the same schemas, whoever reads them and whatever is remembered."""

    def __init__(self, schemas: list[Any], root: Root, has_parts: bool, spend: Spend | None = None) -> None:
        branches, self.read = _applied(schemas, root)
        if spend is not None:
            spend(self.read)
        self.schemas = schemas  # kept: `Places` knows a place by their identities
        self.branches = branches if has_parts else []  # nothing asks a value without parts for more than its mark
        self.marked = any(b.get(SENSITIVE) is True for b in branches)
        self.kept = False  # whether `Places` remembers it
        self._root = root
        self._spend = spend

    @cached_property
    def _names(self) -> tuple[bool, int]:
        marked, visits = _keys(self.branches, self._root)
        if self._spend is not None:
            self._spend(visits)
        return marked, visits

    @property
    def keys_marked(self) -> bool:
        return self._names[0]

    @property
    def keys_read(self) -> int:
        return self._names[1]

    def _properties(self) -> Iterator[Mapping[str, Any]]:
        found = (b.get("properties") for b in self.branches)
        return (props for props in found if isinstance(props, Mapping))

    @cached_property
    def declared(self) -> frozenset[Any]:
        """The names a branch declares: every other name's value is governed by the same schemas."""
        return frozenset().union(*self._properties())

    @cached_property
    def positions(self) -> int:
        """The length of the longest tuple: every element past it is governed by the same schemas."""
        found = (b.get("prefixItems") for b in self.branches)
        return max((len(prefix) for prefix in found if isinstance(prefix, list)), default=0)

    def size(self) -> int:
        """What remembering it takes, in entries: its schemas, its branches and the names they declare."""
        return _PLACE + len(self.schemas) + len(self.branches) + sum(map(len, self._properties()))


MAX_PLACES_KEPT = 400_000  # entries the places of one call may take: a few tens of MB at most
_PLACE = 8  # the entries a place takes however few its schemas, and
EDGE = 4  # those of a way from one to another


class Places:
    """The places one call of a reader meets, each read once: values the same schemas govern (a list's elements, a
    map's undeclared names, a type that holds itself) share it, so a value costs a lookup and not a reading of its
    schemas. Made for one call, and dropped with it. Past MAX_PLACES_KEPT entries a new place isn't remembered: it
    is read again for each value there, with the same answer. What is remembered stays: a place's identity stands for
    it. `spend` is told what is read, and for a way down that isn't remembered every schema of the place above."""

    def __init__(self, root: AnyRoot) -> None:
        self._root = Root.of(root)
        self._left = MAX_PLACES_KEPT
        # by whether the value has parts, and the schemas' identities
        self._known: dict[tuple[int, ...], Place] = {}
        # by the place above, the name or position, and whether the value has parts; None: any name not declared. Both
        # ends are in `_known`. Held here and not by the place, which would make a cycle of a type that holds itself
        self._below: dict[tuple[int, Part | None, bool], Place] = {}

    def keeps(self, entries: int) -> bool:
        """Whether there is room to remember that much more, which is then taken."""
        if entries > self._left:
            return False
        self._left -= entries
        return True

    def at(self, schemas: list[Any], value: Any, spend: Spend | None = None) -> Place:
        """The place these schemas govern, in this order, for `value`. `spend`: as `applying`'s, if they're read."""
        has_parts = isinstance(value, dict | list)
        ids = (has_parts, *map(id, schemas))
        found = self._known.get(ids)
        if found is None:
            found = Place(schemas, self._root, has_parts, spend)
            if self.keeps(found.size()):
                found.kept = True
                self._known[ids] = found
        return found

    def key(self, place: Place, name: str, value: Any, spend: Spend | None = None) -> Place:
        """The place of `value`, `name`'s in a value at `place`."""
        edge = None
        if place.kept:
            edge = (id(place), name if name in place.declared else None, isinstance(value, dict | list))
            if (found := self._below.get(edge)) is not None:
                return found
        if spend is not None:
            spend(len(place.branches))
        return self._reached(edge, children(place.branches, name), value, spend)

    def element(self, place: Place, index: int, value: Any, spend: Spend | None = None) -> Place:
        """The place of `value`, a list's element."""
        edge = None
        if place.kept:
            edge = (id(place), min(index, place.positions), isinstance(value, dict | list))
            if (found := self._below.get(edge)) is not None:
                return found
        if spend is not None:
            spend(len(place.branches))
        return self._reached(edge, elements(place.branches, index), value, spend)

    def _reached(
        self, edge: tuple[int, Part | None, bool] | None, schemas: list[Any], value: Any, spend: Spend | None
    ) -> Place:
        """`edge`: the way there, None when the place above isn't remembered."""
        found = self.at(schemas, value, spend)
        if edge is not None and found.kept and self.keeps(EDGE):
            self._below[edge] = found
        return found


def holds_mark(*schemas: Any, spend: Spend | None = None) -> bool:
    """Whether a mark is written anywhere in `schemas`, places nothing reads included: without one, no reader finds
    any. Linear in what is written: `spend` is told each object and list, keywords' own values included."""
    seen: set[int] = set()
    stack = list(schemas)
    while stack:
        node = stack.pop()
        if not isinstance(node, Mapping | list) or id(node) in seen:
            continue
        seen.add(id(node))
        if spend is not None:
            spend(1)
        if isinstance(node, Mapping):
            if node.get(SENSITIVE) is True:
                return True
            stack += node.values()
        else:
            stack += node
    return False


class _Holes:
    """The holes at or under a place, by the next part of their pointers, as it's written there."""

    __slots__ = ("here", "under")

    def __init__(self) -> None:
        self.here = False
        self.under: dict[str, _Holes] = {}

    def below(self, part: Part) -> "_Holes | None":
        return self.under.get(escape(part)) if self.under else None


def _holes_of(pointers: Collection[str]) -> _Holes | None:
    if not pointers:
        return None
    top = _Holes()
    for pointer in pointers:
        first, *parts = pointer.split("/")
        if first:
            continue  # no pointer: a place's starts with "/", but for the root's, which is empty
        at = top
        for part in parts:
            at = at.under.setdefault(part, _Holes())
        at.here = True
    return top


def _holes_only(value: Any, holes: _Holes | None) -> bool:
    """Whether everything in `value` stands in for a hole: nothing there is written as a literal."""
    if holes is None:
        return False
    if holes.here:
        return True
    if isinstance(value, dict) and value:
        return all(_holes_only(v, holes.below(k)) for k, v in value.items())
    if isinstance(value, list) and value:
        return all(_holes_only(v, holes.below(i)) for i, v in enumerate(value))
    return False


class _Found:
    """The places a walk reports. Where it is stays a list of parts (`path`) until then: a place repeats every name
    above it, so writing one for each value could cost far more than the value holds. One reported is paid for by its
    length, a step for each 8 characters, before it's written."""

    def __init__(self, places: Places, spend: Spend | None) -> None:
        self.places, self.spend = places, spend
        self.path: list[Part] = []
        self.pointers: list[str] = []

    def report(self) -> None:
        if self.spend is not None:
            self.spend(sum(1 + (len(p) if isinstance(p, str) else len(str(p))) for p in self.path) // 8)
        self.pointers.append("".join("/" + escape(part) for part in self.path))

    def look(self, value: Any, place: Place, holes: _Holes | None) -> None:
        if holes is not None and holes.here:
            return
        keyed = isinstance(value, dict) and place.keys_marked  # its keys are written, whatever its values
        if (place.marked and not _holes_only(value, holes)) or keyed:
            self.report()
        elif isinstance(value, dict):
            for key, child in value.items():
                self.path.append(key)
                self.look(child, self.places.key(place, key, child, self.spend), holes and holes.below(key))
                self.path.pop()
        elif isinstance(value, list):
            for index, child in enumerate(value):
                self.path.append(index)
                self.look(child, self.places.element(place, index, child, self.spend), holes and holes.below(index))
                self.path.pop()


def _marked(
    value: Any, schemas: list[Any], root: AnyRoot, holes: Collection[str] = (), spend: Spend | None = None
) -> list[str]:
    """The pointers of the marked parts of a value that `schemas` govern: `marked_positions`."""
    places = Places(root)
    found = _Found(places, spend)
    found.look(value, places.at(schemas, value, spend), _holes_of(holes))
    return found.pointers


def marked_positions(
    value: Any,
    schema: Mapping[str, Any],
    root: AnyRoot | None = None,
    holes: Collection[str] = (),
    *,
    spend: Spend | None = None,
) -> list[str]:
    """The pointers of `value`'s parts, null and empty ones included, that the schema marks sensitive (`x-sensitive`,
    or a map whose keys are), in document order. An undeclared key follows the schemas that govern it, and isn't
    sensitive for that alone: this is what a workflow author wrote, checked at publish (§3.8). `root` resolves `$ref`s
    (the schema by default). `holes`: pointers where no literal stands (a value envelope, checked where it's
    resolved), skipped, and so is a marked part made only of them."""
    resolve_in = Root.of(schema if root is None else root)
    if not holds_mark(schema, resolve_in.schema, spend=spend):
        return []
    return _marked(value, [schema], resolve_in, holes, spend)


def _step(branches: list[Mapping[str, Any]], part: Part, spend: Spend | None) -> list[Any]:
    """The schemas that may govern the part `part` of a value the branches govern."""
    if spend is not None:
        spend(len(branches))
    return elements(branches, part) if isinstance(part, int) else children(branches, part)


def is_marked(
    schema: Mapping[str, Any],
    path: tuple[Part, ...],
    root: AnyRoot | None = None,
    *,
    spend: Spend | None = None,
) -> bool:
    """Whether the position at `path` lies at or under a part the schema marks sensitive."""
    resolve_in = Root.of(schema if root is None else root)
    schemas: list[Any] = [schema]
    for depth in range(len(path) + 1):
        branches = applying(schemas, resolve_in, spend)
        if any(b.get(SENSITIVE) is True for b in branches) or (
            depth < len(path) and keys_sensitive(branches, resolve_in, spend)
        ):
            return True
        if depth == len(path):
            return False
        schemas = _step(branches, path[depth], spend)
    return False


def _schemas_at(
    schema: Mapping[str, Any], path: tuple[Part, ...], root: AnyRoot, spend: Spend | None = None
) -> list[Any]:
    """The schemas that may govern the value at `path`, navigated as `is_marked` navigates."""
    root = Root.of(root)
    schemas: list[Any] = [schema]
    for part in path:
        schemas = _step(applying(schemas, root, spend), part, spend)
    return schemas


def all_elements(branches: list[Mapping[str, Any]]) -> list[Any]:
    """The schemas of any element of a list: `items` and every tuple position, once for each branch that
    holds it (a stored schema is written from this list, `graph.validate`)."""
    out: list[Any] = [b["items"] for b in branches if isinstance(b.get("items"), Mapping)]
    for b in branches:
        prefix = b.get("prefixItems")
        out += prefix if isinstance(prefix, list) else []
    return out


def _values(branches: list[Mapping[str, Any]]) -> list[Any]:
    """The schemas of any key's value of a map: every property, a pattern, `additionalProperties`."""
    out: list[Any] = map_values(branches)
    for b in branches:
        props = b.get("properties")
        out += list(props.values()) if isinstance(props, Mapping) else []
    return out


def _nested(branches: list[Mapping[str, Any]]) -> list[Any]:
    """The schemas of a value's parts: an element's or a key's value's."""
    return _values(branches) + all_elements(branches)


def may_hold_marked(
    schema: Mapping[str, Any],
    path: tuple[Part, ...],
    root: AnyRoot | None = None,
    *,
    spend: Spend | None = None,
) -> bool:
    """Whether a value written at `path` may put something at a part the schema marks: the position lies at or under a
    marked part, or a part of it may be marked (a property, a pattern, `additionalProperties`, `items`, a tuple
    position, a union's branch, a local `$ref`, sensitive keys)."""
    resolve_in = Root.of(schema if root is None else root)
    if is_marked(schema, path, resolve_in, spend=spend):
        return True
    seen: set[int] = set()
    schemas = _schemas_at(schema, path, resolve_in, spend)
    while schemas:  # one level of the value further down each time
        seen.update(map(id, schemas))
        branches = applying(schemas, resolve_in, spend)
        if any(b.get(SENSITIVE) is True for b in branches) or keys_sensitive(branches, resolve_in, spend):
            return True
        inside = _nested(branches)
        if spend is not None:
            spend(len(branches) + len(inside))
        schemas = [s for s in once(inside) if id(s) not in seen]
    return False


def marked_positions_at(
    value: Any,
    schema: Mapping[str, Any],
    path: tuple[str | int, ...],
    root: AnyRoot | None = None,
    *,
    spend: Spend | None = None,
) -> list[str]:
    """`marked_positions` of a value written at `path` of the schema's instances, relative to it, navigated as
    `is_marked` navigates: never through one resolved subschema, which a tuple position or a union's branches defeat.
    Whether the position itself is marked is `is_marked`'s question."""
    resolve_in = Root.of(schema if root is None else root)
    return _marked(value, _schemas_at(schema, path, resolve_in, spend), resolve_in, spend=spend)


_ONE = ("items", "additionalProperties", "propertyNames")
_NAMED = ("properties", "patternProperties", "$defs")
_LISTED = ("prefixItems", "anyOf", "oneOf", "allOf")
_DEFS = "#/$defs/"


def _reduced(schema: Any, spend: Spend | None) -> dict[str, Any]:
    """The keywords this module reads, and nothing else. A subschema that isn't an object says nothing here: `{}`."""
    if spend is not None:
        spend(1)
    out: dict[str, Any] = {}
    if not isinstance(schema, Mapping):
        return out
    if schema.get(SENSITIVE) is True:
        out[SENSITIVE] = True
    if isinstance(schema.get("$ref"), str):
        out["$ref"] = schema["$ref"]
    for key in _ONE:
        if isinstance(schema.get(key), Mapping):
            out[key] = _reduced(schema[key], spend)
    for key in _NAMED:
        if isinstance(schema.get(key), Mapping):
            out[key] = {str(name): _reduced(sub, spend) for name, sub in schema[key].items()}
    for key in _LISTED:
        if isinstance(schema.get(key), list):
            out[key] = [_reduced(sub, spend) for sub in schema[key]]
    return out


def _refs(node: Any) -> list[str]:
    if isinstance(node, list):
        return [ref for sub in node for ref in _refs(sub)]
    if not isinstance(node, Mapping):
        return []
    return [
        ref for key, sub in node.items() for ref in ([sub] if key == "$ref" and isinstance(sub, str) else _refs(sub))
    ]


def marking(schema: Mapping[str, Any], *, spend: Spend | None = None) -> dict[str, Any]:
    """`schema` reduced to where it puts sensitive values: redacting with the result redacts as with `schema`. Its
    structure stays (every property, position and branch, emptied of what describes a value), with the definitions it
    still refers to. A schema whose `$ref` points anywhere but at a definition is returned as it is."""
    out = _reduced(schema, spend)
    defs = out.pop("$defs", {})
    kept: dict[str, Any] = {}
    pending = _refs(out)
    while pending:
        ref = pending.pop()
        name = ref[len(_DEFS) :]
        if not ref.startswith(_DEFS) or "/" in name:
            return dict(schema)
        name = name.replace("~1", "/").replace("~0", "~")
        if name in defs and name not in kept:
            kept[name] = defs[name]
            pending += _refs(defs[name])
    if kept:
        out["$defs"] = {name: kept[name] for name in sorted(kept)}
    return out


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if len(value) >= MIN_SECRET else []
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in (*_strings(k), *_strings(v))]
    if isinstance(value, list):
        return [t for v in value for t in _strings(v)]
    return []


def strings_at(value: Any, pointers: Iterable[str]) -> list[str]:
    """The strings of MIN_SECRET characters or more, keys included, that `value` holds at `pointers`, sorted."""
    out: set[str] = set()
    for pointer in pointers:
        found: Any = value
        for token in tokens(pointer):
            found = found[int(token)] if isinstance(found, list) else found[token]
        out.update(_strings(found))
    return sorted(out)


def marked_strings(value: Any, schema: Mapping[str, Any], *, spend: Spend | None = None) -> list[str]:
    """The strings of MIN_SECRET characters or more, keys included, that `value` holds where `schema` marks it
    sensitive, sorted: what the run tree's secret index takes, so text that repeats one is masked where a run is
    shown. A position the schema doesn't declare doesn't count."""
    return strings_at(value, marked_positions(value, schema, spend=spend))


_SAME_VALUE = frozenset({"anyOf", "oneOf", "allOf"})  # what `expand` follows, beside `$ref`
_FOLLOWED = _SAME_VALUE | {
    "properties", "patternProperties", "additionalProperties", "items", "prefixItems", "propertyNames",
}  # fmt: skip


def _subschemas(schema: Mapping[str, Any]) -> Iterator[tuple[str, Any]]:
    """`subschemas`, and those of an older draft's keywords, which mean nothing in the draft in use."""
    yield from subschemas(schema)
    for key in ("definitions", "dependencies"):
        named = schema.get(key)
        for name, sub in named.items() if isinstance(named, Mapping) else ():
            yield f"/{key}/{name}", sub
    if "additionalItems" in schema:
        yield "/additionalItems", schema["additionalItems"]


def unread_marks(schema: Mapping[str, Any]) -> tuple[list[tuple[str, str]], bool]:
    """Where a schema whose `$ref`s all resolve holds a mark this module doesn't read: the pointer and the name of
    each keyword it doesn't follow, the outermost, with a mark under it or behind a `$ref` there; and whether a mark
    lies deeper than `expand` goes. An older draft's keywords count: nothing reads them, nor checks their `$ref`s. A
    definition nothing refers to describes no value: its own mark isn't missed. Of a `propertyNames` schema only what
    describes the key itself is read."""
    nodes: list[tuple[Mapping[str, Any], str]] = [(schema, "")]  # every subschema, with its pointer
    under: list[list[tuple[str, int]]] = []  # for each, its subschemas: the keyword, the subschema's index
    defs: dict[str, int] = {}
    for index, (node, path) in enumerate(nodes):  # grows as it's read
        under.append([])
        for suffix, sub in _subschemas(node):
            if not isinstance(sub, Mapping):
                continue
            _, keyword, *name = suffix.split("/", 2)
            if index == 0 and keyword == "$defs":
                defs[name[0]] = len(nodes)
            under[index].append((keyword, len(nodes)))
            nodes.append((sub, "/".join((path, keyword, *map(escape, name)))))
    same: list[list[int]] = []  # what `expand` adds to each
    above: list[list[int]] = [[] for _ in nodes]
    for index, (node, _) in enumerate(nodes):
        ref = node.get("$ref")
        target = defs.get(ref[len(PREFIX) :]) if isinstance(ref, str) and ref.startswith(PREFIX) else None
        behind = [target] if target is not None else []
        same.append([sub for keyword, sub in under[index] if keyword in _SAME_VALUE] + behind)
        for sub in [sub for keyword, sub in under[index] if keyword != "$defs"] + behind:
            above[sub].append(index)

    def closure(start: list[int], edges: list[list[int]]) -> set[int]:
        found, stack = set(start), list(start)
        while stack:
            new = set(edges[stack.pop()]) - found
            found |= new
            stack += new
        return found

    holding = closure([i for i, (node, _) in enumerate(nodes) if node.get(SENSITIVE) is True], above)
    names = closure([sub for subs in under for keyword, sub in subs if keyword == "propertyNames"], same)
    unread: dict[tuple[str, str], None] = {}
    stack = [0]
    while stack:
        index = stack.pop()
        followed = _SAME_VALUE if index in names else _FOLLOWED
        for keyword, sub in under[index]:
            if keyword == "$defs" or keyword in followed:
                stack.append(sub)
            elif sub in holding:
                unread[f"{nodes[index][1]}/{keyword}", keyword] = None
    level = {0, *(sub for subs in under for keyword, sub in subs if keyword in _FOLLOWED - _SAME_VALUE)}
    for _ in range(_MAX_DEPTH + 1):  # each step, one further than `expand` was
        level = {sub for index in level for sub in same[index]}
    return sorted(unread), not level.isdisjoint(holding)
