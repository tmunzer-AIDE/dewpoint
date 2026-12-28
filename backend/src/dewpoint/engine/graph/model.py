# SPDX-License-Identifier: Apache-2.0
"""The workflow graph document (`graph_format: 1`)."""

import math
import uuid
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, ValidationError, model_serializer

from dewpoint.engine.canonical import sha256_hex
from dewpoint.engine.graph.csv import MAX_BYTES as CSV_MAX_BYTES
from dewpoint.engine.graph.csv import MAX_ROWS as CSV_MAX_ROWS
from dewpoint.engine.graph.csv import CsvType
from dewpoint.engine.graph.diagnostics import Diagnostic

KEY_PATTERN = r"^[a-z][a-z0-9_]{0,62}$"
TYPE_REF_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+@[1-9][0-9]{0,3}$"
PORT_PATTERN = r"^[a-z][a-z0-9_]{0,30}$"
MAX_NODES = 500
MAX_EDGES = 2000
MAX_DEPTH = 64  # nesting of the whole document: far below pydantic's (~254) and jsonschema's (~97 schemas) limits
MAX_VALUES = 2_000  # value envelopes (refs, templates, expressions) per graph: bounds validation work
MAX_DIAGNOSTICS = 20
MAX_NAME = 256  # characters of an object's key: a value's path is as long as the names above it


class _Strict(BaseModel):
    # allow_inf_nan=False: lax mode would otherwise turn the strings "NaN", "inf" or "1e400" into non-finite floats
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Position(_Strict):
    x: float = 0
    y: float = 0


class Options(_Strict):
    timeout_s: float | None = Field(default=None, gt=0, le=86_400)
    max_attempts: int | None = Field(default=None, ge=1, le=20)
    on_error: Literal["fail", "continue", "port"] = "fail"


class GraphNode(_Strict):
    id: uuid.UUID
    key: str = Field(pattern=KEY_PATTERN)
    type: str = Field(pattern=TYPE_REF_PATTERN)
    config: dict[str, Any] = Field(default_factory=dict)
    position: Position = Field(default_factory=Position)
    options: Options = Field(default_factory=Options)


class EdgeFrom(_Strict):
    node: uuid.UUID
    port: str = Field(default="out", pattern=PORT_PATTERN)


class EdgeTo(_Strict):
    node: uuid.UUID


class Edge(_Strict):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, allow_inf_nan=False)

    source: EdgeFrom = Field(alias="from")
    to: EdgeTo


def _object_schema() -> dict[str, Any]:
    return {"type": "object"}


def _vars_schema() -> dict[str, Any]:
    return {"type": "object", "properties": {}}


class CsvColumn(_Strict):
    """One column of a CSV declaration (engine 2b spec §8.1). Its `default` is omitted unless written: an omitted
    default is allowed on a sensitive column, a written one (even null) isn't (§3.8), so the two stay distinct."""

    header: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=63)  # `item.<name>`: publish checks it's an identifier
    type: CsvType
    required: bool = False
    default: Any = None
    sensitive: bool = False
    values: list[Annotated[str, Field(max_length=200)]] | None = Field(default=None, max_length=200)  # an enum's

    @model_serializer(mode="wrap")
    def _written_default(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if "default" not in self.model_fields_set:
            data.pop("default", None)
        return data


class CsvSettings(_Strict):
    columns: list[CsvColumn] = Field(min_length=1, max_length=200)
    max_rows: int = Field(default=CSV_MAX_ROWS, ge=1, le=CSV_MAX_ROWS)
    max_bytes: int = Field(default=CSV_MAX_BYTES, ge=1, le=CSV_MAX_BYTES)


class GraphSettings(_Strict):
    input_schema: dict[str, Any] = Field(default_factory=_object_schema)
    vars_schema: dict[str, Any] = Field(default_factory=_vars_schema)  # every variable declares a default
    outputs: dict[str, Any] = Field(default_factory=dict)  # evaluated when the run succeeds
    failure_handler: uuid.UUID | None = None  # a workflow id, pinned to its active version at publish
    csv: CsvSettings | None = None  # 2b spec §8.1; absent from the document unless declared, so hashes stay

    @model_serializer(mode="wrap")
    def _declared_csv(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.csv is None:
            data.pop("csv", None)
        return data


class Graph(_Strict):
    graph_format: Literal[1] = 1
    nodes: tuple[GraphNode, ...] = Field(default=(), max_length=MAX_NODES)
    edges: tuple[Edge, ...] = Field(default=(), max_length=MAX_EDGES)
    settings: GraphSettings = Field(default_factory=GraphSettings)


class GraphFormatError(ValueError):
    def __init__(self, diagnostics: list[Diagnostic]) -> None:
        super().__init__("; ".join(d.message for d in diagnostics))
        self.diagnostics = diagnostics


def _escape(key: Any) -> str:
    return str(key).replace("~", "~0").replace("/", "~1")


_Link = tuple[Any, Any] | None  # a value's parent link and its own key or index; None for the document


def _path(link: _Link) -> str:
    """The JSON pointer a link stands for."""
    parts: list[str] = []
    while link is not None:
        link, (key, by_key) = link[0], link[1]
        parts.append(_escape(key) if by_key else str(key))
    return "".join(f"/{part}" for part in reversed(parts))


def _checked(value: Any) -> bool:
    """Whether the check has anything to say of `value` or of what it holds: a text, a whole number, a boolean, null
    and a finite number are never queued."""
    return isinstance(value, Mapping | list | tuple) or (isinstance(value, float) and not math.isfinite(value))


def _admission_problems(data: Any, names: bool = True) -> list[Diagnostic]:
    """Checks every value of the document before anything else touches it, iteratively so no input can exhaust the
    stack. Rejects non-finite numbers (Python's JSON parser accepts NaN, Infinity and 1e400; canonical JSON, the hashes
    and Postgres JSONB don't), nesting deeper than MAX_DEPTH, a name longer than MAX_NAME, and more than MAX_VALUES
    value envelopes. A value's place is kept as a link to its parent's and written out only for a problem: a path
    for every value would weigh the names above it times the values under them. Nothing under a name past the limit
    is looked at: its object is refused, and a problem there would be told at a place that spells the name.
    `names` False: the name rule isn't applied (`parse_graph`)."""
    problems: list[Diagnostic] = []
    values = 0
    stack: list[tuple[Any, _Link, int]] = [(data, None, 1)]
    while stack and len(problems) < MAX_DIAGNOSTICS:
        value, link, depth = stack.pop()
        if isinstance(value, float) and not math.isfinite(value):
            message = "Numbers must be finite: NaN and infinity aren't valid JSON."
            problems.append(Diagnostic(code="graph.format", field=_path(link) or "/", message=message))
            continue
        if not isinstance(value, Mapping | list | tuple):
            continue
        if depth > MAX_DEPTH:
            message = f"Values can be nested at most {MAX_DEPTH} levels deep."
            problems.append(Diagnostic(code="graph.format", field=_path(link) or "/", message=message))
            continue
        if isinstance(value, Mapping):
            if "$value" in value:
                values += 1
            items: Iterable[tuple[Any, Any]] = value.items()
            if names and any(isinstance(key, str) and len(key) > MAX_NAME for key in value):
                message = f"A name can be at most {MAX_NAME} characters long."  # told at the object, unquoted
                problems.append(Diagnostic(code="graph.format", field=_path(link) or "/", message=message))
                items = [(k, v) for k, v in items if not (isinstance(k, str) and len(k) > MAX_NAME)]
            stack.extend((item, (link, (key, True)), depth + 1) for key, item in items if _checked(item))
        else:
            stack.extend((v, (link, (i, False)), depth + 1) for i, v in enumerate(value) if _checked(v))
    if values > MAX_VALUES:
        message = f"A workflow can hold at most {MAX_VALUES} references, templates and expressions."
        problems.append(Diagnostic(code="graph.format", field="/", message=message))
    return problems


def parse_graph(data: Any, *, names: bool = True) -> Graph:
    """The document as a graph, or GraphFormatError. `names` False, for a version already published: the limit on a
    name's length isn't applied. A version published before the limit must keep running, and a run replayed must
    build the program it built; every version published since was checked with it."""
    problems = _admission_problems(data, names)
    if problems:
        raise GraphFormatError(sorted(problems, key=lambda d: d.field or ""))
    try:
        return Graph.model_validate(data)
    except ValidationError as e:
        raise GraphFormatError(
            [
                Diagnostic(code="graph.format", field="".join(f"/{p}" for p in err["loc"]), message=err["msg"])
                for err in e.errors()
            ]
        ) from None


def graph_json(graph: Graph) -> dict[str, Any]:
    return graph.model_dump(mode="json", by_alias=True)


def graph_hash(graph: Graph) -> str:
    """The authored graph only. Two versions with equal graph hashes may still run different sub-flow versions."""
    return sha256_hex(graph_json(graph))


def version_hash(
    *,
    graph_hash: str,
    subflow_pins: Mapping[str, str],
    failure_handler_version_id: str | None,
    cel_profile: str,
    engine_abi: int,
) -> str:
    """Identity of an executable version: the graph plus everything resolved at publish that changes what runs.
    Pinned versions are immutable, so the pins identify the whole closure. Audit and integrity checks use this."""
    return sha256_hex(
        {
            "graph_hash": graph_hash,
            "subflow_pins": dict(subflow_pins),
            "failure_handler_version_id": failure_handler_version_id,
            "cel_profile": cel_profile,
            "engine_abi": engine_abi,
        }
    )
