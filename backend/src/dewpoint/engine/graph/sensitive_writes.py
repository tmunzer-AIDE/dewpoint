# SPDX-License-Identifier: Apache-2.0
"""What one step writes into the workflow where a schema marks it sensitive (engine 2b spec §3.8), found from the step,
its type and the schemas it writes into alone, whatever else is refused about it. Where a schema or a value can't be
read, the place is reported: "nothing found" is only said of what was read."""

import dataclasses
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping
from typing import TYPE_CHECKING, Any, Final

from dewpoint.engine.cel import ast as cel_ast
from dewpoint.engine.cel import runtime as cel_runtime
from dewpoint.engine.graph import cel_check
from dewpoint.engine.graph.diagnostics import Diagnostic
from dewpoint.engine.graph.model import Graph, GraphNode
from dewpoint.engine.graph.values import (
    CelValue,
    LiteralValue,
    Pointer,
    RefValue,
    TemplateRef,
    Value,
    ValueSyntaxError,
    is_envelope,
    iter_values,
    pointer_str,
    strip_values,
)
from dewpoint.engine.registry import control as C
from dewpoint.engine.registry.catalog import NodeTypeSpec
from dewpoint.engine.schema_check import Budget, TooCostly
from dewpoint.engine.schema_refs import PREFIX as REF_PREFIX
from dewpoint.engine.schema_refs import SCHEMA_MAP, subschemas
from dewpoint.engine.sensitive import (
    SENSITIVE,
    Root,
    Roots,
    Spend,
    applying,
    children,
    elements,
    is_marked,
    keys_sensitive,
    marked_positions,
    marked_positions_at,
    may_hold_marked,
    resolve,
    unread_marks,
)

if TYPE_CHECKING:
    from dewpoint.engine.graph.validate import ValidationContext

SCAN_STEPS: Final = 1_000_000  # the schemas looking for typed sensitive values may come to in one validation
TOO_COSTLY: Final = "sensitive.too_costly"  # told when it takes more
UNREADABLE: Final = object()  # a schema that can't be read and holds a mark: all written into it counts

_SENSITIVE_LITERAL = (
    "A sensitive value can't be written into the workflow: pass it in the run's input, in a field marked sensitive."
)
SENSITIVE_UNREADABLE = "This field is marked sensitive and its value can't be read, so it is treated as typed in."
_SCAN_TOO_COSTLY = (
    "Looking for values typed into sensitive fields takes too much work here. Simplify the schema, or the value."
)
_SCHEMA_LITERAL = (
    "A sensitive position can't list values (`enum`, `const`, `examples`): they'd be written into the workflow in "
    "plain text. Leave them out; check the value where it's used instead."
)
SCHEMA_LITERALS = ("default", "enum", "const", "examples")  # what a schema writes of its instances
_UNCHECKED = (
    "This schema can't be read, so this value can't be checked against the fields it marks sensitive. Correct the "
    "schema first, or remove the value."
)
_NAMES = SCHEMA_MAP | {"definitions", "dependencies"}  # keywords whose own keys are names
_OTHER_KEYS = ("additionalProperties", "unevaluatedProperties")
_ELEMENTS = ("items", "contains", "unevaluatedItems")
_MAX_UNITS = 200_000  # what following a schema's positions may cost: see `_LiteralScan`
_FIXES = {SENSITIVE_UNREADABLE: "Correct the value, or replace it with a reference."}

_ALL_MARKED: Final = {SENSITIVE: True}
_RUN_ROOTS = frozenset((*cel_check.ROOTS, *cel_check.ITEM_ROOTS))
_WRITTEN_INTO = {C.SET_VARIABLES: "assignments", C.RUN_WORKFLOW: "input"}  # the field another schema describes


def value_root[S](
    spec: NodeTypeSpec, pointer: Pointer, vars_root: S, child_input: S
) -> tuple[S | Mapping[str, Any], Pointer]:
    """The schema that describes what's written at `pointer` of a step's config, and where in it: the variables', a
    child workflow's input's, or else the step type's own."""
    if pointer and pointer[0] == _WRITTEN_INTO.get(spec.ref):
        return (vars_root if spec.ref == C.SET_VARIABLES else child_input), pointer[1:]
    return spec.config_schema, pointer


def child_workflow(config: Mapping[str, Any]) -> uuid.UUID | None:
    """The workflow a run_workflow step's config names, or None when its id can't be read: written directly, or in a
    literal envelope, its own or the whole config's. An envelope is refused there, but what the step writes is still
    checked against that workflow's input."""
    if is_envelope(config):
        whole = _literal(config)
        raw = whole.get("workflow_id") if isinstance(whole, Mapping) else None
    else:
        raw = config.get("workflow_id")
        raw = _literal(raw) if is_envelope(raw) else raw
    try:
        return uuid.UUID(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _literal(envelope: Any) -> Any:
    """The value of a literal envelope; None for any other."""
    value = next(iter_values(envelope))[1]
    return value.value if isinstance(value, LiteralValue) else None


def _cel_writes(expr: str) -> bool | None:
    """Whether a CEL expression writes a fixed value; None when it doesn't parse. One that reads no run data (none of
    its free identifiers is a root: a comprehension's own variable isn't free, and `string` or `int` is a built-in
    type) gives the same value every run, the functions being pure: written into the workflow as a literal would be,
    refused wherever the caller found a part could be marked."""
    try:
        parsed = cel_runtime.parse(expr)
    except cel_runtime.CompileError:
        return None
    names = cel_ast.global_idents(parsed.expr)
    return not any(n.lstrip(".").split(".")[0] in _RUN_ROOTS for n in names)  # `.trigger`: the root, from the top


def _refusal(
    value: Value | ValueSyntaxError, root: object, pointer: Pointer, spend: Spend | None, roots: Roots
) -> str | None:
    """Why a value envelope is refused as written at a sensitive position (§3.8), or None. Read from the config's root
    as a literal written in place is (a tuple position, a union's branches, a pattern, a local `$ref`; never one
    resolved subschema, which those defeat): the literal itself or a reference's default, at it or holding a part the
    schema marks; a template's default or text (all of it, without a reference); a CEL expression that reads no run
    data (`_cel_writes`), where a part may be marked. Null and the empty string are written too; empty text beside a
    reference writes nothing. A malformed envelope, or an expression that doesn't parse, where a part may be marked."""
    if root is UNREADABLE:
        return SENSITIVE_UNREADABLE if value != LiteralValue({}) else None
    if not isinstance(root, Mapping):
        return None
    named = roots.of(root)
    if isinstance(value, ValueSyntaxError):
        return SENSITIVE_UNREADABLE if may_hold_marked(root, pointer, named, spend=spend) else None
    if isinstance(value, CelValue):
        if not may_hold_marked(root, pointer, named, spend=spend):
            return None
        fixed = _cel_writes(value.expr)
        if fixed is None:
            return SENSITIVE_UNREADABLE
        return _SENSITIVE_LITERAL if fixed else None
    marked = is_marked(root, pointer, named, spend=spend)
    if isinstance(value, LiteralValue):
        writes = marked or bool(marked_positions_at(value.value, root, pointer, named, spend=spend))
    elif isinstance(value, RefValue):
        writes = value.has_default and (
            marked or bool(marked_positions_at(value.default, root, pointer, named, spend=spend))
        )
    else:
        refs = [p for p in value.parts if isinstance(p, TemplateRef)]
        text = "".join(p for p in value.parts if isinstance(p, str))
        writes = marked and (not refs or bool(text) or any(p.default is not None for p in refs))
    return _SENSITIVE_LITERAL if writes else None


def _within(value: Value | ValueSyntaxError, name: str) -> Value | ValueSyntaxError | None:
    """What an envelope standing for a whole config writes into its field `name`; None when it writes nothing there. A
    formula, or a value that can't be read, may write anything."""
    if isinstance(value, LiteralValue):
        found = value.value
        return LiteralValue(found[name]) if isinstance(found, Mapping) and name in found else None
    if isinstance(value, RefValue):
        found = value.default
        return dataclasses.replace(value, default=found[name]) if isinstance(found, Mapping) and name in found else None
    return value


def _outermost(
    schema: Mapping[str, Any], pointer: Pointer, spend: Spend | None = None, root: Root | None = None
) -> Pointer:
    """`pointer`, or the outermost sensitive part or map with sensitive keys above it: a key typed in one is part of
    what's sensitive, so a place in it is named by the part's own."""
    root = root or Root(schema)
    schemas: list[Any] = [schema]
    for depth, part in enumerate(pointer):
        branches = applying(schemas, root, spend)
        if any(b.get(SENSITIVE) is True for b in branches) or keys_sensitive(branches, root, spend):
            return pointer[:depth]
        if spend is not None:
            spend(len(branches))
        schemas = elements(branches, part) if isinstance(part, int) else children(branches, part)
    return pointer


def _in_order(config: Any, found: Collection[str]) -> list[str]:
    """Those of the pointers `found` that are a part of `config`, in the order the config is written; an envelope is
    one part. Only the ways to a found place are walked, by their parts: a pointer for every part of a config would
    weigh the names above it times the values under them."""
    ways: dict[str, Any] = {}  # a part, as it's written in a pointer, to the ways below it; "" for a place found
    for pointer in found:
        at = ways
        for part in pointer.split("/")[1:]:
            at = at.setdefault("/" + part, {})
        at[""] = pointer
    out: list[str] = []

    def walk(value: Any, at: dict[str, Any]) -> None:
        if "" in at:
            out.append(at[""])
        if len(at) == ("" in at) or is_envelope(value):
            return
        if isinstance(value, Mapping):
            named = {_name(part): below for part, below in at.items() if part}
            for key in [key for key in value if key in named]:  # in the object's order, no name written out
                walk(value[key], named[key])
        elif isinstance(value, list):
            for index in sorted(i for i in map(_index, at) if i is not None and i < len(value)):
                walk(value[index], at[f"/{index}"])

    walk(config, ways)
    return out


def _name(part: str) -> str:
    """A pointer's part as the name it stands for."""
    return part[1:].replace("~1", "/").replace("~0", "~")


def _index(part: str) -> int | None:
    """A pointer's part as a list's index, when it is written as one."""
    digits = part[1:]
    return int(digits) if digits.isascii() and digits.isdigit() and str(int(digits)) == digits else None


def node_writes(
    n: GraphNode,
    spec: NodeTypeSpec,
    vars_root: Mapping[str, Any] | object,
    child_input: Mapping[str, Any] | object | None,
    *,
    spend: Spend | None = None,
    roots: Roots | None = None,
) -> list[Diagnostic]:
    """Every `sensitive.literal` of one step: literals in place and value envelopes, in config order. `vars_root` is
    the variables' schema, or `UNREADABLE`; `child_input` a run_workflow step's child's input schema, None when the
    workflow isn't known (nothing says what it marks), or `UNREADABLE` when its id or its marks can't be read.

    Under `UNREADABLE`, a reference without a default writes nothing: an assignment that is one isn't reported, nor
    the input of a workflow made of them alone. Their keys aren't either, though the schema may mark names: that
    can't be told of one that can't be read.

    `spend` is told every schema come to; what it raises passes through: no part of the answer is given as all of it.
    `roots`: what the calls for many steps share of the schemas they read."""
    roots = roots or Roots()
    found: dict[str, str] = {}  # where -> message
    stripped, envelopes = strip_values(n.config)
    holes = {pointer_str(p) for p in envelopes}
    bare = {pointer_str(p) for p, v in iter_values(n.config) if isinstance(v, RefValue) and not v.has_default}
    config = stripped if isinstance(stripped, dict) else {}  # an envelope stands for all of it
    field = _WRITTEN_INTO.get(spec.ref)
    own = {k: v for k, v in config.items() if k != field}
    found.update(
        dict.fromkeys(
            marked_positions(own, spec.config_schema, roots.of(spec.config_schema), holes, spend=spend),
            _SENSITIVE_LITERAL,
        )
    )
    if field is not None and field in config:
        base, value = pointer_str((field,)), config[field]
        root, _ = value_root(spec, (field,), vars_root, child_input)
        if root is UNREADABLE:
            if spec.ref == C.SET_VARIABLES and isinstance(value, dict):
                names = [at for at in (base + pointer_str((name,)) for name in value) if at not in bare]
            else:
                inner = {b[len(base) :] for b in bare if b == base or b.startswith(base + "/")}
                names = [base] if value != {} and marked_positions(value, _ALL_MARKED, holes=inner) else []
            found.update(dict.fromkeys(names, SENSITIVE_UNREADABLE))
        elif isinstance(root, Mapping):
            inner = {h[len(base) :] for h in holes if h == base or h.startswith(base + "/")}
            found.update(
                {
                    base + where: _SENSITIVE_LITERAL
                    for where in marked_positions(value, root, roots.of(root), inner, spend=spend)
                }
            )
    for pointer, envelope in iter_values(n.config):
        root, at = value_root(spec, pointer, vars_root, child_input)
        if root is UNREADABLE:
            continue  # its assignment, or the whole input, is reported already
        message = _refusal(envelope, root, at, spend, roots)
        if message is None and not pointer and field is not None:
            part = _within(envelope, field)
            whole = value_root(spec, (field,), vars_root, child_input)[0]
            message = _refusal(part, whole, (), spend, roots) if part else None
        if message is not None:
            above = len(pointer) - len(at)
            inside = _outermost(root, at, spend, roots.of(root)) if isinstance(root, Mapping) else at
            found.setdefault(pointer_str(pointer[:above] + inside), message)
    if not found:
        return []
    return [
        Diagnostic(code="sensitive.literal", message=found[where], node=n.id, field=where, fix=_FIXES.get(found[where]))
        for where in _in_order(n.config, found)
    ]


def holds_mark(raw: Any, spend: Spend | None = None) -> bool:
    """Whether raw JSON holds `x-sensitive: true` anywhere. Never raises, whatever it is given, but for `spend`, told
    each value."""
    stack = [raw]
    while stack:
        value = stack.pop()
        if spend is not None:
            spend(1)
        if isinstance(value, Mapping):
            if value.get(SENSITIVE) is True:
                return True
            stack += value.values()
        elif isinstance(value, list):
            stack += value
    return False


def declared_root(vars_schema: Mapping[str, Any], usable: bool) -> dict[str, Any]:
    """The schema the validator reads the variables' types from: the declared ones (`properties`, with `$defs`) and no
    other; none at all when `usable` is False. It drops a mark written elsewhere: see `written_root`."""
    props = vars_schema.get("properties") if usable else None
    root = {
        "type": "object",
        "properties": dict(props) if isinstance(props, Mapping) else {},
        "additionalProperties": False,
    }
    if usable and isinstance(vars_schema.get("$defs"), Mapping):
        root["$defs"] = vars_schema["$defs"]
    return root


def written_root(vars_schema: Mapping[str, Any], usable: bool) -> Mapping[str, Any] | object:
    """The `vars_root` of `node_writes`. A usable schema is given whole, since a mark may sit outside its `properties`
    (at its root, in a union's branch, on `additionalProperties`), and holds none that isn't read: that makes a schema
    unusable. One that isn't usable gives `UNREADABLE` when it holds a mark anywhere, else a root with no variable."""
    if usable:
        return vars_schema
    return UNREADABLE if holds_mark(vars_schema) else declared_root(vars_schema, usable)


def child_schema(n: GraphNode, spec: NodeTypeSpec, ctx: "ValidationContext") -> Mapping[str, Any] | object | None:
    """The `child_input` of `node_writes`: the input schema of the workflow a run_workflow step names, or
    `UNREADABLE` when it can't be told or its schema, published before that was refused, holds a mark nothing reads."""
    if spec.ref != C.RUN_WORKFLOW:
        return None
    child = child_workflow(n.config)
    if child is None:
        return UNREADABLE
    info = ctx.subflows.get(child)
    if info is None:
        return None
    unread, too_deep = unread_marks(info.input_schema)
    return UNREADABLE if unread or too_deep else info.input_schema


class Scan:
    """What one validation looks for of typed sensitive values and of marks, within one budget, the scan's own: a draft
    out of steps for its other checks still has its typed values told. The first look that takes too much work is told
    once (`stopped`), at its place, and none is made after it: the draft is invalid by then, and what was found is
    never given as all there is."""

    def __init__(self, steps: int = SCAN_STEPS) -> None:
        self.budget = Budget(steps)
        self.stopped: Diagnostic | None = None
        self.spend: Spend = self.budget.spend
        self.roots = Roots()
        self._children: dict[uuid.UUID, Mapping[str, Any] | object | None] = {}

    def is_marked(self, schema: Mapping[str, Any], path: Pointer) -> bool:
        return is_marked(schema, path, self.roots.of(schema), spend=self.spend)

    def may_hold_marked(self, schema: Mapping[str, Any], path: Pointer) -> bool:
        return may_hold_marked(schema, path, self.roots.of(schema), spend=self.spend)

    def run[T](self, look: Callable[[], T], unknown: T, *, node: uuid.UUID | None = None, field: str) -> T:
        """What `look` answers, or `unknown` when it can't be told. In a step, `field`'s first part alone is named:
        what is under it may be a key typed at a sensitive place."""
        if self.stopped is not None:
            return unknown
        try:
            return look()
        except TooCostly:
            at = field if node is None else outer_field(field)
            self.stopped = Diagnostic(code=TOO_COSTLY, message=_SCAN_TOO_COSTLY, node=node, field=at)
        return unknown

    def node_writes(
        self, n: GraphNode, spec: NodeTypeSpec, vars_root: Mapping[str, Any] | object, ctx: "ValidationContext"
    ) -> list[Diagnostic]:
        """`node_writes` of one step; nothing of it when it takes too much work."""

        def look() -> list[Diagnostic]:
            return node_writes(n, spec, vars_root, self._child(n, spec, ctx), spend=self.spend, roots=self.roots)

        written = _WRITTEN_INTO.get(spec.ref)
        return self.run(look, [], node=n.id, field=f"/{written}" if written in n.config else "")

    def _child(self, n: GraphNode, spec: NodeTypeSpec, ctx: "ValidationContext") -> Mapping[str, Any] | object | None:
        """`child_schema`, a child's schema looked over once however many steps run it."""
        child = child_workflow(n.config) if spec.ref == C.RUN_WORKFLOW else None
        if child is None:
            return child_schema(n, spec, ctx)
        if child not in self._children:
            self._children[child] = child_schema(n, spec, ctx)
        return self._children[child]


def outer_field(field: str) -> str:
    """The top-level field of a step's config that `field`, a pointer into it, is at or under."""
    return "/".join(field.split("/")[:2])


def graph_writes(graph: Graph, ctx: "ValidationContext", vars_usable: bool, scan: Scan) -> list[Diagnostic]:
    """`node_writes` for every step of `graph.nodes` whose type the catalogue holds, in list order: no structure."""
    vars_root = written_root(graph.settings.vars_schema, vars_usable)
    out: list[Diagnostic] = []
    for n in graph.nodes:
        spec = ctx.catalog.get(n.type)
        if spec is not None:
            out += scan.node_writes(n, spec, vars_root, ctx)
    return out


def schema_write(label: str, where: str, keyword: str, message: str | None = None) -> Diagnostic:
    """The literal `keyword` of the subschema at `where` of the settings schema `label`, refused as written at a
    sensitive position, or for the reason `message` gives."""
    field = f"/settings/{label}{where}"
    if keyword == "default":
        return Diagnostic(code="sensitive.default", field=field, message=message or _SENSITIVE_LITERAL)
    return Diagnostic(code="sensitive.literal", field=f"{field}/{keyword}", message=message or _SCHEMA_LITERAL)


type _Literal = tuple[str, str]  # the pointer of the subschema that writes it, and its keyword


@dataclasses.dataclass
class _Subschema:
    """What one subschema says: its literals, and the pointers of the subschemas under it by the value they describe."""

    marked: bool
    literals: list[str]
    values: list[tuple[str, Any]]  # the objects and lists its literals write, each of an `enum`'s or `examples`'
    same: list[str] = dataclasses.field(default_factory=list)  # the value itself: a branch, a condition, a `$ref`
    named: dict[str, str | None] = dataclasses.field(default_factory=dict)  # one key's value; None: any value will do
    patterns: list[str] = dataclasses.field(default_factory=list)  # any key's value: no pattern is run
    other: list[str] = dataclasses.field(default_factory=list)  # the value of any key not in `named`
    keys: list[str] = dataclasses.field(default_factory=list)  # a key
    indexed: dict[int, str] = dataclasses.field(default_factory=dict)  # one element
    elements: list[str] = dataclasses.field(default_factory=list)  # an element, whichever
    defs: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(eq=False)
class _Position:
    """A value the schema describes: every subschema that describes it, by pointer. `nested`: they describe parts of
    it, or write an object or a list."""

    nodes: dict[str, _Subschema]
    marked: bool
    nested: bool
    parts: "_Parts | None" = None


type _Part = str | int  # a declared key, or an index of a tuple


@dataclasses.dataclass
class _Group:
    """The positions of an object's values, or of a list's elements: the declared ones, and any other."""

    other: _Position
    declared: dict[_Part, _Position] = dataclasses.field(default_factory=dict)
    inside: dict[_Part, _Position] = dataclasses.field(default_factory=dict)  # where a declared one's parts are found
    marked: set[_Part] = dataclasses.field(default_factory=set)  # the declared ones that are marked
    covered: list[_Position] = dataclasses.field(default_factory=list)  # what is said of others and of a marked one too


@dataclasses.dataclass
class _Parts:
    """The positions of a value's parts."""

    values: _Group
    elements: _Group
    keys: _Position


class _OverLimit(Exception):
    pass


def _under(schema: Mapping[str, Any], where: str) -> Iterator[tuple[str, str, str, Any]]:
    """Every subschema directly under `schema`, itself at `where`: its keyword, its name there, its pointer, itself."""
    for suffix, sub in subschemas(schema):
        _, keyword, *name = suffix.split("/", 2)
        yield keyword, name[0] if name else "", where + pointer_str((keyword, *name)), sub


class _LiteralScan:
    """Finds the literals of `covered_literals`. A position is a set of subschemas, visited once. `units` counts each
    subschema and each part of a literal before it is handled; past `limit` the scan raises `_OverLimit`, since a
    schema that refers to itself can describe exponentially many positions. `spend` is told the units too, and what
    it raises passes through."""

    def __init__(self, schema: Mapping[str, Any], limit: int = _MAX_UNITS, spend: Spend | None = None) -> None:
        self.schema, self.limit, self.units, self.told = schema, limit, 0, spend
        self.found: set[_Literal] = set()
        self.subschemas: dict[str, _Subschema] = {}
        self.positions: dict[frozenset[str], _Position] = {}

    def spend(self, units: int) -> None:
        self.units += units
        if self.units > self.limit:
            raise _OverLimit
        if self.told is not None:
            self.told(units)

    def run(self) -> None:
        self.read()
        seen: set[tuple[_Position, bool]] = set()
        stack = [(self.position([""]), False)]  # a position, and whether it lies under a marked one
        while stack:
            position, covered = stack.pop()
            if (position, covered) in seen:
                continue
            seen.add((position, covered))
            self.spend(1 + len(position.nodes))
            covered = covered or position.marked
            if covered:
                self.found.update((at, key) for at, node in position.nodes.items() for key in node.literals)
            else:
                self.follow(position)
            parts = self.parts(position)
            inside = covered or parts.keys.marked
            for group in (parts.values, parts.elements):
                self.spend(len(group.declared))
                stack += [(part, inside or name in group.marked) for name, part in group.declared.items()]
                stack.append((group.other, inside or group.other.marked))
                stack += [(position, True) for position in group.covered]
            stack.append((parts.keys, inside))
            stack += [(self.position([at]), inside) for node in position.nodes.values() for at in node.defs]

    def read(self) -> None:
        """Fills `subschemas`."""
        stack: list[tuple[str, Mapping[str, Any]]] = [("", self.schema)]
        while stack:
            where, schema = stack.pop()
            self.spend(1)
            literals = [key for key in SCHEMA_LITERALS if key in schema]
            values: list[tuple[str, Any]] = []
            for key in literals:
                several = key in ("enum", "examples") and isinstance(schema[key], list)
                instances = schema[key] if several else [schema[key]]
                self.spend(len(instances))
                values += [(key, value) for value in instances if isinstance(value, dict | list)]
            out = self.subschemas[where] = _Subschema(schema.get(SENSITIVE) is True, literals, values)
            ref = schema.get("$ref")
            if isinstance(ref, str) and ref.startswith(REF_PREFIX) and isinstance(resolve(self.schema, ref), Mapping):
                out.same.append(ref[1:])
            by_keyword = {"$defs": out.defs, "propertyNames": out.keys, "patternProperties": out.patterns}
            by_keyword |= dict.fromkeys(_OTHER_KEYS, out.other) | dict.fromkeys(_ELEMENTS, out.elements)
            for keyword, name, at, sub in _under(schema, where):
                self.spend(1)
                if not isinstance(sub, Mapping):
                    if keyword == "properties":
                        out.named[name] = None
                    continue
                stack.append((at, sub))
                if keyword == "properties":
                    out.named[name] = at
                elif keyword == "prefixItems":
                    out.indexed[int(name)] = at
                else:
                    by_keyword.get(keyword, out.same).append(at)

    def position(self, start: list[str]) -> _Position:
        """The position the subschemas at `start` describe, with all that describe the same value."""
        nodes: dict[str, _Subschema] = {}
        stack = list(start)
        while stack:
            at = stack.pop()
            self.spend(1)
            if at not in nodes:
                nodes[at] = self.subschemas[at]
                stack += nodes[at].same
        return self.of(nodes)

    def of(self, nodes: dict[str, _Subschema]) -> _Position:
        key = frozenset(nodes)
        if key not in self.positions:
            nested = any(
                n.values or n.named or n.patterns or n.other or n.keys or n.indexed or n.elements
                for n in nodes.values()
            )
            self.positions[key] = _Position(nodes, any(n.marked for n in nodes.values()), nested)
        return self.positions[key]

    def parts(self, position: _Position) -> _Parts:
        if position.parts is None:
            nodes = position.nodes.values()
            keys = self.position([at for node in nodes for at in node.keys])
            position.parts = _Parts(self.values(position), self.elements(position), keys)
        return position.parts

    def values(self, position: _Position) -> _Group:
        """A declared key's value is described by its `properties` schema and every pattern, and by the
        `additionalProperties` of the subschemas that don't declare it: as `sensitive.children` reads it."""
        nodes = position.nodes
        patterns = [at for node in nodes.values() for at in node.patterns]
        group = _Group(self.position(patterns + [at for node in nodes.values() for at in node.other]))
        others = {at: self.position(node.other) for at, node in nodes.items() if node.other}
        by_pattern = self.position(patterns).marked
        marked = sum(other.marked for other in others.values())
        nested = {at for at, other in others.items() if other.nested}
        starts: dict[str, list[str]] = {}
        declaring: dict[str, list[str]] = {}  # of the subschemas in `others`, those that declare the key
        for at, node in nodes.items():
            self.spend(1 + len(node.named))
            for name, sub in node.named.items():
                starts.setdefault(name, []).extend([sub] if sub is not None else [])
                if at in others:
                    declaring.setdefault(name, []).append(at)
        rests: dict[frozenset[str], _Position] = {}  # by the subschemas of `nested` left out
        for name, start in starts.items():
            own = declaring.get(name, [])
            left_out = frozenset(at for at in own if at in nested)
            if left_out not in rests:
                kept = [sub for at in nested - left_out for sub in nodes[at].other]
                rests[left_out] = self.position(patterns + kept)
            rest_marked = by_pattern or marked > sum(others[at].marked for at in own)
            self.declare(group, name, start, rests[left_out], rest_marked)
        if group.marked:
            group.covered.append(self.position(patterns))
            for at, other in others.items():
                self.spend(1 + len(nodes[at].named))
                if any(name not in nodes[at].named for name in group.marked):
                    group.covered.append(other)
        return group

    def elements(self, position: _Position) -> _Group:
        """An element of a tuple is described by its `prefixItems` schema and by what is said of any element: as
        `sensitive.elements` reads it."""
        nodes = position.nodes.values()
        group = _Group(self.position([at for node in nodes for at in node.elements]))
        starts: dict[int, list[str]] = {}
        for node in nodes:
            self.spend(1 + len(node.indexed))
            for index, at in node.indexed.items():
                starts.setdefault(index, []).append(at)
        for index, start in starts.items():
            self.declare(group, index, start, group.other, group.other.marked)
        if group.marked:
            group.covered.append(group.other)
        return group

    def declare(self, group: _Group, name: _Part, start: list[str], rest: _Position, rest_marked: bool) -> None:
        """Adds a declared part, described by the subschemas at `start` and by those of `rest`, which may leave out
        any that isn't nested: such a one says only whether it's marked (`rest_marked`)."""
        part = self.position(start)
        if part.marked or rest_marked:
            group.marked.add(name)
        if part.nested and rest.nested:  # else neither says more of the other than its mark
            self.spend(len(part.nodes) + len(rest.nodes))
            part = self.of(part.nodes | rest.nodes)
        group.declared[name] = part
        group.inside[name] = part if part.nested else rest

    def follow(self, position: _Position) -> None:
        """Finds the literals written at `position`, which isn't marked, that hold a marked part."""
        values = [((at, key), value) for at, node in position.nodes.items() for key, value in node.values]
        stack: list[tuple[_Position, list[tuple[_Literal, Any]]]] = [(position, values)] if values else []
        while stack:
            position, values = stack.pop()
            parts = self.parts(position)
            deeper: dict[_Position, list[tuple[_Literal, Any]]] = {}
            for literal, value in values:
                self.spend(1 + len(value))
                if literal in self.found:
                    continue
                group = parts.values if isinstance(value, dict) else parts.elements
                inner: list[tuple[_Part, Any]] = list(value.items() if isinstance(value, dict) else enumerate(value))
                if (isinstance(value, dict) and parts.keys.marked) or any(
                    name in group.marked if name in group.declared else group.other.marked for name, _ in inner
                ):
                    self.found.add(literal)
                    continue
                for name, part in inner:
                    at = group.inside.get(name, group.other)
                    if at.nested and isinstance(part, dict | list):
                        deeper.setdefault(at, []).append((literal, part))
            stack += deeper.items()


def covered_literals(
    schema: Mapping[str, Any], limit: int = _MAX_UNITS, *, spend: Spend | None = None
) -> list[_Literal]:
    """Where a schema that can be read writes a literal of a value it marks sensitive, or of one holding a part it
    marks, the mark being written anywhere: the subschema's pointer and the keyword. A value is described by what
    the reader of marks (`engine.sensitive`) reads for it. With too much to follow, every literal is given; what
    `spend` raises passes through."""
    if not holds_mark(schema, spend):
        return []
    scan = _LiteralScan(schema, limit, spend)
    try:
        scan.run()
    except _OverLimit:
        return _all_literals(schema)
    return sorted(scan.found)


def _all_literals(schema: Mapping[str, Any]) -> list[_Literal]:
    found: list[_Literal] = []
    stack: list[tuple[str, Any]] = [("", schema)]
    while stack:
        where, node = stack.pop()
        if isinstance(node, Mapping):
            found += [(where, key) for key in SCHEMA_LITERALS if key in node]
            stack += [(at, sub) for _, _, at, sub in _under(node, where)]
    return sorted(found)


def unread_schema_writes(label: str, schema: Any, *, spend: Spend | None = None) -> list[Diagnostic]:
    """For `input_schema` or `vars_schema` that has `settings.invalid_schema`, `settings.unresolvable_ref` or
    `settings.unsupported_keyword`: the literals it writes that a mark may cover, found without reading it as a
    schema. Never raises, but for `spend`, told each part, and never runs a regular expression.

    Which ones a mark covers can't be told: with a mark anywhere, every literal is reported. The keys of `properties`
    and the like are names, not keywords, unless one's value can't be a schema or a mark stands beside it: then a
    field was written where the fields' names go."""
    if not holds_mark(schema, spend):
        return []
    out: list[Diagnostic] = []
    stack: list[tuple[Any, str, bool]] = [(schema, "", False)]  # whether its keys are names
    while stack:
        node, where, names = stack.pop()
        if spend is not None:
            spend(1)
        inner: list[tuple[Any, str, bool]] = []
        if isinstance(node, list):
            inner = [(sub, f"{where}/{index}", False) for index, sub in enumerate(node)]
        elif isinstance(node, Mapping):
            literals = [key for key in SCHEMA_LITERALS if key in node]
            if names and node.get(SENSITIVE) is not True:
                literals = [key for key in literals if not isinstance(node[key], Mapping | bool)]
            out += [schema_write(label, where, key, _UNCHECKED) for key in literals]
            inner = [
                (sub, where + pointer_str((key,)), not names and key in _NAMES)
                for key, sub in node.items()
                if key not in literals  # reported whole
            ]
        stack += reversed(inner)
    return out
