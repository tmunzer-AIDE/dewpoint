# SPDX-License-Identifier: Apache-2.0
"""Where a JSON Schema puts sensitive values (`x-sensitive`), read without running anything on the data: behind local
`$ref`s, in any branch of `anyOf`, `oneOf` or `allOf` (sensitive in one branch, sensitive in all), under any
`patternProperties` schema of its object (no regex runs: over-marking, never a leak), at a tuple's position
(`prefixItems`); a map whose keys are sensitive (`propertyNames`) is sensitive whole.

The projection and the run's input read back redact with it (`engine.runtime.projection`), the strings at those
positions join the run tree's secret index, and publish checks literals with it. A position the schema doesn't declare
isn't sensitive."""

from collections.abc import Collection, Iterator, Mapping
from typing import Any

from dewpoint.engine.handles import escape, tokens
from dewpoint.engine.schema_refs import PREFIX, subschemas

SENSITIVE = "x-sensitive"
SECRET_INDEX_LIMIT = "secret_index_limit"  # noqa: S105 - a code: as core.claims.secret_index's (a test keeps them equal)
MIN_SECRET = 4  # a secret's characters, at least: shorter values would match ordinary text ("1", "yes") everywhere
_MAX_DEPTH = 64  # a schema that refers to itself ends here


Part = str | int


def resolve(root: Mapping[str, Any], ref: str) -> Any:
    """A local JSON pointer (`#/$defs/Name`); anything else resolves to nothing (schemas are local-only, spec §4.1)."""
    if not ref.startswith("#/"):
        return None
    node: Any = root
    for part in ref[2:].split("/"):
        node = node.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(node, Mapping) else None
    return node


def expand(schema: Any, root: Mapping[str, Any], depth: int = 0) -> list[Mapping[str, Any]]:
    """`schema` and everything it stands for: its `$ref` followed, its `anyOf`/`oneOf`/`allOf` branches expanded."""
    if not isinstance(schema, Mapping) or depth > _MAX_DEPTH:
        return []
    out: list[Mapping[str, Any]] = [schema]
    ref = schema.get("$ref")
    if isinstance(ref, str):
        out += expand(resolve(root, ref), root, depth + 1)
    for key in ("anyOf", "oneOf", "allOf"):
        subs = schema.get(key)
        for sub in subs if isinstance(subs, list) else ():
            out += expand(sub, root, depth + 1)
    return out


def patterns(branch: Mapping[str, Any]) -> list[Any]:
    """Every `patternProperties` schema, matched or not: no regex runs on data in the workflow, so a sensitive
    pattern redacts every key's value in its object, declared keys included (over-redaction, never a leak)."""
    patterns = branch.get("patternProperties")
    return list(patterns.values()) if isinstance(patterns, Mapping) else []


def map_values(branches: list[Mapping[str, Any]]) -> list[Any]:
    """The schemas that may govern an undeclared key's value: `additionalProperties` and every pattern."""
    out: list[Any] = []
    for b in branches:
        if isinstance(b.get("additionalProperties"), Mapping):
            out.append(b["additionalProperties"])
        out.extend(patterns(b))
    return out


def children(branches: list[Mapping[str, Any]], key: str) -> list[Any]:
    """The schemas that may govern `key`'s value. JSON Schema applies a declared property and every matching pattern
    together; `additionalProperties` only to keys neither covers."""
    out: list[Any] = []
    for b in branches:
        props = b.get("properties")
        if isinstance(props, Mapping) and key in props:
            out += [props[key], *patterns(b)]
        else:
            out += map_values([b])
    return out


def elements(branches: list[Mapping[str, Any]], index: int) -> list[Any]:
    """The schemas that may govern a list's element `index`: its tuple position (`prefixItems`), and `items`."""
    out: list[Any] = [b["items"] for b in branches if isinstance(b.get("items"), Mapping)]
    for b in branches:
        prefix = b.get("prefixItems")
        if isinstance(prefix, list) and index < len(prefix):
            out.append(prefix[index])
    return out


def keys_sensitive(branches: list[Mapping[str, Any]], root: Mapping[str, Any]) -> bool:
    names = [b["propertyNames"] for b in branches if isinstance(b.get("propertyNames"), Mapping)]
    return any(n.get(SENSITIVE) is True for s in names for n in expand(s, root))


def _holes_only(value: Any, pointer: str, holes: Collection[str]) -> bool:
    """Whether everything at `pointer` stands in for a hole: nothing there is written as a literal."""
    if pointer in holes:
        return True
    if isinstance(value, dict) and value:
        return all(_holes_only(v, pointer + "/" + escape(k), holes) for k, v in value.items())
    if isinstance(value, list) and value:
        return all(_holes_only(v, pointer + "/" + str(i), holes) for i, v in enumerate(value))
    return False


def _marked(
    value: Any, schemas: list[Any], root: Mapping[str, Any], pointer: str, out: list[str], holes: Collection[str]
) -> None:
    if pointer in holes:
        return
    branches = [b for s in schemas for b in expand(s, root)]
    marked = any(b.get(SENSITIVE) is True for b in branches)
    keyed = isinstance(value, dict) and keys_sensitive(branches, root)  # its keys are written, whatever its values
    if (marked and not _holes_only(value, pointer, holes)) or keyed:
        out.append(pointer)
    elif isinstance(value, dict):
        for key, child in value.items():
            _marked(child, children(branches, key), root, pointer + "/" + escape(key), out, holes)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _marked(child, elements(branches, index), root, pointer + "/" + str(index), out, holes)


def marked_positions(
    value: Any, schema: Mapping[str, Any], root: Mapping[str, Any] | None = None, holes: Collection[str] = ()
) -> list[str]:
    """The pointers of `value`'s parts, null and empty ones included, that the schema marks sensitive (`x-sensitive`,
    or a map whose keys are), in document order. An undeclared key follows the schemas that govern it, and isn't
    sensitive for that alone: this is what a workflow author wrote, checked at publish (§3.8). `root` resolves `$ref`s
    (the schema by default). `holes`: pointers where no literal stands (a value envelope, checked where it's
    resolved), skipped, and so is a marked part made only of them."""
    out: list[str] = []
    _marked(value, [schema], root if root is not None else schema, "", out, holes)
    return out


def _step(branches: list[Mapping[str, Any]], part: Part) -> list[Any]:
    """The schemas that may govern the part `part` of a value the branches govern."""
    return elements(branches, part) if isinstance(part, int) else children(branches, part)


def is_marked(schema: Mapping[str, Any], path: tuple[Part, ...], root: Mapping[str, Any] | None = None) -> bool:
    """Whether the position at `path` lies at or under a part the schema marks sensitive."""
    resolve_in = root if root is not None else schema
    schemas: list[Any] = [schema]
    for depth in range(len(path) + 1):
        branches = [b for s in schemas for b in expand(s, resolve_in)]
        if any(b.get(SENSITIVE) is True for b in branches) or (
            depth < len(path) and keys_sensitive(branches, resolve_in)
        ):
            return True
        if depth == len(path):
            return False
        schemas = _step(branches, path[depth])
    return False


def _schemas_at(schema: Mapping[str, Any], path: tuple[Part, ...], root: Mapping[str, Any]) -> list[Any]:
    """The schemas that may govern the value at `path`, navigated as `is_marked` navigates."""
    schemas: list[Any] = [schema]
    for part in path:
        schemas = _step([b for s in schemas for b in expand(s, root)], part)
    return schemas


def all_elements(branches: list[Mapping[str, Any]]) -> list[Any]:
    """The schemas of any element of a list: `items` and every tuple position."""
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


def may_hold_marked(schema: Mapping[str, Any], path: tuple[Part, ...], root: Mapping[str, Any] | None = None) -> bool:
    """Whether a value written at `path` may put something at a part the schema marks: the position lies at or under a
    marked part, or a part of it may be marked (a property, a pattern, `additionalProperties`, `items`, a tuple
    position, a union's branch, a local `$ref`, sensitive keys)."""
    resolve_in = root if root is not None else schema
    if is_marked(schema, path, resolve_in):
        return True
    seen: set[int] = set()
    stack: list[Any] = _schemas_at(schema, path, resolve_in)
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        branches = expand(node, resolve_in)
        if any(b.get(SENSITIVE) is True for b in branches) or keys_sensitive(branches, resolve_in):
            return True
        stack += _nested(branches)
    return False


def marked_positions_at(
    value: Any, schema: Mapping[str, Any], path: tuple[str | int, ...], root: Mapping[str, Any] | None = None
) -> list[str]:
    """`marked_positions` of a value written at `path` of the schema's instances, relative to it, navigated as
    `is_marked` navigates: never through one resolved subschema, which a tuple position or a union's branches defeat.
    Whether the position itself is marked is `is_marked`'s question."""
    resolve_in = root if root is not None else schema
    out: list[str] = []
    _marked(value, _schemas_at(schema, path, resolve_in), resolve_in, "", out, ())
    return out


_ONE = ("items", "additionalProperties", "propertyNames")
_NAMED = ("properties", "patternProperties", "$defs")
_LISTED = ("prefixItems", "anyOf", "oneOf", "allOf")
_DEFS = "#/$defs/"


def _reduced(schema: Any) -> dict[str, Any]:
    """The keywords this module reads, and nothing else. A subschema that isn't an object says nothing here: `{}`."""
    out: dict[str, Any] = {}
    if not isinstance(schema, Mapping):
        return out
    if schema.get(SENSITIVE) is True:
        out[SENSITIVE] = True
    if isinstance(schema.get("$ref"), str):
        out["$ref"] = schema["$ref"]
    for key in _ONE:
        if isinstance(schema.get(key), Mapping):
            out[key] = _reduced(schema[key])
    for key in _NAMED:
        if isinstance(schema.get(key), Mapping):
            out[key] = {str(name): _reduced(sub) for name, sub in schema[key].items()}
    for key in _LISTED:
        if isinstance(schema.get(key), list):
            out[key] = [_reduced(sub) for sub in schema[key]]
    return out


def _refs(node: Any) -> list[str]:
    if isinstance(node, list):
        return [ref for sub in node for ref in _refs(sub)]
    if not isinstance(node, Mapping):
        return []
    return [
        ref for key, sub in node.items() for ref in ([sub] if key == "$ref" and isinstance(sub, str) else _refs(sub))
    ]


def marking(schema: Mapping[str, Any]) -> dict[str, Any]:
    """`schema` reduced to where it puts sensitive values: redacting with the result redacts as with `schema`. Its
    structure stays (every property, position and branch, emptied of what describes a value), with the definitions it
    still refers to. A schema whose `$ref` points anywhere but at a definition is returned as it is."""
    out = _reduced(schema)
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


def marked_strings(value: Any, schema: Mapping[str, Any]) -> list[str]:
    """The strings of MIN_SECRET characters or more, keys included, that `value` holds where `schema` marks it
    sensitive, sorted: what the run tree's secret index takes, so text that repeats one is masked where a run is
    shown. A position the schema doesn't declare doesn't count."""
    out: set[str] = set()
    for pointer in marked_positions(value, schema):
        found: Any = value
        for token in tokens(pointer):
            found = found[int(token)] if isinstance(found, list) else found[token]
        out.update(_strings(found))
    return sorted(out)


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
