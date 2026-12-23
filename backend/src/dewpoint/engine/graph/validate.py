# SPDX-License-Identifier: Apache-2.0
"""Publish-time validation of a workflow graph (spec §4). Pure: the caller loads the catalog and sub-flow data."""

import contextlib
import dataclasses
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from dewpoint.engine.cel import ast as cel_ast
from dewpoint.engine.cel import runtime as cel_runtime
from dewpoint.engine.cel.record import ExpressionRecord
from dewpoint.engine.graph import cel_check
from dewpoint.engine.graph import liveness as lv
from dewpoint.engine.graph.csv import INPUT_ROOT as CSV_INPUT_ROOT
from dewpoint.engine.graph.csv import MAX_ROWS as CSV_MAX_ROWS
from dewpoint.engine.graph.csv import RESERVED as CSV_RESERVED
from dewpoint.engine.graph.csv import is_canonical, trigger_schema
from dewpoint.engine.graph.diagnostics import Diagnostic, Severity
from dewpoint.engine.graph.model import CsvSettings, Graph, GraphNode
from dewpoint.engine.graph.schema_messages import problems
from dewpoint.engine.graph.schemas import (
    PathError,
    Resolved,
    allowed_kinds,
    compatible,
    contains_literal,
    declared_non_object,
    declared_nullable,
    declared_optional,
    describe,
    element_schema,
    json_types,
    literal_on_path,
    literal_type,
    navigate,
    object_schema,
    standalone,
    target_schema,
    widen,
)
from dewpoint.engine.graph.structure import Structure, analyze_structure
from dewpoint.engine.graph.values import (
    CEL_KEYWORDS,
    ENVELOPE,
    CelValue,
    LiteralValue,
    Pointer,
    RefPath,
    RefValue,
    TemplateRef,
    TemplateValue,
    Value,
    ValueSyntaxError,
    is_envelope,
    iter_values,
    pointer_str,
    strip_values,
)
from dewpoint.engine.handles import RESERVED, contains_marker
from dewpoint.engine.registry import control as C
from dewpoint.engine.registry.catalog import Catalog, NodeTypeSpec, marked_below_top
from dewpoint.engine.schema_refs import PREFIX as REF_PREFIX
from dewpoint.engine.schema_refs import ref_problems, subschemas
from dewpoint.engine.sensitive import (
    SENSITIVE,
    all_elements,
    expand,
    is_marked,
    marked_positions,
    marked_positions_at,
    marking,
    may_hold_marked,
    resolve,
)
from dewpoint.sdk.fields import CONNECTION, KINDS

MAX_SUBFLOW_DEPTH = 5
IDENT = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
ERROR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"code": {"type": "string"}, "message": {"type": "string"}, "attempt": {"type": "integer"}},
    "required": ["code", "message", "attempt"],
    "additionalProperties": False,
}
RUN_SCHEMAS: dict[str, dict[str, Any]] = {
    "id": {"type": "string", "format": "uuid"},
    "started_at": {"type": "string", "format": "date-time"},
    "now": {"type": "string", "format": "date-time"},
}
_WHOLE_LITERAL = {(C.SET_VARIABLES, "assignments"), (C.TRANSFORM, "fields")}
_LITERAL_ONLY = "This field must be written directly; it can't come from another step."


def _typed(r: Resolved | None) -> Mapping[str, Any]:
    """A field's schema from the reference that fills it: marked when the reference reads at or under a marked part,
    so the field is sensitive where the value was."""
    schema = r.schema if r is not None and r.schema is not None else {}
    return {**schema, SENSITIVE: True} if r is not None and r.marked else schema


def _list_of(item: Mapping[str, Any]) -> dict[str, Any]:
    """A list schema of `item`s, with `item`'s definitions."""
    return {"type": "array", "items": {k: v for k, v in item.items() if k != "$defs"}, "$defs": item.get("$defs", {})}


def _some_of(items: Mapping[str, Any]) -> dict[str, Any]:
    """A list schema of any of the elements of the list `items` describes, at any position: sensitive wherever one of
    them is, and whole if the list is."""
    branches = expand(items, items)
    out = _list_of({"anyOf": [e for e in all_elements(branches) if isinstance(e, Mapping)]})
    if any(b.get(SENSITIVE) is True for b in branches):
        out[SENSITIVE] = True
    return {**out, "$defs": items.get("$defs", {})}


@dataclass(frozen=True)
class SubflowInfo:
    workflow_id: uuid.UUID
    version_id: uuid.UUID
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    declares_csv: bool = False


@dataclass(frozen=True)
class ValidationContext:
    catalog: Catalog
    subflows: Mapping[uuid.UUID, SubflowInfo] = field(default_factory=dict)
    max_run_duration: timedelta = timedelta(days=30)


@dataclass(frozen=True)
class ValidationResult:
    diagnostics: tuple[Diagnostic, ...]
    node_refs: tuple[str, ...] = ()
    subflow_pins: Mapping[str, str] = field(default_factory=dict)  # node id -> pinned version id
    failure_handler_version_id: uuid.UUID | None = None
    output_schema: Mapping[str, Any] = field(default_factory=dict)
    expressions: tuple[ExpressionRecord, ...] = ()  # every CEL value, classified (spec §5.5)
    # (node id, field, connection id, type) of every connection a node's config names (plugins-3 D6)
    connections: tuple[tuple[str, str, uuid.UUID, str], ...] = ()
    # (input field, node ref, options field, connection id, the types it may be) of every start-form picker (D19)
    pickers: tuple[tuple[str, str, str, uuid.UUID, tuple[str, ...]], ...] = ()
    conditional_steps: tuple[str, ...] = ()  # the steps that may not run (ruling 70's badge), by id, sorted
    # control step id -> {"input"?, "output"?}: where its row is redacted (`marking`), kept only if it marks something
    step_schemas: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not any(d.severity == "error" for d in self.diagnostics)


def referenced_workflows(graph: Graph) -> set[uuid.UUID]:
    """Workflows this graph pins (run_workflow targets and the failure handler). The caller loads their active
    versions and passes them back through ValidationContext.subflows."""
    out: set[uuid.UUID] = set()
    for n in graph.nodes:
        raw = n.config.get("workflow_id")
        if n.type == C.RUN_WORKFLOW and isinstance(raw, str):
            with contextlib.suppress(ValueError):
                out.add(uuid.UUID(raw))
    if graph.settings.failure_handler is not None:
        out.add(graph.settings.failure_handler)
    return out


@dataclass(frozen=True)
class _Site:
    node: uuid.UUID | None  # None for workflow outputs
    field: str  # JSON pointer, for diagnostics
    region: uuid.UUID | None  # the scope the value is evaluated in
    at_exit: bool = False  # evaluated when that scope ends (loop `collect`, workflow outputs)
    item_node: uuid.UUID | None = None  # whose `item` and `index` are in scope: the innermost loop, or a filter


def site_of(s: Structure, node: uuid.UUID, field: str) -> _Site:
    """Where a value at `field` (a JSON pointer) of `node`'s config is evaluated: its scope, and whose `item` it sees.
    A filter's predicate sees the filter's; a loop's `collect` is evaluated as each body ends; anything else sees the
    innermost loop's, if any."""
    first = field.split("/")[1] if field.startswith("/") else ""
    ref = s.specs[node].ref
    if ref == C.LOOP and first == "collect":
        return _Site(node, field, node, at_exit=True, item_node=node)
    region = s.region_of[node]
    return _Site(node, field, region, item_node=node if ref == C.FILTER and first == "predicate" else region)


def _descendants(s: Structure) -> dict[uuid.UUID, frozenset[uuid.UUID]]:
    desc: dict[uuid.UUID, frozenset[uuid.UUID]] = {}
    for n in reversed(s.topo):
        acc: set[uuid.UUID] = set()
        for e in s.out_edges[n]:
            acc.add(e.to.node)
            acc |= desc[e.to.node]
        desc[n] = frozenset(acc)
    return desc


def conditional_steps(s: Structure, live: Mapping[uuid.UUID | None, lv.RegionLiveness]) -> tuple[uuid.UUID, ...]:
    """The steps that may not run (4c-2a ruling 3): their liveness in their region isn't "always", or can't be
    analysed; or the loop whose body holds them may not run."""
    memo: dict[uuid.UUID, bool] = {}

    def may_skip(n: uuid.UUID) -> bool:
        if n not in memo:
            region = s.region_of[n]
            cond = live[region].live[n]
            memo[n] = cond is None or frozenset() not in cond or (region is not None and may_skip(region))
        return memo[n]

    return tuple(n for n in s.topo if may_skip(n))


def _static_delay(node: GraphNode, spec: NodeTypeSpec) -> float:
    if spec.ref != C.DELAY:
        return 0.0
    raw: Any = node.config.get("duration_s")
    body = raw.get(ENVELOPE) if is_envelope(raw) else None
    if isinstance(body, Mapping) and body.get("kind") == "literal":
        raw = body.get("value")
    return float(raw) if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0.0


def _regex_keywords(schema: Any) -> list[str]:
    """Pointers of `pattern` / `patternProperties` in schema positions of a tenant-authored schema."""
    found: list[str] = []
    stack: list[tuple[Any, str]] = [(schema, "")]
    while stack:
        node, path = stack.pop()
        if not isinstance(node, Mapping):
            continue
        found += [f"{path}/{key}" for key in ("pattern", "patternProperties") if key in node]
        stack.extend((sub, path + suffix) for suffix, sub in subschemas(node))
    return sorted(found)


_CONNECTION_INVALID = "A connection is named by its id, a UUID."
_SENSITIVE_LITERAL = (
    "A sensitive value can't be written into the workflow: pass it in the run's input, in a field marked sensitive."
)


_SCHEMA_LITERAL = (
    "A sensitive position can't list values (`enum`, `const`, `examples`): they'd be written into the workflow in "
    "plain text. Leave them out; check the value where it's used instead."
)
_CSV_HEADER = "Another column already has this header: each header maps to one column."
_CSV_NAME = "Another column already has this name: each column is one field of a row."
_CSV_IDENT = "Column names are lowercase identifiers, and not `in`, `true`, `false` or `null`."
_CSV_VALUES = "An `enum` column lists its values, and only an `enum` column has them."
_CSV_SENSITIVE_VALUES = (
    "A sensitive column can't list its values: they'd be written into the workflow. Make it a `string` column."
)
_CSV_INPUT_ROOT = (
    "A workflow that takes a CSV keeps its input schema plain at the root (`properties`, `required`, "
    "`additionalProperties`, `$defs` and annotations): this keyword could refuse the file's `rows` and `row_count`, "
    "or make their count sensitive. Move the constraint into a property's own schema."
)
_CSV_REQUIRED = "A required column takes no default: an empty cell is refused, so the default would never apply."
_CSV_DEFAULT = (
    "The default isn't a value of the column's type, as a cell would be converted: a number for `integer` and "
    "`number`, true or false for `boolean`, one of the values for `enum`, lowercase colon form for `mac`, and "
    "an address or network as Python's `ipaddress` writes it for `ip` and `cidr` (no host bits set)."
)
_RESERVED = "`rows` and `row_count` are a CSV's: declare the file in `settings.csv`, and its rows arrive there."
_CSV_TARGET = "This workflow takes a CSV file, which only a start with an upload supplies: no workflow can start it."
_RESERVED_FIX = "Rename the key: a run's data never holds `$claim`."


_RUN_ROOTS = frozenset((*cel_check.ROOTS, *cel_check.ITEM_ROOTS))


def _cel_writes(expr: str) -> bool:
    """Whether a CEL expression writes a fixed value. One that reads no run data (none of its free identifiers is a
    root: a comprehension's own variable isn't free, and `string` or `int` is a built-in type) gives the same value
    every run, the functions being pure: written into the workflow as a literal would be, refused wherever the caller
    found a part could be marked. One that doesn't parse is reported where it's checked."""
    try:
        parsed = cel_runtime.parse(expr)
    except cel_runtime.CompileError:
        return False
    names = cel_ast.global_idents(parsed.expr)
    return not any(n.lstrip(".").split(".")[0] in _RUN_ROOTS for n in names)  # `.trigger`: the root, from the top


def _writes_sensitive(value: Value, root: Mapping[str, Any], pointer: Pointer) -> bool:
    """Whether a value envelope writes a literal at a sensitive position (§3.8), read from the config's root as a
    literal written in place is (a tuple position, a union's branches, a pattern, a local `$ref`; never one resolved
    subschema, which those defeat): the literal itself or a reference's default, at it or holding a part the schema
    marks; a template's default or text (all of it, without a reference); a CEL expression that reads no run data
    (`_cel_writes`), where a part may be marked. Null and the empty string are written too; empty text beside a
    reference writes nothing."""
    marked = is_marked(root, pointer)
    if isinstance(value, LiteralValue):
        return marked or bool(marked_positions_at(value.value, root, pointer))
    if isinstance(value, RefValue):
        return value.has_default and (marked or bool(marked_positions_at(value.default, root, pointer)))
    if isinstance(value, CelValue):
        return may_hold_marked(root, pointer) and _cel_writes(value.expr)
    refs = [p for p in value.parts if isinstance(p, TemplateRef)]
    text = "".join(p for p in value.parts if isinstance(p, str))
    return marked and (not refs or bool(text) or any(p.default is not None for p in refs))


_SCHEMA_LITERALS = ("default", "enum", "const", "examples")  # what a schema writes of its instances


def _sensitive_schema_literals(label: str, schema: Mapping[str, Any]) -> list[Diagnostic]:
    """A literal a schema writes — a `default`, an `enum`'s values, a `const`, `examples` — at a position it marks
    sensitive, or holding a part it does (engine 2b spec §3.8): a secret written into the version, even null or empty;
    an omitted one is what's allowed. Each is found where it's written: nested, in a union's branch, or in a definition
    that a sensitive position reaches through a local `$ref`. A start form masks a sensitive field's enum and default,
    but that never protected the published graph; versions published before this rule keep their masking."""
    found: dict[tuple[str, str], None] = {}  # (where, keyword), in document order
    seen: set[tuple[str, bool]] = set()

    def instances(node: Mapping[str, Any], key: str) -> list[Any]:
        value = node[key]
        return list(value) if key in ("enum", "examples") and isinstance(value, list) else [value]

    def walk(node: Any, path: str, inherited: bool) -> None:
        if not isinstance(node, Mapping) or (path, inherited) in seen:
            return
        seen.add((path, inherited))
        here = inherited or any(b.get(SENSITIVE) is True for b in expand(node, schema))
        for key in _SCHEMA_LITERALS:
            if key in node and (here or any(marked_positions(v, node, schema) for v in instances(node, key))):
                found[(path, key)] = None
        for suffix, sub in subschemas(node):
            walk(sub, path + suffix, here)
        ref = node.get("$ref")
        if here and isinstance(ref, str) and ref.startswith(REF_PREFIX):  # the definition, sensitive from here
            walk(resolve(schema, ref), ref[1:], True)

    walk(schema, "", False)
    return [
        Diagnostic(code="sensitive.default", field=f"/settings/{label}{where}", message=_SENSITIVE_LITERAL)
        if key == "default"
        else Diagnostic(code="sensitive.literal", field=f"/settings/{label}{where}/{key}", message=_SCHEMA_LITERAL)
        for where, key in found
    ]


def _csv_declaration(csv: CsvSettings | None) -> list[Diagnostic]:
    """A CSV declaration's columns (engine 2b spec §8.1): unique headers and identifier names, an enum's values, and a
    default that's its type's canonical value, never on a sensitive column (§3.8) nor beside `required`."""
    out: list[Diagnostic] = []
    headers: set[str] = set()
    names: set[str] = set()
    for i, c in enumerate(csv.columns if csv else ()):
        where = f"/settings/csv/columns/{i}"
        if c.header in headers:
            out.append(Diagnostic(code="csv.duplicate_header", field=f"{where}/header", message=_CSV_HEADER))
        if c.name in names:
            out.append(Diagnostic(code="csv.duplicate_name", field=f"{where}/name", message=_CSV_NAME))
        elif not IDENT.fullmatch(c.name) or c.name in CEL_KEYWORDS:
            out.append(Diagnostic(code="csv.invalid_name", field=f"{where}/name", message=_CSV_IDENT))
        headers.add(c.header)
        names.add(c.name)
        if (c.type == "enum") != (c.values is not None):
            out.append(Diagnostic(code="csv.enum_values", field=f"{where}/values", message=_CSV_VALUES))
        elif c.sensitive and c.values is not None:  # literals in the published graph (§3.8)
            out.append(Diagnostic(code="sensitive.literal", field=f"{where}/values", message=_CSV_SENSITIVE_VALUES))
        if "default" not in c.model_fields_set:
            continue
        if c.sensitive:
            out.append(Diagnostic(code="sensitive.default", field=f"{where}/default", message=_SENSITIVE_LITERAL))
        elif c.required:
            out.append(Diagnostic(code="csv.required_default", field=f"{where}/default", message=_CSV_REQUIRED))
        elif not is_canonical(c.type, c.default, c.values):
            out.append(Diagnostic(code="csv.bad_default", field=f"{where}/default", message=_CSV_DEFAULT))
    return out


def _settings(graph: Graph) -> list[Diagnostic]:
    st = graph.settings
    out: list[Diagnostic] = []
    for label, schema in (("input_schema", st.input_schema), ("vars_schema", st.vars_schema)):
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as e:
            out.append(
                Diagnostic(
                    code="settings.invalid_schema",
                    field=f"/settings/{label}",
                    message=f"Not a valid JSON Schema: {e.message}",
                )
            )
            continue
        if schema.get("type", "object") != "object":
            out.append(
                Diagnostic(
                    code="settings.invalid_schema", field=f"/settings/{label}", message="It must describe an object."
                )
            )
        regexes = _regex_keywords(schema)
        out += [
            Diagnostic(
                code="settings.unsupported_keyword",
                field=f"/settings/{label}{where}",
                message="Regular-expression keywords (`pattern`, `patternProperties`) aren't supported in workflow "
                "schemas yet: Python's regex engine can take exponential time on some inputs.",
            )
            for where in regexes
        ]
        # Tenant-authored schemas: only resolvable local $refs, so validation can never raise (see schema_refs).
        out += [
            Diagnostic(code="settings.unresolvable_ref", field=f"/settings/{label}", message=f"{problem}.")
            for problem in ref_problems(schema)
        ]
    for label, schema in (("input_schema", st.input_schema), ("vars_schema", st.vars_schema)):
        if not any((d.field or "").startswith(f"/settings/{label}") for d in out):
            out += _sensitive_schema_literals(label, schema)
    out += _csv_declaration(st.csv)
    props = st.input_schema.get("properties")
    out += [
        Diagnostic(code="settings.reserved_name", field=f"/settings/input_schema/properties/{name}", message=_RESERVED)
        for name in CSV_RESERVED
        if isinstance(props, Mapping) and name in props
    ]
    out += [  # a schema that could refuse the generated `rows` would publish a CSV no start can satisfy
        Diagnostic(code="csv.input_schema", field=f"/settings/input_schema/{key}", message=_CSV_INPUT_ROOT)
        for key in st.input_schema
        if st.csv is not None and key not in CSV_INPUT_ROOT
    ]
    if any((d.field or "").startswith("/settings/vars_schema") for d in out):  # never run defaults through it
        return out
    props = st.vars_schema.get("properties", {})
    defs = st.vars_schema.get("$defs", {})
    for name, schema in props.items() if isinstance(props, Mapping) else ():
        where = f"/settings/vars_schema/properties/{name}"
        if not IDENT.fullmatch(name) or name in CEL_KEYWORDS:
            out.append(
                Diagnostic(
                    code="vars.invalid_name",
                    field=where,
                    message="Variable names are lowercase identifiers, and not `in`, `true`, `false` or `null`.",
                )
            )
        if not isinstance(schema, Mapping) or "default" not in schema:
            if not is_marked(st.vars_schema, (name,)):  # a sensitive one is null until set (`_Validator.unset`)
                out.append(
                    Diagnostic(code="vars.no_default", field=where, message="Every variable needs a default value.")
                )
        elif list(Draft202012Validator({**schema, "$defs": defs}).iter_errors(schema["default"])):
            out.append(
                Diagnostic(code="vars.bad_default", field=where, message="The default value doesn't match the type.")
            )
    places = [(f"/settings/outputs/{k}", v) for k, v in st.outputs.items()]
    places += [("/settings/input_schema", st.input_schema), ("/settings/vars_schema", st.vars_schema)]
    for where, value in places:  # the handle marker is Dewpoint's (engine 2b spec §3.2)
        if contains_marker(value):
            out.append(Diagnostic(code="value.reserved_key", field=where, message=RESERVED, fix=_RESERVED_FIX))
    for name in st.outputs:
        if not IDENT.fullmatch(name):
            out.append(
                Diagnostic(
                    code="settings.output_name",
                    field=f"/settings/outputs/{name}",
                    message="Output names are lowercase identifiers.",
                )
            )
    return out


class _Validator:
    def __init__(self, graph: Graph, s: Structure, ctx: ValidationContext, settings_ok: bool) -> None:
        self.g, self.s, self.ctx = graph, s, ctx
        self.diags: list[Diagnostic] = []
        self.live = {r: lv.analyze_region(s, r) for r in s.regions}
        self.desc = _descendants(s)
        self.out_schema: dict[uuid.UUID, Mapping[str, Any] | None] = {}
        self.item_schema: dict[uuid.UUID, Mapping[str, Any] | None] = {}
        self.pins: dict[str, str] = {}
        self.failure_handler_version_id: uuid.UUID | None = None
        self.output_schema: dict[str, Any] = {}
        self.deferred: list[tuple[uuid.UUID, Pointer, Value | ValueSyntaxError]] = []  # every loop's `collect`
        self.step_schemas: dict[str, dict[str, Any]] = {}
        vars_schema = graph.settings.vars_schema
        props = vars_schema.get("properties") if settings_ok else None
        self.vars: dict[str, Any] = dict(props) if isinstance(props, Mapping) else {}
        self.vars_root: dict[str, Any] = {"type": "object", "properties": self.vars, "additionalProperties": False}
        if settings_ok and isinstance(vars_schema.get("$defs"), Mapping):
            self.vars_root["$defs"] = vars_schema["$defs"]
        # A sensitive variable has no default (§3.8): it's null until a step sets it. Unless its type allows null,
        # every read must come after a step sure to have set it.
        self.unset = {
            name
            for name, schema in self.vars.items()
            if isinstance(schema, Mapping)
            and "default" not in schema
            and is_marked(self.vars_root, (name,))
            and not Draft202012Validator(standalone(self.vars_root, schema)).is_valid(None)
        }
        self.writers: dict[str, list[uuid.UUID]] = {}
        for n_id in s.topo:  # only the root's: a write in a loop body is refused (`_variables`)
            assignments = s.nodes[n_id].config.get("assignments")
            if s.specs[n_id].ref == C.SET_VARIABLES and s.region_of[n_id] is None and isinstance(assignments, Mapping):
                for name in assignments if not is_envelope(assignments) else ():
                    self.writers.setdefault(name, []).append(n_id)
        # `stop` anywhere, inside a loop body too, ends the whole run: outputs may miss steps that hadn't run yet
        self.has_stop = any(spec.ref == C.STOP for spec in s.specs.values())
        self.availability: dict[tuple[Any, ...], bool] = {}
        self.expressions: list[ExpressionRecord] = []
        self.connections: list[tuple[str, str, uuid.UUID, str]] = []
        self.trigger_root = trigger_schema(graph.settings.model_dump(mode="json")) if settings_ok else {}

    def err(
        self,
        code: str,
        message: str,
        *,
        node: uuid.UUID | None = None,
        fld: str | None = None,
        fix: str | None = None,
        severity: Severity = "error",
    ) -> None:
        self.diags.append(Diagnostic(code=code, message=message, node=node, field=fld, fix=fix, severity=severity))

    def run(self) -> None:
        for n in self.g.nodes:
            if n.key in CEL_KEYWORDS:
                self.err(
                    "graph.reserved_key",
                    f"`{n.key}` can't be a step key: expressions couldn't refer to it.",
                    node=n.id,
                    fix="Rename the step.",
                )
        for n_id in self.s.topo:
            self._node(self.s.nodes[n_id])
        collected: dict[uuid.UUID, dict[Pointer, Resolved | None]] = {}
        for node, pointer, value in self.deferred:
            site = site_of(self.s, node, pointer_str(pointer))
            collected.setdefault(node, {})[pointer] = self._value(site, value, None, ())
        for node, resolved in collected.items():  # a loop's output lists what `collect` gave for each item
            item = self._shape(self.s.nodes[node].config.get("collect"), ("collect",), resolved)
            self._redacts(node, "output", object_schema({"items": _list_of(item)}, []))
        self._variables()
        self._waits()
        self._outputs()
        self._failure_handler()

    # ---- per node -------------------------------------------------------------------------------------------

    def _node(self, n: GraphNode) -> None:
        spec = self.s.specs[n.id]
        self._check_literals(n, spec)
        resolved: dict[Pointer, Resolved | None] = {}
        values = list(iter_values(n.config))
        if spec.ref in (C.LOOP, C.FILTER):  # `items` first: the predicate and `collect` read its element type
            values.sort(key=lambda pv: pv[0][:1] != ("items",))
        for pointer, value in values:
            where = pointer_str(pointer)
            if not pointer or ((spec.ref, pointer[0]) in _WHOLE_LITERAL and len(pointer) == 1):
                self.err("value.literal_only", _LITERAL_ONLY, node=n.id, fld=where)
                continue
            if spec.ref == C.LOOP and pointer[0] == "collect":
                self.deferred.append((n.id, pointer, value))
                continue
            root, inner = self._value_root(n, spec, pointer)
            resolved[pointer] = self._value(site_of(self.s, n.id, where), value, root, inner)
            if spec.ref in (C.LOOP, C.FILTER) and pointer == ("items",):
                items = resolved[pointer]
                self.item_schema[n.id] = element_schema(items.schema) if items is not None else None
        if spec.ref == C.LOOP:
            items, cap = n.config.get("items"), n.config.get("item_cap", CSV_MAX_ROWS)
            if isinstance(items, list) and isinstance(cap, int) and len(items) > cap:
                self.err(
                    "loop.item_cap_exceeded",
                    f"This loop lists {len(items)} items, more than its cap of {cap}.",
                    node=n.id,
                    fld="/items",
                    fix="List fewer items, or split them over several loops.",
                )
        if spec.ref == C.RUN_WORKFLOW:
            info = self._subflow(n)
            if info is None:
                self.err(
                    "subflow.unknown",
                    "The workflow this step runs doesn't exist here or has no published version.",
                    node=n.id,
                    fld="/workflow_id",
                    fix="Publish that workflow first.",
                )
            else:
                self.pins[str(n.id)] = str(info.version_id)
        self.out_schema[n.id] = self._output_schema(n, spec, resolved)
        if spec.kind == "control":
            self._step_schemas(n, spec, resolved)

    def _step_schemas(self, n: GraphNode, spec: NodeTypeSpec, resolved: Mapping[Pointer, Resolved | None]) -> None:
        """Where a control step's row may show a sensitive value. No manifest says it: its output is made of what its
        config reads. A plugin step's row is redacted by its manifest's schemas, and an assignment by the variables'."""
        if spec.ref == C.RUN_WORKFLOW:
            self._redacts(n.id, "output", self.out_schema[n.id] or {})
        elif spec.ref == C.TRANSFORM:
            self._redacts(n.id, "output", self._shape(n.config.get("fields"), ("fields",), resolved))
        elif spec.ref == C.FILTER:  # some of its list's items, moved up as the others go
            items = self._shape(n.config.get("items"), ("items",), resolved)
            self._redacts(n.id, "output", object_schema({"items": _some_of(items)}, []))
        elif spec.ref in (C.DELAY, C.WAIT_UNTIL):  # a simulation shows its resolved config
            self._redacts(n.id, "input", self._shape(n.config, (), resolved))

    def _redacts(self, node: uuid.UUID, part: str, schema: Mapping[str, Any]) -> None:
        reduced = marking(schema)
        if may_hold_marked(reduced, ()):
            self.step_schemas.setdefault(str(node), {})[part] = reduced

    def _shape(self, value: Any, pointer: Pointer, resolved: Mapping[Pointer, Resolved | None]) -> Mapping[str, Any]:
        """The schema of what a written config value is at run time, for redaction only: each reference's schema where
        it stands, in the objects and lists written around it. A reference read at or under a marked part is marked
        whole. A literal, a formula's result and a template's text are described as nothing: they aren't redacted."""
        if is_envelope(value):
            return _typed(resolved.get(pointer))
        if isinstance(value, Mapping):
            return object_schema({k: self._shape(v, (*pointer, k), resolved) for k, v in value.items()}, [])
        if isinstance(value, list):
            parts = {str(i): self._shape(v, (*pointer, i), resolved) for i, v in enumerate(value)}
            inner = object_schema(parts, [])  # their definitions, moved to one root
            return {"type": "array", "prefixItems": list(inner["properties"].values()), "$defs": inner.get("$defs", {})}
        return {}

    def _subflow(self, n: GraphNode) -> SubflowInfo | None:
        raw = n.config.get("workflow_id")
        if not isinstance(raw, str):
            return None
        try:
            return self.ctx.subflows.get(uuid.UUID(raw))
        except ValueError:
            return None

    def _value_root(
        self, n: GraphNode, spec: NodeTypeSpec, pointer: Pointer
    ) -> tuple[Mapping[str, Any] | None, Pointer]:
        if spec.ref == C.SET_VARIABLES and pointer[0] == "assignments":
            return self.vars_root, pointer[1:]
        if spec.ref == C.RUN_WORKFLOW and pointer[0] == "input":
            info = self._subflow(n)
            return (info.input_schema if info else None), pointer[1:]
        return spec.config_schema, pointer

    def _check_literals(self, n: GraphNode, spec: NodeTypeSpec) -> None:
        for key, value in n.config.items():  # the handle marker is Dewpoint's (engine 2b spec §3.2)
            if contains_marker(value):
                self.err("value.reserved_key", RESERVED, node=n.id, fld=pointer_str((key,)), fix=_RESERVED_FIX)
        stripped, envelopes = strip_values(n.config)
        self._schema_errors(n.id, "", spec.config_schema, stripped, envelopes)
        self._sensitive_literals(n, spec, stripped, envelopes)
        props = spec.config_schema.get("properties")
        for name, prop in props.items() if isinstance(props, Mapping) else ():
            kinds = prop.get(KINDS) if isinstance(prop, Mapping) else None
            written = name in n.config and not is_envelope(n.config[name])
            if isinstance(kinds, list) and "literal" not in kinds and written:
                self.err(
                    "value.kind_not_allowed",
                    f"This field accepts only: {', '.join(sorted(kinds))}.",
                    node=n.id,
                    fld=pointer_str((name,)),
                )
        if not isinstance(stripped, dict):
            return
        self._connections(n, props, stripped)
        if spec.ref == C.SET_VARIABLES and isinstance(stripped.get("assignments"), dict):
            for name, value in stripped["assignments"].items():
                if name in self.vars:
                    inner = [p[2:] for p in envelopes if p[:2] == ("assignments", name)]
                    schema = standalone(self.vars_root, self.vars[name])
                    self._schema_errors(n.id, pointer_str(("assignments", name)), schema, value, inner)
        if spec.ref == C.RUN_WORKFLOW:
            info = self._subflow(n)
            if info is not None and info.declares_csv:
                self.err("subflow.csv_target", _CSV_TARGET, node=n.id, fld="/workflow_id")
            if info is not None:
                inner = [p[1:] for p in envelopes if p[:1] == ("input",)]
                self._schema_errors(n.id, "/input", info.input_schema, stripped.get("input", {}), inner)

    def _connections(self, n: GraphNode, props: Any, stripped: Mapping[str, Any]) -> None:
        """Every connection the node names (plugins-3 D6): a top-level field the node type marks, written as a literal
        UUID (an envelope is refused as any literal-only field's is). Publish checks each against the tenant's."""
        for name, prop in props.items() if isinstance(props, Mapping) else ():
            wanted = prop.get(CONNECTION) if isinstance(prop, Mapping) else None
            value = stripped.get(name)
            if not isinstance(wanted, str) or value is None or is_envelope(n.config.get(name)):
                continue
            try:
                named = uuid.UUID(value) if isinstance(value, str) else None
            except ValueError:
                named = None
            if named is None:
                self.err("connection.invalid", _CONNECTION_INVALID, node=n.id, fld=pointer_str((name,)))
                continue
            self.connections.append((str(n.id), pointer_str((name,)), named, wanted))

    def _sensitive_literals(self, n: GraphNode, spec: NodeTypeSpec, stripped: Any, envelopes: list[Pointer]) -> None:
        """Config written as literals where a schema marks it sensitive (engine 2b spec §3.8): the node's own config,
        a variable an assignment writes, a child's input. Envelopes are checked where they're resolved (`_value`)."""
        own: Any = stripped
        parts: list[tuple[str, Any, Mapping[str, Any] | None]] = []
        if isinstance(stripped, dict) and spec.ref == C.SET_VARIABLES:
            own = {k: v for k, v in stripped.items() if k != "assignments"}
            parts.append(("/assignments", stripped.get("assignments"), self.vars_root))
        elif isinstance(stripped, dict) and spec.ref == C.RUN_WORKFLOW:
            own = {k: v for k, v in stripped.items() if k != "input"}
            info = self._subflow(n)
            parts.append(("/input", stripped.get("input"), info.input_schema if info else None))
        parts.append(("", own, spec.config_schema))
        for prefix, value, schema in parts:
            depth = prefix.count("/")
            holes = {pointer_str(p[depth:]) for p in envelopes if pointer_str(p[:depth]) == prefix}
            if isinstance(schema, Mapping):
                for where in marked_positions(value, schema, holes=holes):
                    self.err("sensitive.literal", _SENSITIVE_LITERAL, node=n.id, fld=prefix + where)

    def _schema_errors(
        self, node: uuid.UUID, prefix: str, schema: Mapping[str, Any], instance: Any, envelopes: list[Pointer]
    ) -> None:
        for path, message in problems(schema, instance):
            if any(path[: len(p)] == p for p in envelopes):
                continue  # computed at run time; checked through its reference type instead
            # Said without the value: jsonschema quotes it, and it may be sensitive (ledger M25).
            self.err("config.invalid", message, node=node, fld=prefix + pointer_str(path))

    def _output_schema(
        self, n: GraphNode, spec: NodeTypeSpec, resolved: Mapping[Pointer, Resolved | None]
    ) -> Mapping[str, Any] | None:
        if spec.ref == C.RUN_WORKFLOW:
            info = self._subflow(n)
            return info.output_schema if info else None
        if spec.ref == C.TRANSFORM:
            fields = n.config.get("fields")
            if not isinstance(fields, Mapping) or is_envelope(fields):
                return None
            props: dict[str, Mapping[str, Any]] = {}
            required: list[str] = []
            for name in sorted(fields):
                if is_envelope(fields[name]):
                    r = resolved.get(("fields", name))
                    props[name] = _typed(r)
                    if r is not None and not r.conditional:
                        required.append(name)
                else:
                    props[name] = {"type": literal_type(fields[name])}
                    required.append(name)
            return object_schema(props, required)
        return spec.output_schema

    # ---- values ---------------------------------------------------------------------------------------------

    def _value(
        self, site: _Site, value: Value | ValueSyntaxError, root: Mapping[str, Any] | None, pointer: Pointer
    ) -> Resolved | None:
        if isinstance(value, ValueSyntaxError):
            self.err("value.syntax", value.message, node=site.node, fld=site.field)
            return None
        target = target_schema(root, pointer) if root is not None else None
        if (
            root is not None
            and value.kind != "literal"
            and (literal_on_path(root, pointer) or contains_literal(root, target))
        ):
            self.err("value.literal_only", _LITERAL_ONLY, node=site.node, fld=site.field)
            return None
        kinds = allowed_kinds(root, pointer) if root is not None else None
        if kinds is not None and value.kind not in kinds:
            self.err(
                "value.kind_not_allowed",
                f"This field accepts only: {', '.join(sorted(kinds))}.",
                node=site.node,
                fld=site.field,
            )
            return None
        if root is not None and _writes_sensitive(value, root, pointer):
            self.err("sensitive.literal", _SENSITIVE_LITERAL, node=site.node, fld=site.field)
        if isinstance(value, LiteralValue):
            self._check_instance(site, target, value.value)
            return Resolved({"type": literal_type(value.value)}, False)
        if isinstance(value, RefValue):
            return self._ref_value(site, value, target)
        if isinstance(value, TemplateValue):
            return self._template(site, value, target)
        return self._cel(site, value, target)

    def _cel(self, site: _Site, value: CelValue, target: Mapping[str, Any] | None) -> Resolved | None:
        context = _CelSite(self, site)
        result = cel_check.check(
            value.expr, target, context, node=str(site.node) if site.node else None, field=site.field
        )
        if result.record is not None:
            self.expressions.append(result.record)
        return result.resolved

    def _check_instance(self, site: _Site, schema: Mapping[str, Any] | None, instance: Any) -> None:
        if schema is None:
            return
        for path, message in problems(schema, instance):
            self.err("config.invalid", message, node=site.node, fld=site.field + pointer_str(path))

    def _ref_value(self, site: _Site, value: RefValue, target: Mapping[str, Any] | None) -> Resolved | None:
        resolved = self._resolve(site, value.path)
        if resolved is None:
            return None
        if resolved.conditional and not value.has_default:
            self.err(
                "ref.conditional",
                f"`{value.path.text}` may be missing when this runs: a branch may skip it, or the field is optional.",
                node=site.node,
                fld=site.field,
                fix="Add a default value.",
            )
        if not compatible(resolved.schema, target):
            self.err(
                "ref.type_mismatch",
                f"`{value.path.text}` is {describe(resolved.schema)}, but this field expects {describe(target)}.",
                node=site.node,
                fld=site.field,
            )
        if not value.has_default:
            return resolved
        self._check_instance(site, target, value.default)
        return Resolved(widen(resolved.schema, value.default), False, marked=resolved.marked)

    def _template(self, site: _Site, value: TemplateValue, target: Mapping[str, Any] | None) -> Resolved:
        if target is not None and not compatible({"type": "string"}, target):
            self.err(
                "template.not_string", "Text with references can only fill text fields.", node=site.node, fld=site.field
            )
        for part in value.parts:
            if not isinstance(part, TemplateRef):
                continue
            r = self._resolve(site, part.path)
            if r is None:
                continue
            if r.conditional and part.default is None:
                self.err(
                    "ref.conditional",
                    f"`{part.path.text}` may be missing when this runs.",
                    node=site.node,
                    fld=site.field,
                    fix="Give this part a default.",
                )
            types = json_types(r.schema)
            if types is not None and types & {"object", "array"}:
                self.err(
                    "template.part_not_scalar",
                    f"`{part.path.text}` is {describe(r.schema)}; only text, numbers and booleans go into text.",
                    node=site.node,
                    fld=site.field,
                )
        return Resolved({"type": "string"}, False)

    # ---- references -----------------------------------------------------------------------------------------

    def _resolve(self, site: _Site, p: RefPath, *, report: bool = True) -> Resolved | None:
        """`report=False` answers a question (e.g. is this path a typed list?) without adding diagnostics."""
        mark = len(self.diags)
        resolved = self._resolve_typed(site, p)
        if not report:
            del self.diags[mark:]
        if resolved is None:
            return None
        return dataclasses.replace(resolved, sensitive=self.sensitive(site, p), marked=self._marks(site, p, is_marked))

    def sensitive(self, site: _Site, p: RefPath) -> bool:
        """Whether a read of `p` lies at, under or over a part its schema marks `x-sensitive`: the input schema's, the
        variables', a node's output schema's or a loop's element's. What a run shows of it is redacted there."""
        return self._marks(site, p, may_hold_marked)

    def _marks(self, site: _Site, p: RefPath, test: Callable[[Mapping[str, Any], tuple[str | int, ...]], bool]) -> bool:
        """`test` (`may_hold_marked`, or `is_marked`: at or under a marked part only) of `p` in the schema it reads."""
        if p.root == "trigger":
            return test(self.trigger_root, p.rest)
        if p.root == "vars":
            return p.name is not None and test(self.vars_root, (str(p.name), *p.rest))
        if p.root in ("run", "index") or p.section in ("index", "error"):
            return False
        if p.root in ("item", "loops"):
            loop = site.item_node if p.root == "item" else self.s.by_key.get(str(p.name))
            schema = self.item_schema.get(loop) if loop is not None else None
        else:
            producer = self.s.by_key.get(str(p.name))
            schema = self.out_schema.get(producer) if producer is not None else None
        return schema is not None and test(schema, p.rest)

    def _resolve_typed(self, site: _Site, p: RefPath) -> Resolved | None:
        try:
            if p.root == "trigger":
                return navigate(self.trigger_root, p.rest)
            if p.root == "run":
                return Resolved(RUN_SCHEMAS[str(p.section)], False)
            if p.root == "vars":
                if p.name not in self.vars:
                    self.err(
                        "ref.unknown_var", f"`{p.name}` isn't a declared variable.", node=site.node, fld=site.field
                    )
                    return None
                if p.name in self.unset and not self._set_before(site, str(p.name)):
                    self.err(
                        "vars.unassigned",
                        f"`vars.{p.name}` has no default, so it's null until a step sets it, and its type doesn't "
                        "allow null.",
                        node=site.node,
                        fld=site.field,
                        fix="Set it in a step that always runs before this one, or allow null in its type.",
                    )
                return navigate(self.vars_root, p.rest, start=self.vars[str(p.name)])
            if p.root in ("item", "index", "loops"):
                return self._resolve_loop(site, p)
            return self._resolve_step(site, p)
        except PathError as e:
            self.err("ref.unknown_field", f"`{p.text}`: {e}", node=site.node, fld=site.field)
            return None

    def _resolve_loop(self, site: _Site, p: RefPath) -> Resolved | None:
        if p.root in ("item", "index"):
            loop = site.item_node
            if loop is None:
                self.err(
                    "ref.loop_outside",
                    "`item` and `index` exist only inside a loop body or a filter predicate.",
                    node=site.node,
                    fld=site.field,
                )
                return None
        else:
            found = self.s.by_key.get(str(p.name))
            if found is None or self.s.specs[found].ref != C.LOOP:
                self.err("ref.unknown_step", f"There's no loop called `{p.name}`.", node=site.node, fld=site.field)
                return None
            if found not in self.s.chain(site.region):
                self.err(
                    "ref.loop_outside",
                    f"`{p.text}` is only available inside loop `{p.name}`.",
                    node=site.node,
                    fld=site.field,
                )
                return None
            loop = found
        if p.section == "index":
            return Resolved({"type": "integer"}, False)
        item = self.item_schema.get(loop)
        if item is None:
            return Resolved(None, bool(p.rest), missing=bool(p.rest))
        return navigate(item, p.rest)

    def _resolve_step(self, site: _Site, p: RefPath) -> Resolved | None:
        producer = self.s.by_key.get(str(p.name))
        if producer is None:
            self.err("ref.unknown_step", f"There's no step called `{p.name}`.", node=site.node, fld=site.field)
            return None
        home = self.s.region_of[producer]
        chain = self.s.chain(site.region)
        if home not in chain:
            self.err(
                "ref.out_of_scope",
                f"`{p.name}` runs inside a loop body, so its result isn't available here.",
                node=site.node,
                fld=site.field,
                fix="Return it through the loop's `collect` value.",
            )
            return None
        region = self.live[home]
        found = self._consumer(site, home, producer)
        if found is None:
            return None
        consumer, upstream, consumer_key = found
        if not upstream:
            self.err(
                "ref.not_upstream",
                f"`{p.name}` doesn't run before this step.",
                node=site.node,
                fld=site.field,
                fix="Connect it upstream of this step.",
            )
            return None
        on_error = self.s.nodes[producer].options.on_error
        if p.section == "error":
            if on_error == "fail":
                self.err(
                    "ref.no_error_output",
                    f"`{p.name}` stops the run when it fails, so it never has an error value.",
                    node=site.node,
                    fld=site.field,
                    fix="Set its error behaviour to continue or to an error output.",
                )
                return None
            available = on_error == "port" and self._implies(home, consumer_key, consumer, producer, "err", region)
            r = navigate(ERROR_SCHEMA, p.rest)
            return dataclasses.replace(
                r, conditional=r.conditional or not available, missing=r.missing or not available
            )
        available = on_error != "continue" and self._implies(home, consumer_key, consumer, producer, "ok", region)
        if site.at_exit and site.region is None and self.has_stop:
            available = False  # `stop` may end the run while this step is still pending
        schema = self.out_schema.get(producer)
        if schema is None:  # only when the producer is already reported (unknown sub-flow): don't add noise
            return Resolved(None, not available, missing=not available)
        r = navigate(schema, p.rest)
        return dataclasses.replace(r, conditional=r.conditional or not available, missing=r.missing or not available)

    def _consumer(
        self, site: _Site, home: uuid.UUID | None, producer: uuid.UUID
    ) -> tuple[lv.Cond, bool, tuple[Any, ...]] | None:
        """When `site` runs, as `home`'s liveness sees it (the site, or the loop node in `home` containing it), whether
        `producer` runs before that, and the memo key. None: no node in `home` contains the site."""
        region = self.live[home]
        if home == site.region and site.at_exit:
            return region.exit, True, ("exit",)
        if home == site.region and site.node is not None:
            return region.live[site.node], site.node in self.desc[producer], ("node", site.node)
        chain = self.s.chain(site.region)
        ancestor = chain[chain.index(home) - 1]  # the loop node, in `home`, that contains the consumer
        if ancestor is None:
            return None
        return region.live[ancestor], ancestor in self.desc[producer], ("node", ancestor)

    def _set_before(self, site: _Site, name: str) -> bool:
        """Whether a step sure to have set variable `name` has run when `site` reads it (spec §4.3 path availability,
        as for a step's output)."""
        if site.at_exit and site.region is None and self.has_stop:
            return False  # `stop` may end the run before any of them ran
        for writer in self.writers.get(name, ()):
            found = self._consumer(site, None, writer)
            if found is None or not found[1] or self.s.nodes[writer].options.on_error == "continue":
                continue
            if self._implies(None, found[2], found[0], writer, "ok", self.live[None]):
                return True
        return False

    def _declared_optional(self, site: _Site, p: RefPath) -> tuple[int, ...]:
        """Positions in `p.rest` the schema declares optional (spec §4.3): CEL guards them, references default them."""
        return self._declared(site, p, declared_optional)

    def _declared_non_object(self, site: _Site, p: RefPath) -> tuple[int, ...]:
        """Positions in `p.rest` the schema declares may not be objects: CEL guards reads below them (4c-2a)."""
        return self._declared(site, p, declared_non_object)

    def _declared_nullable(self, site: _Site, p: RefPath) -> tuple[int, ...]:
        """Positions in `p.rest` the schema declares may be null (spec §4.3): CEL guards reads below them."""
        return self._declared(site, p, declared_nullable)

    def _declared(
        self, site: _Site, p: RefPath, find: Callable[[Any, Sequence[str | int], Any], tuple[int, ...]]
    ) -> tuple[int, ...]:
        if p.root == "trigger":
            return find(self.trigger_root, p.rest, None)
        if p.root == "vars" and p.name in self.vars:
            return find(self.vars_root, p.rest, self.vars[str(p.name)])
        if p.root in ("item", "loops") and p.section == "item":
            loop = site.item_node if p.root == "item" else self.s.by_key.get(str(p.name))
            return find(self.item_schema.get(loop) if loop else None, p.rest, None)
        if p.root == "steps":
            producer = self.s.by_key.get(str(p.name))
            schema = ERROR_SCHEMA if p.section == "error" else self.out_schema.get(producer) if producer else None
            return find(schema, p.rest, None)
        return ()

    def _implies(
        self,
        home: uuid.UUID | None,
        consumer_key: tuple[Any, ...],
        consumer: lv.Cond,
        producer: uuid.UUID,
        outcome: str,
        region: lv.RegionLiveness,
    ) -> bool:
        """lv.implies, memoized: many references share a consumer and a producer, and each check can cost
        MAX_TERMS² term comparisons."""
        key = (home, consumer_key, producer, outcome)
        if key not in self.availability:
            target = region.err[producer] if outcome == "err" else region.ok[producer]
            self.availability[key] = lv.implies(consumer, target)
        return self.availability[key]

    # ---- whole-graph checks ---------------------------------------------------------------------------------

    def _variables(self) -> None:
        writers: dict[str, list[uuid.UUID]] = {}
        for n_id in self.s.topo:
            n = self.s.nodes[n_id]
            if self.s.specs[n_id].ref != C.SET_VARIABLES:
                continue
            if self.s.region_of[n_id] is not None:
                self.err(
                    "vars.write_in_loop",
                    "Variables can't be set inside a loop body.",
                    node=n_id,
                    fix="Return per-item results through the loop's `collect` value.",
                )
                continue
            assignments = n.config.get("assignments")
            if not isinstance(assignments, Mapping) or is_envelope(assignments):
                continue
            for name in assignments:
                if name not in self.vars:
                    self.err(
                        "vars.undeclared",
                        f"`{name}` isn't declared.",
                        node=n_id,
                        fld=pointer_str(("assignments", name)),
                        fix="Declare it in the workflow's variables.",
                    )
                    continue
                writers.setdefault(name, []).append(n_id)
        root = self.live[None]
        for name, nodes in writers.items():
            for i, a in enumerate(nodes):
                for b in nodes[i + 1 :]:
                    ordered = b in self.desc[a] or a in self.desc[b]
                    if not ordered and not lv.exclusive(root.live[a], root.live[b]):
                        self.err(
                            "vars.concurrent_writers",
                            f"`{self.s.nodes[a].key}` and `{self.s.nodes[b].key}` can both set `{name}` at once.",
                            node=b,
                            fix="Order them, or put them on exclusive branches.",
                        )

    def _waits(self) -> None:
        limit = self.ctx.max_run_duration.total_seconds()
        longest: dict[uuid.UUID, float] = {}
        for n_id in self.s.topo:
            before = max((longest[e.source.node] for e in self.s.in_edges[n_id]), default=0.0)
            own = _static_delay(self.s.nodes[n_id], self.s.specs[n_id])
            longest[n_id] = before + own
            if own and longest[n_id] > limit:
                self.err(
                    "wait.exceeds_deadline",
                    f"Waits on this path add up to {longest[n_id] / 86_400:.1f} days, more than the "
                    f"{limit / 86_400:.0f}-day run limit.",
                    node=n_id,
                )

    def _outputs(self) -> None:
        props: dict[str, Mapping[str, Any]] = {}
        required: list[str] = []
        for name in sorted(self.g.settings.outputs):
            raw = self.g.settings.outputs[name]
            where = pointer_str(("settings", "outputs", name))
            if is_envelope(raw):
                [(_, value)] = list(iter_values(raw))
                r = self._value(_Site(None, where, None, at_exit=True), value, None, ())
                props[name] = _typed(r)
                if r is not None and not r.conditional:
                    required.append(name)
                continue
            for pointer, value in iter_values(raw):
                self._value(_Site(None, where + pointer_str(pointer), None, at_exit=True), value, None, ())
            props[name] = {"type": literal_type(raw)}
            required.append(name)
        self.output_schema = object_schema(props, required)

    def _failure_handler(self) -> None:
        workflow = self.g.settings.failure_handler
        if workflow is None:
            return
        info = self.ctx.subflows.get(workflow)
        if info is None:
            self.err(
                "subflow.unknown",
                "The failure-handler workflow doesn't exist here or has no published version.",
                fld="/settings/failure_handler",
            )
        else:
            self.failure_handler_version_id = info.version_id
            if info.declares_csv:
                self.err("subflow.csv_target", _CSV_TARGET, fld="/settings/failure_handler")


class _CelSite:
    """The validator's view for one CEL value (cel_check.CelContext)."""

    def __init__(self, v: _Validator, site: _Site) -> None:
        self.v, self.site = v, site
        self.has_item = site.item_node is not None

    def resolve(self, path: RefPath, *, report: bool) -> Resolved | None:
        return self.v._resolve(self.site, path, report=report)

    def optional_fields(self, path: RefPath) -> tuple[int, ...]:
        return self.v._declared_optional(self.site, path)

    def nullable_fields(self, path: RefPath) -> tuple[int, ...]:
        return self.v._declared_nullable(self.site, path)

    def non_object_fields(self, path: RefPath) -> tuple[int, ...]:
        return self.v._declared_non_object(self.site, path)

    def error(self, code: str, message: str, *, fix: str | None = None, severity: Severity = "error") -> None:
        self.v.err(code, message, node=self.site.node, fld=self.site.field, fix=fix, severity=severity)


PICKER = "x-dewpoint-picker"  # a start-form field listing a node type's options through a connection (plugins-3 D19)
_PICKER_KEYS = frozenset({"node", "field", "connection"})
_PICKER_INVALID = "A picker is {node: a node type version, field: one of its options fields, connection: a UUID}."
_PICKER_NODE = "No active node type of that version: a picker needs one."
_PICKER_FIELD = "That field isn't one the node type lists options for."
_PICKER_STRING = "A picked value is text: the field must be of type string."
_PICKER_TOP = "A picker is a top-level field of the input schema: the start form shows only those."

type Picker = tuple[str, str, str, uuid.UUID, tuple[str, ...]]


def picker_refs(graph: Graph) -> set[str]:
    """The node type versions the start-form pickers name, which the catalog must hold to check them."""
    props = graph.settings.input_schema.get("properties")
    found: set[str] = set()
    for prop in props.values() if isinstance(props, Mapping) else ():
        picker = prop.get(PICKER) if isinstance(prop, Mapping) else None
        node = picker.get("node") if isinstance(picker, Mapping) else None
        if isinstance(node, str) and "@" in node:
            found.add(node)
    return found


def _pickers(graph: Graph, catalog: Catalog) -> tuple[list[Diagnostic], list[Picker]]:
    """Every start-form picker (plugins-3 D19): its shape and its node's options field here, its connection at
    publish (which records it, so it can't be deleted while it's in use)."""
    schema = graph.settings.input_schema
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    out: list[Diagnostic] = []
    found: list[Picker] = []
    for name, prop in props.items() if isinstance(props, Mapping) else ():
        if not isinstance(prop, Mapping) or PICKER not in prop:
            continue
        where = f"/settings/input_schema/properties{pointer_str((name, PICKER))}"
        picker = prop[PICKER]
        if (
            not isinstance(picker, Mapping)
            or set(picker) != _PICKER_KEYS
            or not all(isinstance(picker[k], str) for k in _PICKER_KEYS)
        ):
            out.append(Diagnostic(code="picker.invalid", field=where, message=_PICKER_INVALID))
            continue
        try:
            connection = uuid.UUID(picker["connection"])
        except ValueError:
            out.append(Diagnostic(code="picker.invalid", field=where, message=_PICKER_INVALID))
            continue
        spec = catalog.get(picker["node"])
        if spec is None:
            out.append(Diagnostic(code="picker.unknown_node", field=where, message=_PICKER_NODE))
        elif picker["field"] not in spec.options:
            out.append(Diagnostic(code="picker.not_an_options_field", field=where, message=_PICKER_FIELD))
        elif prop.get("type") != "string":
            out.append(Diagnostic(code="picker.not_a_string", field=where, message=_PICKER_STRING))
        else:
            found.append((str(name), spec.ref, picker["field"], connection, spec.credentials))
    if isinstance(schema, Mapping) and marked_below_top(schema, PICKER):
        out.append(Diagnostic(code="picker.not_top_level", field="/settings/input_schema", message=_PICKER_TOP))
    return out, found


def picker_problems(diagnostics: Sequence[Diagnostic]) -> bool:
    return any(d.code.startswith("picker.") for d in diagnostics)


@dataclass(frozen=True)
class Analysis:
    """The validator's analysis, for the questions validation itself
    doesn't ask: what a field can read (B6, `scope.py`). `validator` is None when the graph's structure stops it."""

    settings: tuple[Diagnostic, ...]
    pickers: tuple[tuple[str, str, str, uuid.UUID, tuple[str, ...]], ...]
    structural: tuple[Diagnostic, ...]
    structure: Structure | None
    validator: _Validator | None


def analyze(graph: Graph, ctx: ValidationContext) -> Analysis:
    settings = _settings(graph)
    if not any((d.field or "").startswith("/settings/input_schema") for d in settings):
        picker_diags, pickers = _pickers(graph, ctx.catalog)
        settings += picker_diags
    else:
        pickers = []
    structure, structural = analyze_structure(graph, ctx.catalog)
    if structure is None:
        return Analysis(tuple(settings), tuple(pickers), tuple(structural), None, None)
    unusable = ("settings.invalid_schema", "settings.unresolvable_ref", "settings.unsupported_keyword")
    settings_ok = not any(d.code in unusable for d in settings)
    v = _Validator(graph, structure, ctx, settings_ok)
    v.run()
    return Analysis(tuple(settings), tuple(pickers), tuple(structural), structure, v)


def validate(graph: Graph, ctx: ValidationContext) -> ValidationResult:
    a = analyze(graph, ctx)
    node_refs = tuple(sorted({n.type for n in graph.nodes}))
    if a.structure is None or a.validator is None:
        return ValidationResult(tuple([*a.settings, *a.structural]), node_refs)
    v = a.validator
    return ValidationResult(
        diagnostics=tuple([*a.settings, *a.structural, *v.diags]),
        node_refs=node_refs,
        subflow_pins=dict(v.pins),
        failure_handler_version_id=v.failure_handler_version_id,
        output_schema=v.output_schema,
        expressions=tuple(sorted(v.expressions, key=lambda r: (r.node or "", r.field))),
        connections=tuple(sorted(v.connections, key=lambda c: (c[0], c[1]))),
        pickers=a.pickers if not picker_problems(list(a.settings)) else (),
        conditional_steps=tuple(sorted(str(n) for n in conditional_steps(a.structure, v.live))),
        step_schemas=dict(sorted(v.step_schemas.items())),
    )
