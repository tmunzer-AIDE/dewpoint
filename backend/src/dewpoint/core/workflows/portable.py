# SPDX-License-Identifier: Apache-2.0
"""A workflow as a file (sub-project 4, B12; 4b ruling 18), fail-closed. Exported, every id of the tenant's a draft
holds where a binding goes (a connection field, a `flow.run_workflow`'s `workflow_id`, the failure handler) becomes a
typed placeholder, and a draft that can't be made portable for certain is refused, never approximated. Imported, the
file is checked whole against this server's node types before anything is written; each placeholder is then bound to
one of the importing tenant's connections or workflows, or left unbound, its sites empty. Schedules, webhook bindings
and CSV mappings are rows, not graph: they don't travel.

A start form's picker (editor 4f-3, the start-form pickers design §4.5) is a connection site in the workflow's settings,
its type its node type's connection field's: a step on the same connection shares its binding. A picker that isn't one
(a node this server doesn't hold, a connection that isn't an id) leaves its connection behind; one whose name is too
long for a site's field to hold refuses the export (#142); a file holding a picker's connection is refused, whatever it
names."""

import copy
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from dewpoint.core.plugins.registry import readable_ref

FORMAT = "dewpoint.workflow"
FORMAT_VERSION = 1
CONNECTION_MARKER = "x-dewpoint-connection"  # dewpoint.sdk.fields.CONNECTION; the SDK allows it top-level only
RUN_WORKFLOW = "flow.run_workflow@1"  # the flow plugin's; its `workflow_id` is a literal workflow id
FAILURE_HANDLER = "/settings/failure_handler"
PICKER = "x-dewpoint-picker"  # dewpoint.apps.forms.PICKER: a start form's picker (plugins-3 D19)
PROPERTIES = "/settings/input_schema/properties/"
FIELD_MAX = 200  # a binding site's field at most (the file's model)
UNKNOWN = {"connection": "Unknown connection", "workflow": "Unknown workflow"}

Kind = Literal["connection", "workflow"]


@dataclass(frozen=True)
class Site:
    kind: Kind
    type: str | None  # the connection type a connection site takes; None for a workflow
    node: str | None  # a step's id as the graph holds it; None for the workflow's settings
    field: str  # a top-level config property (`/connection`), FAILURE_HANDLER, or a picker's connection (pointer)
    input: str | None = None  # the input field a picker site is in


@dataclass(frozen=True)
class Problem:
    reason: str
    binding: str | None = None
    node: str | None = None
    field: str | None = None

    def to_json(self) -> dict[str, str | None]:
        return {"reason": self.reason, "binding": self.binding, "node": self.node, "field": self.field}


class NotPortableError(ValueError):
    """The draft can't be exported without risking one of the tenant's ids in the file."""

    def __init__(self, problems: list[Problem]) -> None:
        super().__init__(", ".join(p.reason for p in problems))
        self.problems = problems


class BadDocumentError(ValueError):
    """The file can't be imported as it is."""

    def __init__(self, problems: list[Problem]) -> None:
        super().__init__(", ".join(p.reason for p in problems))
        self.problems = problems


def _nodes(graph: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [n for n in graph.get("nodes") or [] if isinstance(n, Mapping)]


def _node(graph: Mapping[str, Any], node_id: str) -> Any:
    return next((n for n in _nodes(graph) if str(n.get("id")) == node_id), None)


def _identity(node_id: Any) -> uuid.UUID | str:
    """A step's id as the engine reads it: one UUID whatever its spelling (case, hyphens, braces, a urn: each one the
    graph's format accepts parses here to the same value); an id that isn't a UUID stays as written."""
    try:
        return uuid.UUID(str(node_id))
    except ValueError:
        return str(node_id)


def _shape(graph: Mapping[str, Any], config_schemas: Mapping[str, Mapping[str, Any]]) -> list[Problem]:
    """What keeps anyone from knowing where a graph's ids are: two steps sharing an id, by identity, not spelling (a
    site would name either), or a step of a type this server doesn't know (its config may hold an id no schema
    marks). A duplicate is named by its first spelling in the graph, which is left as it was."""
    spelt: dict[uuid.UUID | str, list[str]] = {}
    for n in _nodes(graph):
        spelt.setdefault(_identity(n.get("id")), []).append(str(n.get("id")))
    out = [Problem("duplicate_node", node=spellings[0]) for spellings in spelt.values() if len(spellings) > 1]
    for n in _nodes(graph):
        ref = n.get("type")
        if not isinstance(ref, str) or ref not in config_schemas:
            out.append(Problem("unknown_type", node=str(n.get("id"))))
    return out


def _pickers(graph: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Each input field's picker, by the field's name."""
    settings = graph.get("settings")
    schema = settings.get("input_schema") if isinstance(settings, Mapping) else None
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    found = props.items() if isinstance(props, Mapping) else ()
    return [(name, p[PICKER]) for name, p in found if isinstance(p, Mapping) and isinstance(p.get(PICKER), dict)]


def picker_nodes(graph: Mapping[str, Any]) -> set[str]:
    """The node type versions its pickers name, each a ref the registry can read (`readable_ref`), connection or not."""
    return {n for _, p in _pickers(graph) if isinstance(n := p.get("node"), str) and readable_ref(n)}


def _pointer(name: str) -> str:
    """A picker's connection, as a site's field: its input field's name escaped (RFC 6901)."""
    return f"{PROPERTIES}{name.replace('~', '~0').replace('/', '~1')}/{PICKER}/connection"


def _picker_site(name: str, picker: Mapping[str, Any], config_schemas: Mapping[str, Mapping[str, Any]]) -> Site | None:
    """A picker's connection as a site: its node one this server holds, by its schema's connection field's type; its
    field named; its connection none yet, or an id. None otherwise. Its field may pass FIELD_MAX: see `sites`."""
    node, connection = picker.get("node"), picker.get("connection")
    schema = config_schemas.get(node) if isinstance(node, str) else None
    if schema is None or not isinstance(picker.get("field"), str):
        return None
    if connection is not None and _canonical(connection) is None:
        return None
    field = _pointer(name)
    kinds = [s[CONNECTION_MARKER] for s in (schema.get("properties") or {}).values()
             if isinstance(s, Mapping) and isinstance(s.get(CONNECTION_MARKER), str)]  # fmt: skip
    return Site("connection", kinds[0], None, field, name) if kinds else None


def _picker_sites(graph: Mapping[str, Any], config_schemas: Mapping[str, Mapping[str, Any]]) -> list[Site]:
    return [s for name, picker in _pickers(graph) if (s := _picker_site(name, picker, config_schemas)) is not None]


def sites(graph: Mapping[str, Any], config_schemas: Mapping[str, Mapping[str, Any]]) -> list[Site]:
    """Every place a graph may hold an id of the tenant's, by its steps' schemas: each top-level config property a type
    marks as a connection, each `flow.run_workflow`'s `workflow_id`, the failure handler, and each picker's connection
    (`config_schemas` holding its node's) whose field a binding's site can hold. Only for a graph in which `_shape`
    finds nothing."""
    out: list[Site] = []
    for node in _nodes(graph):
        ref, node_id = str(node.get("type")), str(node.get("id"))
        for prop, spec in (config_schemas[ref].get("properties") or {}).items():
            if isinstance(spec, Mapping) and isinstance(spec.get(CONNECTION_MARKER), str):
                out.append(Site("connection", spec[CONNECTION_MARKER], node_id, f"/{prop}"))
        if ref == RUN_WORKFLOW:
            out.append(Site("workflow", None, node_id, "/workflow_id"))
    out.append(Site("workflow", None, None, FAILURE_HANDLER))
    out += [s for s in _picker_sites(graph, config_schemas) if len(s.field) <= FIELD_MAX]
    return out


def _picker_at(graph: Mapping[str, Any], site: Site) -> Any:
    return dict(_pickers(graph)).get(site.input) if site.input is not None else None


def value_at(graph: Mapping[str, Any], site: Site) -> Any:
    """What a site holds; None when it holds nothing."""
    if site.input is not None:
        picker = _picker_at(graph, site)
        return picker.get("connection") if isinstance(picker, Mapping) else None
    if site.node is None:
        settings = graph.get("settings")
        return settings.get("failure_handler") if isinstance(settings, Mapping) else None
    node = _node(graph, site.node)
    config = node.get("config") if node is not None else None
    return config.get(site.field[1:]) if isinstance(config, Mapping) else None


def _empty(graph: dict[str, Any], site: Site) -> None:
    if site.input is not None:
        picker = _picker_at(graph, site)
        if isinstance(picker, dict):
            picker.pop("connection", None)
        return
    if site.node is None:
        settings = graph.get("settings")
        if isinstance(settings, dict):
            settings.pop("failure_handler", None)
        return
    node = _node(graph, site.node)
    if node is not None and isinstance(node.get("config"), dict):
        node["config"].pop(site.field[1:], None)


def _canonical(value: Any) -> str | None:
    """The id a value names, canonical; None for anything else (an expression, a number, a string that isn't one)."""
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def held(draft: Mapping[str, Any], config_schemas: Mapping[str, Mapping[str, Any]]) -> list[tuple[Site, str]]:
    """Each site holding an id, with that id, canonical. NotPortableError when the draft can't be made portable for
    certain: what `_shape` finds, a site holding anything but an id, or a picker holding one under a name too long for
    a site's field."""
    problems = _shape(draft, config_schemas)
    if problems:
        raise NotPortableError(problems)
    out: list[tuple[Site, str]] = []
    for site in sites(draft, config_schemas):
        value = value_at(draft, site)
        if value is None:
            continue
        canonical = _canonical(value)
        if canonical is None:
            problems.append(Problem("unexpected_value", node=site.node, field=site.field))
        else:
            out.append((site, canonical))
    problems += [
        Problem("name_too_long", field=s.field)
        for s in _picker_sites(draft, config_schemas)
        if len(s.field) > FIELD_MAX and value_at(draft, s) is not None
    ]
    if problems:
        raise NotPortableError(problems)
    return out


UNCHECKED = "sensitive_unchecked"
_SENSITIVE = {
    "sensitive.literal": "sensitive_literal",
    "sensitive.default": "sensitive_literal",
    "sensitive.too_costly": UNCHECKED,
}


def sensitive_problems(diagnostics: Iterable[Any]) -> list[Problem]:
    """A value written into a field marked sensitive (the validator's `sensitive.literal`, and `sensitive.default` for
    the default of an input field, a variable or a CSV column; engine 2b spec §3.8) would travel in the file to whoever
    imports it (ledger M25, the owner's ruling): each a reason to refuse the export, named by its step, None for the
    settings, and its field, never by its value. Where looking for one took too much work (`sensitive.too_costly`), the
    draft may hold more than was found: a reason too, UNCHECKED."""
    return [
        Problem(_SENSITIVE[d.code], node=None if d.node is None else str(d.node), field=d.field)
        for d in diagnostics
        if d.code in _SENSITIVE
    ]


def export_document(
    name: str,
    draft: Mapping[str, Any],
    config_schemas: Mapping[str, Mapping[str, Any]],
    labels: Mapping[tuple[str, str], str],
) -> dict[str, Any]:
    """The file: the draft with every site emptied, and one binding per distinct (kind, connection type, id), in the
    order first met, with each site it filled. `labels` maps (kind, canonical id) to its name in the tenant."""
    found = held(draft, config_schemas)
    graph = copy.deepcopy(dict(draft))
    for site in sites(draft, config_schemas):
        _empty(graph, site)
    for _, picker in _pickers(graph):  # what's left is a picker that isn't a site: its connection never travels
        picker.pop("connection", None)
    bindings: dict[tuple[str, str | None, str], dict[str, Any]] = {}
    for site, value in found:
        key = (site.kind, site.type, value)
        if key not in bindings:
            bindings[key] = {
                "id": f"b{len(bindings) + 1}",
                "kind": site.kind,
                "type": site.type,
                "label": labels.get((site.kind, value), UNKNOWN[site.kind]),
                "sites": [],
            }
        bindings[key]["sites"].append({"node": site.node, "field": site.field})
    return {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "name": name,
        "graph": graph,
        "bindings": list(bindings.values()),
    }


def check_document(
    graph: Mapping[str, Any], bindings: Sequence[Mapping[str, Any]], config_schemas: Mapping[str, Mapping[str, Any]]
) -> list[Problem]:
    """Every reason a file can't be imported as it is, all at once: what `_shape` finds; an id embedded where a binding
    goes (left unbound, it would stay); a binding id used twice; a site listed twice; a site that isn't, by this
    server's schemas, one of the binding's kind and connection type."""
    problems = _shape(graph, config_schemas)
    if problems:
        return problems
    allowed = {(s.node, s.field): s for s in sites(graph, config_schemas)}
    problems += [
        Problem("embedded_value", node=s.node, field=s.field)
        for s in allowed.values()
        if value_at(graph, s) is not None
    ]
    held = {s.input for s in allowed.values() if s.input is not None and value_at(graph, s) is not None}
    problems += [
        Problem("embedded_value", field=_pointer(name))
        for name, picker in _pickers(graph)
        if picker.get("connection") is not None and name not in held
    ]
    ids: set[str] = set()
    listed: set[tuple[str | None, str]] = set()
    for binding in bindings:
        if binding["id"] in ids:
            problems.append(Problem("duplicate_binding", binding=binding["id"]))
        ids.add(binding["id"])
        for site in binding["sites"]:
            key = (site["node"], site["field"])
            target = allowed.get(key)
            if key in listed:
                problems.append(Problem("overlapping_site", binding=binding["id"], node=key[0], field=key[1]))
            elif target is None or target.kind != binding["kind"] or target.type != binding["type"]:
                problems.append(Problem("bad_site", binding=binding["id"], node=key[0], field=key[1]))
            listed.add(key)
    return problems


def apply(
    graph: Mapping[str, Any],
    bindings: Sequence[Mapping[str, Any]],
    chosen: Mapping[str, str],
    config_schemas: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """The graph with each chosen binding's id written at each of its sites; an unbound binding's stay empty, a picker's
    `connection: null` gone (#142: read as no picker otherwise). Refuses (BadDocumentError) whatever `check_document`
    refuses, so nothing unchecked is ever written."""
    problems = check_document(graph, bindings, config_schemas)
    if problems:
        raise BadDocumentError(problems)
    out = copy.deepcopy(dict(graph))
    for _, picker in _pickers(out):
        if "connection" in picker and picker["connection"] is None:
            del picker["connection"]
    allowed = {(s.node, s.field): s for s in sites(out, config_schemas)}
    for binding in bindings:
        value = chosen.get(binding["id"])
        if value is None:
            continue
        for listed in binding["sites"]:
            site = allowed[(listed["node"], listed["field"])]
            if site.input is not None:
                _picker_at(out, site)["connection"] = value
            elif site.node is None:
                out.setdefault("settings", {})["failure_handler"] = value
            else:
                _node(out, site.node).setdefault("config", {})[site.field[1:]] = value
    return out
