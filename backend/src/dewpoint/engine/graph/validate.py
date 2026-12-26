# SPDX-License-Identifier: Apache-2.0
"""Publish-time validation of a workflow graph (spec §4). Pure: the caller loads the catalog and sub-flow data."""

import dataclasses
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from typing import Any, Final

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
    ONE_PART,
    ROOT_ONLY,
    PathError,
    Resolved,
    Size,
    Sizes,
    TooLarge,
    Work,
    allowed_kinds,
    closed_object,
    compatible,
    contains_literal,
    declared_non_object,
    declared_nullable,
    declared_optional,
    describe,
    element_schema,
    holding,
    json_types,
    literal_on_path,
    literal_type,
    moved,
    navigate,
    object_size,
    standalone,
    target_schema,
    widen,
    without_nested_dialects,
)
from dewpoint.engine.graph.sensitive_writes import (
    _SENSITIVE_LITERAL,
    SCAN_STEPS,
    Scan,
    child_workflow,
    covered_literals,
    declared_root,
    graph_writes,
    outer_field,
    schema_write,
    unread_schema_writes,
    value_root,
    written_root,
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
from dewpoint.engine.schema_check import Budget, TooCostly, Unread, fits, unread
from dewpoint.engine.schema_refs import MAX_DEPTH as MAX_SCHEMA_DEPTH
from dewpoint.engine.schema_refs import MAX_PARTS, UNSUPPORTED, extent, ref_problems
from dewpoint.engine.sensitive import (
    SENSITIVE,
    Spend,
    all_elements,
    expand,
    holds_mark,
    marking,
    unread_marks,
)
from dewpoint.sdk.fields import CONNECTION, KINDS

MAX_SUBFLOW_DEPTH = 5
VALIDATION_STEPS: Final = 1_000_000  # for every check of a value against a schema in one validation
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


def _marked_whole(schema: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return {**(schema or {}), SENSITIVE: True}


def _list_of(item: Mapping[str, Any]) -> dict[str, Any]:
    """A list schema of `item`s, with `item`'s definitions."""
    inner = {k: v for k, v in item.items() if k not in ROOT_ONLY}
    return {"type": "array", "items": inner, "$defs": item.get("$defs", {})}


def _some_of(items: Mapping[str, Any]) -> dict[str, Any]:
    """A list schema of any of the elements of the list `items` describes, at any position: sensitive wherever one of
    them is, and whole if the list is."""
    branches = expand(items, items)
    out = _list_of({"anyOf": [e for e in all_elements(branches) if isinstance(e, Mapping)]})
    if any(b.get(SENSITIVE) is True for b in branches):
        out[SENSITIVE] = True
    return {**out, "$defs": items.get("$defs", {})}


class _Reads:
    """What reading a type gave, so that many references to one type read it once. A type is known by its identity: it
    is kept here, so that no other object ever has it, and nothing changes a type once it's built or read."""

    def __init__(self) -> None:
        self._known: dict[tuple[Any, ...], tuple[Any, Any]] = {}

    def of[T](self, read: Callable[..., T], schema: Any, *rest: Any) -> T:
        """`read(schema, *rest)`, or the PathError it raises. `rest`: a path (a tuple), or other schemas."""
        key = (read, id(schema), *(a if isinstance(a, tuple) else id(a) for a in rest))
        if key not in self._known:
            answer: Any
            try:
                answer = read(schema, *rest)
            except PathError as e:
                answer = e
            self._known[key] = ((schema, *rest), answer)
        answer = self._known[key][1]
        if isinstance(answer, PathError):
            raise PathError(*answer.args)
        return answer  # type: ignore[no-any-return]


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
    steps_spent: int = 0  # of the budget for checking values against schemas
    scan_spent: int = 0  # of the budget for looking for typed sensitive values

    @property
    def ok(self) -> bool:
        return not any(d.severity == "error" for d in self.diagnostics)


def referenced_workflows(graph: Graph) -> set[uuid.UUID]:
    """Workflows this graph pins (run_workflow targets and the failure handler). The caller loads their active
    versions and passes them back through ValidationContext.subflows."""
    out: set[uuid.UUID] = set()
    for n in graph.nodes:
        child = child_workflow(n.config) if n.type == C.RUN_WORKFLOW else None
        if child is not None:
            out.add(child)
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


_TOO_COSTLY = "Checking this value against its schema takes too much work. Simplify the schema, or the value."
_UNREADABLE = "This value can't be checked: the schema it must match uses a keyword Dewpoint doesn't read."  # `seeds`
_UNREADABLE_CHILD = (
    "The workflow this step runs was published with a schema Dewpoint doesn't read. Publish that workflow again; if it "
    "runs other workflows, publish those first."
)
_OUTPUT_TOO_LARGE = (
    "This step's output is made of too many parts to describe. Read fewer whole outputs, or pick the fields you need."
)
_TOO_LARGE_IN_ALL = (
    "This workflow's steps describe too many parts in all. Read fewer whole outputs, or pick the fields you need."
)
_CHILD_TOO_LARGE = (
    "The workflow this step runs describes its output in too many parts. Simplify that workflow's outputs."
)
_REGEX_KEYWORDS = frozenset({"pattern", "patternProperties"})
_REGEX = (
    "Regular-expression keywords (`pattern`, `patternProperties`) aren't supported in workflow schemas yet: Python's "
    "regex engine can take exponential time on some inputs."
)
_DIALECT = "`$schema` may only be written at the top of a schema, naming JSON Schema 2020-12."
_CONNECTION_INVALID = "A connection is named by its id, a UUID."
_TYPED_HIDDEN = "This value isn't valid. Details aren't shown for a field marked sensitive."
_QUOTES_NOTHING = frozenset(  # what these say is fixed, or comes from the step type: any other code may quote a value
    {
        "check.too_costly",
        "check.unreadable_schema",
        "connection.invalid",
        "subflow.csv_target",
        "subflow.unknown",
        "template.not_string",
        "value.kind_not_allowed",
        "value.literal_only",
        "value.reserved_key",
    }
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


def _sensitive_schema_literals(label: str, schema: Mapping[str, Any], *, spend: Spend) -> list[Diagnostic]:
    """A literal a schema writes — a `default`, an `enum`'s values, a `const`, `examples` — at a position it marks
    sensitive, or holding a part it does (engine 2b spec §3.8): a secret written into the version, even null or empty;
    an omitted one is what's allowed. Each is found where it's written: nested, in a union's branch, or in a definition
    that a sensitive position reaches through a local `$ref`; and wherever the mark itself is written. A start form
    masks a sensitive field's enum and default, but that never protected the published graph; versions published before
    this rule keep their masking."""
    return [schema_write(label, where, key) for where, key in covered_literals(schema, spend=spend)]


def _unread_marks(label: str, schema: Mapping[str, Any]) -> list[Diagnostic]:
    """A sensitive mark nothing would read (`sensitive.unread_marks`): what it covers would be shown."""
    unread, too_deep = unread_marks(schema)
    found = [
        (where, f"`{SENSITIVE}` isn't read under `{keyword}`: mark the field where it is declared.")
        for where, keyword in unread
    ]
    if too_deep:
        found.append(("", f"This schema nests too deep for `{SENSITIVE}` to be read."))
    return [
        Diagnostic(code="settings.unsupported_keyword", field=f"/settings/{label}{where}", message=message)
        for where, message in found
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


_SCHEMA_TOO_LARGE = (
    f"Written out in full, this schema has more than {MAX_PARTS:,} parts. Refer to each definition fewer times."
)
_SCHEMA_TOO_DEEP = (
    f"Written out in full, this schema nests more than {MAX_SCHEMA_DEPTH} levels deep. "
    "Shorten its chains of references."
)


class _Checks:
    """The checks of a value against a schema that one validation makes, within one budget. One that takes too much
    work is reported at its place and no later one runs: the draft is invalid by then."""

    def __init__(self, steps: int) -> None:
        self.budget = Budget(steps)
        self.stopped = False

    def run[S, V, T](
        self,
        check: Callable[[S, V, Budget], T],
        schema: S,
        value: V,
        unknown: T,
        report: list[Diagnostic],
        *,
        node: uuid.UUID | None = None,
        field: str,
    ) -> T:
        """What `check` answers, or `unknown` when it can't tell, which `report` then holds an error for. Every schema
        was read before it comes here (`_settings`, `_read_child`, a step type's registration): `NotRead` is a mistake
        of ours, and is raised."""
        if self.stopped:
            return unknown
        try:
            return check(schema, value, self.budget)
        except TooCostly:
            self.stopped = True
            report.append(Diagnostic(code="check.too_costly", message=_TOO_COSTLY, node=node, field=field))
        return unknown


@dataclass(frozen=True)
class _Child:
    """A workflow that a step runs, its schemas as the validator uses them: None where they aren't read."""

    info: SubflowInfo
    input_schema: Mapping[str, Any] | None
    output_schema: Mapping[str, Any] | None


def _read_child(info: SubflowInfo) -> _Child:
    """The schemas of a published version, which may be older than what a schema is refused for now. A nested `$schema`
    constrains nothing, and is left out. Anything else the check doesn't read, in either, leaves both unread, so that
    none of it goes into a type this workflow builds or stores."""
    try:
        taken = [without_nested_dialects(schema) for schema in (info.input_schema, info.output_schema)]
        readable = not any(unread(schema) or ref_problems(schema) for schema in taken)
    except RecursionError:  # nested deeper than a schema may be now
        readable = False
    return _Child(info, taken[0], taken[1]) if readable else _Child(info, None, None)


def _unread_keyword(label: str, u: Unread) -> Diagnostic:
    """Why the check doesn't read a workflow's own schema, by place and keyword: what's written there isn't quoted."""
    code, message = "settings.invalid_schema", f"`{u.keyword}` isn't written as JSON Schema expects."
    if u.why == "unsupported":
        code = "settings.unsupported_keyword"
        message = f"`{u.keyword}` isn't supported in a workflow's schemas."
        if u.keyword in _REGEX_KEYWORDS:
            message = _REGEX
        elif u.keyword == "$schema":
            message = _DIALECT
    elif not u.keyword:  # the whole schema
        return Diagnostic(code=code, field=f"/settings/{label}", message="A schema must be an object.")
    return Diagnostic(code=code, field=f"/settings/{label}{u.pointer}{pointer_str((u.keyword,))}", message=message)


def _settings(graph: Graph, checks: _Checks, scan: Scan) -> list[Diagnostic]:
    st = graph.settings
    out: list[Diagnostic] = []
    for label, schema in (("input_schema", st.input_schema), ("vars_schema", st.vars_schema)):
        # First, and nothing else reads a schema this refuses: the check, and our own readers, walk every part.
        size = extent(schema)
        if size.parts > MAX_PARTS or size.depth > MAX_SCHEMA_DEPTH:
            message = _SCHEMA_TOO_LARGE if size.parts > MAX_PARTS else _SCHEMA_TOO_DEEP
            out.append(Diagnostic(code="settings.schema_too_large", field=f"/settings/{label}", message=message))
            continue
        not_read = unread(schema, own=True)
        keywords = [_unread_keyword(label, u) for u in not_read if u.keyword not in UNSUPPORTED]
        if any(u.why == "malformed" for u in not_read):  # what follows reads a schema whose keywords have their form
            out += keywords
            continue
        if schema.get("type", "object") != "object":
            out.append(
                Diagnostic(
                    code="settings.invalid_schema", field=f"/settings/{label}", message="It must describe an object."
                )
            )
        # Only resolvable local $refs, so a check can never raise (see schema_refs). It also names UNSUPPORTED.
        unresolvable = ref_problems(schema)
        marks = _unread_marks(label, schema) if not unresolvable else []
        marked = {d.field for d in marks}  # a keyword with a mark under it is told once, with what to do about the mark
        out += [d for d in keywords if d.field not in marked]
        out += [
            Diagnostic(code="settings.unresolvable_ref", field=f"/settings/{label}", message=f"{problem}.")
            for problem in unresolvable
        ]
        out += marks
    for label, schema in (("input_schema", st.input_schema), ("vars_schema", st.vars_schema)):
        refused = any((d.field or "").startswith(f"/settings/{label}") for d in out)
        look = partial(unread_schema_writes if refused else _sensitive_schema_literals, label, schema, spend=scan.spend)
        out += scan.run(look, [], field=f"/settings/{label}")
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
            hidden = scan.run(partial(scan.is_marked, st.vars_schema, (name,)), True, field=where)
            if not hidden:  # a sensitive one is null until set (`_Validator.unset`)
                out.append(
                    Diagnostic(code="vars.no_default", field=where, message="Every variable needs a default value.")
                )
        elif not checks.run(fits, standalone(st.vars_schema, schema), schema["default"], True, out, field=where):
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
    def __init__(
        self,
        graph: Graph,
        s: Structure,
        ctx: ValidationContext,
        settings_ok: bool,
        vars_usable: bool,
        checks: _Checks,
        scan: Scan,
    ) -> None:
        self.g, self.s, self.ctx, self.checks, self.scan = graph, s, ctx, checks, scan
        self.diags: list[Diagnostic] = []
        self.typed: dict[uuid.UUID, set[str]] = {}  # step -> the places its `sensitive.literal`s name
        self.live = {r: lv.analyze_region(s, r) for r in s.regions}
        self.desc = _descendants(s)
        self.out_schema: dict[uuid.UUID, Mapping[str, Any] | None] = {}
        self.item_schema: dict[uuid.UUID, Mapping[str, Any] | None] = {}
        self.children: dict[uuid.UUID, _Child] = {}
        self.pins: dict[str, str] = {}
        self.failure_handler_version_id: uuid.UUID | None = None
        self.output_schema: dict[str, Any] = {}
        self.deferred: list[tuple[uuid.UUID, Pointer, Value | ValueSyntaxError]] = []  # every loop's `collect`
        self.step_schemas: dict[str, dict[str, Any]] = {}
        self.sizes = Sizes()
        self.reads = _Reads()
        self.holds_mark = partial(holds_mark, spend=scan.spend)
        self.work = Work(checks.budget)
        # by the identity of the type read, kept beside it, and the default's type
        self.widened: dict[tuple[int, str], tuple[Mapping[str, Any] | None, Mapping[str, Any]]] = {}
        self.vars_read = settings_ok  # else every variable is unknown, whatever is declared
        self.vars_root = declared_root(graph.settings.vars_schema, settings_ok)
        self.vars: dict[str, Any] = self.vars_root["properties"]
        self.written_vars = written_root(graph.settings.vars_schema, vars_usable)
        # A sensitive variable has no default (§3.8): it's null until a step sets it. Unless its type allows null,
        # every read must come after a step sure to have set it.
        self.unset = {
            name
            for name, schema in self.vars.items()
            if isinstance(schema, Mapping)
            and "default" not in schema
            and scan.run(
                partial(scan.is_marked, self.vars_root, (name,)),
                False,
                field=f"/settings/vars_schema/properties/{name}",
            )
            and not checks.run(
                fits,
                standalone(self.vars_root, schema),
                None,
                True,
                self.diags,
                field=f"/settings/vars_schema/properties/{name}",
            )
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

    def read_again(self) -> None:
        """Gives what asks the analysis afterwards (`scope`, `seeds`) budgets of its own, whatever validation left of
        them."""
        self.checks.budget.left, self.checks.stopped = VALIDATION_STEPS, False
        self.scan.budget.left, self.scan.stopped = SCAN_STEPS, None

    @property
    def ran_out(self) -> bool:
        """Whether a check or a look took too much work: what it asked for is unknown."""
        return self.checks.stopped or self.scan.stopped is not None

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
            if not self._marks_any(resolved, node):
                continue
            try:
                item = self._shape(self.s.nodes[node].config.get("collect"), ("collect",), resolved)
                self._redacts(node, "output", self.sizes.build({"items": _list_of(item)}, []))
            except TooLarge as e:
                self._output_too_large(e, node=node)
        self._variables()
        self._waits()
        self._outputs()
        self._failure_handler()
        self._hide_typed()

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
                self.item_schema[n.id] = (
                    self.element(items.schema, site_of(self.s, n.id, where)) if items is not None else None
                )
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
            child = self._child(n)
            if child is None:
                self.err(
                    "subflow.unknown",
                    "The workflow this step runs doesn't exist here or has no published version.",
                    node=n.id,
                    fld="/workflow_id",
                    fix="Publish that workflow first.",
                )
            else:
                self.pins[str(n.id)] = str(child.info.version_id)
                if child.input_schema is None:
                    self.err("check.unreadable_schema", _UNREADABLE_CHILD, node=n.id, fld="/workflow_id")
        self.out_schema[n.id] = None  # as it stays when it's too large to build
        try:
            self.out_schema[n.id] = self._output_schema(n, spec, resolved)
            if spec.kind == "control":
                self._step_schemas(n, spec, resolved)
        except TooLarge as e:  # without its redaction, nothing would say what to redact of the step's row
            self._output_too_large(e, node=n.id)

    def _step_schemas(self, n: GraphNode, spec: NodeTypeSpec, resolved: Mapping[Pointer, Resolved | None]) -> None:
        """Where a control step's row may show a sensitive value. No manifest says it: its output is made of what its
        config reads. A plugin step's row is redacted by its manifest's schemas, and an assignment by the variables'.
        What holds no mark has nothing to redact, and is built for nothing."""
        if spec.ref == C.RUN_WORKFLOW:
            output = self.out_schema[n.id]
            if output is not None and self._holds_mark(output, n.id):
                self._child_redacts(n.id, output)
        elif not self._marks_any(resolved, n.id):
            return
        elif spec.ref == C.TRANSFORM:
            self._redacts(n.id, "output", self._shape(n.config.get("fields"), ("fields",), resolved))
        elif spec.ref == C.FILTER:  # some of its list's items, moved up as the others go
            items = self._shape(n.config.get("items"), ("items",), resolved)
            self._redacts(n.id, "output", self.sizes.build({"items": self.reads.of(_some_of, items)}, []))
        elif spec.ref in (C.DELAY, C.WAIT_UNTIL):  # a simulation shows its resolved config
            self._redacts(n.id, "input", self._shape(n.config, (), resolved))

    def _redacts(self, node: uuid.UUID, part: str, schema: Mapping[str, Any]) -> None:
        """Keeps `schema` as what redacts that part of the step's row, if it marks any of it."""

        def look() -> dict[str, Any] | None:
            reduced = marking(schema, spend=self.scan.spend)
            return reduced if self.scan.may_hold_marked(reduced, ()) else None

        kept = self.scan.run(look, None, node=node, field="")
        if kept is not None:
            self.step_schemas.setdefault(str(node), {})[part] = kept

    def _child_redacts(self, node: uuid.UUID, output: Mapping[str, Any]) -> None:
        size = self.sizes.of(output)
        if size.too_large:
            self.err("step.output_too_large", _CHILD_TOO_LARGE, node=node)
            return
        self.sizes.take(size)
        self._redacts(node, "output", output)

    def _holds_mark(self, schema: Mapping[str, Any] | None, node: uuid.UUID) -> bool:
        """Whether a mark is written in a type or in a definition it reaches: asked to redact `node`'s row. False once
        the scan stopped: nothing of an invalid draft is stored, so there's nothing to build."""

        def look() -> bool:
            return schema is not None and self.reads.of(self.holds_mark, self.sizes.carried(schema))

        return self.scan.run(look, False, node=node, field="")

    def _marks_any(self, resolved: Mapping[Pointer, Resolved | None], node: uuid.UUID) -> bool:
        """Whether any of these values may hold a sensitive part. A mark counts wherever it's written, read or not."""
        return any(r is not None and (r.marked or self._holds_mark(r.schema, node)) for r in resolved.values())

    def _typed(self, r: Resolved | None) -> Mapping[str, Any]:
        """A field's schema from the reference that fills it: marked when the reference reads at or under a marked part,
        so the field is sensitive where the value was."""
        if r is not None and r.marked:
            return self.reads.of(_marked_whole, r.schema)
        return r.schema if r is not None and r.schema is not None else {}

    def element(self, schema: Mapping[str, Any] | None, site: _Site) -> Mapping[str, Any] | None:
        return self._read(site, element_schema, schema, unknown=None)

    def _read[T](self, site: _Site, read: Callable[..., T], schema: Any, *rest: Any, unknown: T) -> T:
        """What `read` finds in a type, comparing the ways a value may match, within the budget of the checks: too much
        work is reported at `site`, and answers `unknown`, as it does from then on."""
        return self.checks.run(
            lambda schema, rest, _: self.reads.of(read, schema, *rest, self.work),
            schema,
            rest,
            unknown,
            self.diags,
            node=site.node,
            field=site.field,
        )

    def _navigate(self, site: _Site, schema: Any, path: tuple[str | int, ...], start: Any = None) -> Resolved:
        return self._read(site, navigate, schema, path, start, unknown=Resolved(None, False))

    def _output_too_large(self, e: TooLarge, *, node: uuid.UUID | None = None, fld: str | None = None) -> None:
        self.err("step.output_too_large", _TOO_LARGE_IN_ALL if e.in_all else _OUTPUT_TOO_LARGE, node=node, fld=fld)

    def _shape(self, value: Any, pointer: Pointer, resolved: Mapping[Pointer, Resolved | None]) -> Mapping[str, Any]:
        """The schema of what a written config value is at run time, for redaction only: each reference's schema where
        it stands, in the objects and lists written around it. A reference read at or under a marked part is marked
        whole. A literal, a formula's result and a template's text are described as nothing: they aren't redacted.
        Each reference's schema is copied once, however deep it stands: straight to its place, its definitions to the
        one root under the names of the fields and positions above it. Raises TooLarge, with nothing copied."""

        def size(value: Any, pointer: Pointer) -> Size:  # of what `written` makes
            if is_envelope(value):
                return self.sizes.of(self._typed(resolved.get(pointer)))
            if isinstance(value, Mapping):
                return object_size(size(v, (*pointer, k)) for k, v in value.items())
            if isinstance(value, list):
                return holding(size(v, (*pointer, i)) for i, v in enumerate(value))
            return ONE_PART

        defs: dict[str, Any] = {}

        def written(value: Any, pointer: Pointer, prefix: str) -> dict[str, Any]:
            if is_envelope(value):
                return moved(self.sizes.carried(self._typed(resolved.get(pointer))), prefix, defs)
            if isinstance(value, Mapping):
                items = enumerate(value.items())
                return closed_object({k: written(v, (*pointer, k), f"{prefix}f{i}.") for i, (k, v) in items}, [])
            if isinstance(value, list):
                positions = [written(v, (*pointer, i), f"{prefix}f{i}.") for i, v in enumerate(value)]
                return {"type": "array", "prefixItems": positions}
            return {}

        if is_envelope(value):
            return self._typed(resolved.get(pointer))
        self.sizes.take(size(value, pointer))
        out = written(value, pointer, "")
        return {**out, "$defs": defs} if defs else out

    def _child(self, n: GraphNode) -> _Child | None:
        """The workflow a run_workflow step runs, its schemas read once however many steps run it."""
        raw = n.config.get("workflow_id")
        if not isinstance(raw, str):
            return None
        try:
            workflow = uuid.UUID(raw)
        except ValueError:
            return None
        info = self.ctx.subflows.get(workflow)
        if info is None:
            return None
        if workflow not in self.children:
            self.children[workflow] = _read_child(info)
        return self.children[workflow]

    def _value_root(
        self, n: GraphNode, spec: NodeTypeSpec, pointer: Pointer
    ) -> tuple[Mapping[str, Any] | None, Pointer]:
        child = self._child(n) if spec.ref == C.RUN_WORKFLOW else None
        return value_root(spec, pointer, self.vars_root, child.input_schema if child else None)

    def _sensitive_writes(self, n: GraphNode, spec: NodeTypeSpec) -> None:
        found = self.scan.node_writes(n, spec, self.written_vars, self.ctx)
        self.typed[n.id] = {d.field for d in found if d.field is not None}
        self.diags += found

    def _hide_typed(self) -> None:
        """A value typed at a sensitive place is in no diagnostic: any other one at or under such a place loses its
        details, unless its message never quotes any, and names the outermost place, since a key under it may be
        typed too. A formula's record at or under such a place is dropped for the same reason: its field would name
        the key, and a graph with a typed value publishes nothing that could need the record."""
        typed = {str(node): places for node, places in self.typed.items()}

        def reported(node: str | None, field: str) -> str | None:
            places = typed.get(node) if node is not None else None
            if not places:
                return None
            parts = field.split("/")
            return next((p for p in ("/".join(parts[: k + 1]) for k in range(len(parts))) if p in places), None)

        self.expressions = [r for r in self.expressions if reported(r.node, r.field) is None]
        for i, d in enumerate(self.diags):
            if d.node is None or d.field is None or d.code.startswith("sensitive."):
                continue
            place = reported(str(d.node), d.field)
            if place is not None:
                self.diags[i] = (
                    dataclasses.replace(d, field=place)
                    if d.code in _QUOTES_NOTHING
                    else dataclasses.replace(d, field=place, message=_TYPED_HIDDEN, fix=None)
                )

    def _check_literals(self, n: GraphNode, spec: NodeTypeSpec) -> None:
        for key, value in n.config.items():  # the handle marker is Dewpoint's (engine 2b spec §3.2)
            if contains_marker(value):
                self.err("value.reserved_key", RESERVED, node=n.id, fld=pointer_str((key,)), fix=_RESERVED_FIX)
        stripped, envelopes = strip_values(n.config)
        self._schema_errors(n.id, "", spec.config_schema, stripped, envelopes)
        self._sensitive_writes(n, spec)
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
            child = self._child(n)
            if child is not None and child.info.declares_csv:
                self.err("subflow.csv_target", _CSV_TARGET, node=n.id, fld="/workflow_id")
            if child is not None and child.input_schema is not None:
                inner = [p[1:] for p in envelopes if p[:1] == ("input",)]
                self._schema_errors(n.id, "/input", child.input_schema, stripped.get("input", {}), inner)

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

    def _schema_errors(
        self,
        node: uuid.UUID | None,
        prefix: str,
        schema: Mapping[str, Any],
        instance: Any,
        envelopes: list[Pointer],
    ) -> None:
        # An envelope's value is computed at run time, and checked through its reference's type instead.
        check = partial(problems, computed=envelopes)
        unknown: list[tuple[Pointer, str]] = []
        for path, message in self.checks.run(check, schema, instance, unknown, self.diags, node=node, field=prefix):
            self.err("config.invalid", message, node=node, fld=prefix + pointer_str(path))

    def _output_schema(
        self, n: GraphNode, spec: NodeTypeSpec, resolved: Mapping[Pointer, Resolved | None]
    ) -> Mapping[str, Any] | None:
        if spec.ref == C.RUN_WORKFLOW:
            child = self._child(n)
            return child.output_schema if child else None
        if spec.ref == C.TRANSFORM:
            fields = n.config.get("fields")
            if not isinstance(fields, Mapping) or is_envelope(fields):
                return None
            props: dict[str, Mapping[str, Any]] = {}
            required: list[str] = []
            for name in sorted(fields):
                if is_envelope(fields[name]):
                    r = resolved.get(("fields", name))
                    props[name] = self._typed(r)
                    if r is not None and not r.conditional:
                        required.append(name)
                else:
                    props[name] = {"type": literal_type(fields[name])}
                    required.append(name)
            return self.sizes.build(props, required)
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
        self._schema_errors(site.node, site.field, schema, instance, [])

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
        schema = self.checks.run(
            widen, resolved.schema, value.default, resolved.schema, self.diags, node=site.node, field=site.field
        )
        if schema is not None and schema is not resolved.schema:  # the same for each default of its type: read once
            key = (id(resolved.schema), literal_type(value.default))
            _, schema = self.widened.setdefault(key, (resolved.schema, schema))
        return Resolved(schema, False, marked=resolved.marked)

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
            # but one that says a read took too much work: nothing is checked after it, so the draft must be invalid
            self.diags[mark:] = [d for d in self.diags[mark:] if d.code == "check.too_costly"]
        if resolved is None:
            return None
        return dataclasses.replace(
            resolved, sensitive=self.sensitive(site, p), marked=self._marks(site, p, self.scan.is_marked)
        )

    def sensitive(self, site: _Site, p: RefPath) -> bool:
        """Whether a read of `p` lies at, under or over a part its schema marks `x-sensitive`: the input schema's, the
        variables', a node's output schema's or a loop's element's. What a run shows of it is redacted there."""
        return self._marks(site, p, self.scan.may_hold_marked)

    def _marks(self, site: _Site, p: RefPath, test: Callable[[Mapping[str, Any], tuple[str | int, ...]], bool]) -> bool:
        """`test` (the scan's `may_hold_marked`, or `is_marked`: at or under a marked part only) of `p` in the schema it
        reads. True when it can't be told."""

        def holds(schema: Mapping[str, Any], path: tuple[str | int, ...]) -> bool:
            def look() -> bool:
                return self.reads.of(self.holds_mark, schema) and self.reads.of(test, schema, path)

            return self.scan.run(look, True, node=site.node, field=site.field)

        if p.root == "trigger":
            return holds(self.trigger_root, p.rest)
        if p.root == "vars":
            return p.name is not None and holds(self.vars_root, (str(p.name), *p.rest))
        if p.root in ("run", "index") or p.section in ("index", "error"):
            return False
        if p.root in ("item", "loops"):
            loop = site.item_node if p.root == "item" else self.s.by_key.get(str(p.name))
            schema = self.item_schema.get(loop) if loop is not None else None
        else:
            producer = self.s.by_key.get(str(p.name))
            schema = self.out_schema.get(producer) if producer is not None else None
        return schema is not None and holds(schema, p.rest)

    def _resolve_typed(self, site: _Site, p: RefPath) -> Resolved | None:
        try:
            if p.root == "trigger":
                return self._navigate(site, self.trigger_root, p.rest)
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
                return self._navigate(site, self.vars_root, p.rest, self.vars[str(p.name)])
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
        return self._navigate(site, item, p.rest)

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
            r = self._navigate(site, ERROR_SCHEMA, p.rest)
            return dataclasses.replace(
                r, conditional=r.conditional or not available, missing=r.missing or not available
            )
        available = on_error != "continue" and self._implies(home, consumer_key, consumer, producer, "ok", region)
        if site.at_exit and site.region is None and self.has_stop:
            available = False  # `stop` may end the run while this step is still pending
        schema = self.out_schema.get(producer)
        if schema is None:  # the producer is already reported (unknown sub-flow, output too large): don't add noise
            return Resolved(None, not available, missing=not available)
        r = self._navigate(site, schema, p.rest)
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

    def _declared(self, site: _Site, p: RefPath, find: Callable[..., tuple[int, ...]]) -> tuple[int, ...]:
        def read(schema: Any, start: Any) -> tuple[int, ...]:
            return self._read(site, find, schema, p.rest, start, unknown=())

        if p.root == "trigger":
            return read(self.trigger_root, None)
        if p.root == "vars" and p.name in self.vars:
            return read(self.vars_root, self.vars[str(p.name)])
        if p.root in ("item", "loops") and p.section == "item":
            loop = site.item_node if p.root == "item" else self.s.by_key.get(str(p.name))
            return read(self.item_schema.get(loop) if loop else None, None)
        if p.root == "steps":
            producer = self.s.by_key.get(str(p.name))
            schema = ERROR_SCHEMA if p.section == "error" else self.out_schema.get(producer) if producer else None
            return read(schema, None)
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
                    if not self.vars_read:
                        continue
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
                props[name] = self._typed(r)
                if r is not None and not r.conditional:
                    required.append(name)
                continue
            for pointer, value in iter_values(raw):
                self._value(_Site(None, where + pointer_str(pointer), None, at_exit=True), value, None, ())
            props[name] = {"type": literal_type(raw)}
            required.append(name)
        try:
            self.output_schema = self.sizes.build(props, required)
        except TooLarge as e:
            self._output_too_large(e, fld="/settings/outputs")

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

    def element(self, schema: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
        return self.v.element(schema, self.site)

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
    doesn't ask: what a field can read (B6, `scope.py`). `validator` is None when the graph's structure stops it.
    `writes` is what the steps the validator doesn't check write at sensitive positions: every step when it's None,
    else those left out of the structure because another has their id or key."""

    settings: tuple[Diagnostic, ...]
    pickers: tuple[tuple[str, str, str, uuid.UUID, tuple[str, ...]], ...]
    structural: tuple[Diagnostic, ...]
    structure: Structure | None
    validator: _Validator | None
    writes: tuple[Diagnostic, ...] = ()
    steps_spent: int = 0
    scan_spent: int = 0
    ran_out: bool = False  # validation's budgets, or one of them: some types are unknown, and the draft is invalid


def _hidden(d: Diagnostic) -> Diagnostic:
    """A diagnostic of a draft whose typed sensitive values weren't all found: any may quote one, or name a key typed
    at a sensitive place. What is fixed stays: its code, its step and the step's top-level field, or the settings'
    place."""
    if d.code.startswith("sensitive."):
        return d
    if d.node is not None and d.field is not None:
        d = dataclasses.replace(d, field=outer_field(d.field))
    return d if d.code in _QUOTES_NOTHING else dataclasses.replace(d, message=_TYPED_HIDDEN, fix=None)


def analyze(
    graph: Graph, ctx: ValidationContext, *, steps: int = VALIDATION_STEPS, scan_steps: int = SCAN_STEPS
) -> Analysis:
    """`steps`: the work every check of a value against a schema may take, together. `scan_steps`: that of looking for
    typed sensitive values and for marks. When it isn't enough, that is an error, and every other diagnostic keeps to
    what is fixed (`_hidden`)."""
    checks, scan = _Checks(steps), Scan(scan_steps)
    a = _analyze(graph, ctx, checks, scan)
    writes = a.writes
    if scan.stopped is not None:
        writes = (*writes, scan.stopped)
        a = dataclasses.replace(
            a, settings=tuple(map(_hidden, a.settings)), structural=tuple(map(_hidden, a.structural))
        )
        if a.validator is not None:
            a.validator.diags = list(map(_hidden, a.validator.diags))
            a.validator.expressions = []  # their fields may name such a key
    return dataclasses.replace(
        a,
        writes=writes,
        steps_spent=steps - checks.budget.left,
        scan_spent=scan_steps - scan.budget.left,
        ran_out=checks.stopped or scan.stopped is not None,
    )


def _analyze(graph: Graph, ctx: ValidationContext, checks: _Checks, scan: Scan) -> Analysis:
    settings = _settings(graph, checks, scan)
    if not any((d.field or "").startswith("/settings/input_schema") for d in settings):
        picker_diags, pickers = _pickers(graph, ctx.catalog)
        settings += picker_diags
    else:
        pickers = []
    structure, structural = analyze_structure(graph, ctx.catalog)
    codes = (
        "settings.invalid_schema",
        "settings.unresolvable_ref",
        "settings.unsupported_keyword",
        "settings.schema_too_large",
    )
    unusable = [d.field or "" for d in settings if d.code in codes]
    vars_usable = not any(where.startswith("/settings/vars_schema") for where in unusable)
    unchecked = [n for n in graph.nodes if structure is None or structure.nodes.get(n.id) is not n]
    writes = tuple(graph_writes(graph.model_copy(update={"nodes": tuple(unchecked)}), ctx, vars_usable, scan))
    if structure is None:
        return Analysis(tuple(settings), tuple(pickers), tuple(structural), None, None, writes)
    v = _Validator(graph, structure, ctx, not unusable, vars_usable, checks, scan)
    v.run()
    return Analysis(tuple(settings), tuple(pickers), tuple(structural), structure, v, writes)


def validate(
    graph: Graph, ctx: ValidationContext, *, steps: int = VALIDATION_STEPS, scan_steps: int = SCAN_STEPS
) -> ValidationResult:
    a = analyze(graph, ctx, steps=steps, scan_steps=scan_steps)
    node_refs = tuple(sorted({n.type for n in graph.nodes}))
    if a.structure is None or a.validator is None:
        found = tuple([*a.settings, *a.structural, *a.writes])
        return ValidationResult(found, node_refs, steps_spent=a.steps_spent, scan_spent=a.scan_spent)
    v = a.validator
    return ValidationResult(
        diagnostics=tuple([*a.settings, *a.structural, *v.diags, *a.writes]),
        node_refs=node_refs,
        subflow_pins=dict(v.pins),
        failure_handler_version_id=v.failure_handler_version_id,
        output_schema=v.output_schema,
        expressions=tuple(sorted(v.expressions, key=lambda r: (r.node or "", r.field))),
        connections=tuple(sorted(v.connections, key=lambda c: (c[0], c[1]))),
        pickers=a.pickers if not picker_problems(list(a.settings)) else (),
        conditional_steps=tuple(sorted(str(n) for n in conditional_steps(a.structure, v.live))),
        step_schemas=dict(sorted(v.step_schemas.items())),
        steps_spent=a.steps_spent,
        scan_spent=a.scan_spent,
    )
