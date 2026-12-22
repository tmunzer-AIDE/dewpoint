# SPDX-License-Identifier: Apache-2.0
"""Validate, publish and activate workflows: wires core storage to the engine validator (spec §4.4–4.5)."""

import asyncio
import dataclasses
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from dewpoint.core.authz.permissions import ROLE_PERMISSIONS, P
from dewpoint.core.config import Settings
from dewpoint.core.connections import service as connections
from dewpoint.core.http import TenantContext
from dewpoint.core.models.workflows import Workflow, WorkflowVersion
from dewpoint.core.plugins import lifecycle, registry
from dewpoint.core.runs import samples
from dewpoint.core.workflows import service
from dewpoint.engine import ENGINE_ABI
from dewpoint.engine.canonical import canonical_json
from dewpoint.engine.cel.profile import CURRENT_CEL_PROFILE
from dewpoint.engine.graph import scope as scopes
from dewpoint.engine.graph.diagnostics import Diagnostic
from dewpoint.engine.graph.model import Graph, GraphFormatError, graph_hash, graph_json, parse_graph, version_hash
from dewpoint.engine.graph.validate import (
    MAX_SUBFLOW_DEPTH,
    PICKER,
    SubflowInfo,
    ValidationContext,
    ValidationResult,
    picker_refs,
    referenced_workflows,
    validate,
)
from dewpoint.engine.graph.values import pointer_str
from dewpoint.engine.registry.catalog import Catalog, spec_from_manifest
from dewpoint.engine.runtime.bounds import BoundError, pinned
from dewpoint.engine.runtime.program import compile_program


async def _lifecycle_locked() -> None:
    """Hook that runs right after the lifecycle locks are held. A no-op; the race tests pause here."""


def declares_csv(graph: Mapping[str, Any]) -> bool:
    """Whether a version's graph document declares a CSV (engine 2b spec §8.1)."""
    return bool((graph.get("settings") or {}).get("csv"))


@dataclass(frozen=True)
class Checked:
    graph: Graph | None
    diagnostics: list[Diagnostic]
    pins: dict[uuid.UUID, WorkflowVersion]  # pinned workflow id -> its active version
    result: ValidationResult | None
    context: ValidationContext | None = None  # what it was validated in: a step's seed contract reads it again


async def validation_context(
    s: AsyncSession, tenant_id: uuid.UUID, graph: Graph, settings: Settings
) -> tuple[ValidationContext, dict[uuid.UUID, WorkflowVersion]]:
    """What validating `graph` needs: its node types, and the active versions of the workflows it pins. A picker's ref
    no registry row can hold is never looked up (#142): its picker names no node this server holds."""
    pickers = {ref for ref in picker_refs(graph) if registry.readable_ref(ref)}
    rows = await registry.load_node_types(s, {n.type for n in graph.nodes} | pickers)
    catalog = Catalog(spec_from_manifest(r.manifest, r.state) for r in rows)
    pins = await service.active_versions(s, tenant_id, referenced_workflows(graph))
    ctx = ValidationContext(
        catalog=catalog,
        subflows={
            wid: SubflowInfo(
                wid, v.id, v.input_schema, v.output_schema, v.output_taint, declares_csv=declares_csv(v.graph)
            )
            for wid, v in pins.items()
        },
        max_run_duration=timedelta(days=settings.max_run_duration_days),
    )
    return ctx, pins


async def check_draft(s: AsyncSession, tenant_id: uuid.UUID, draft: Any, settings: Settings) -> Checked:
    try:
        graph = parse_graph(draft)
    except GraphFormatError as e:
        return Checked(None, list(e.diagnostics), {}, None)
    ctx, pins = await validation_context(s, tenant_id, graph, settings)
    result = await asyncio.to_thread(validate, graph, ctx)  # CPU-bound: keep the event loop serving others
    return Checked(graph, list(result.diagnostics), pins, result, ctx)


async def draft_scope(
    s: AsyncSession,
    tenant_id: uuid.UUID,
    draft: Any,
    settings: Settings,
    node: uuid.UUID,
    field: str,
    *,
    under: str | None = None,
    at: str | None = None,
    find: str | None = None,
) -> scopes.Scope:
    """What `field` of `node` can read in the saved draft (B6; 4c-2a ruling 4)."""
    try:
        graph = parse_graph(draft)
    except GraphFormatError:
        return scopes.Scope(unavailable=scopes.UNREADABLE)
    ctx, _ = await validation_context(s, tenant_id, graph, settings)
    return await asyncio.to_thread(scopes.scope, graph, ctx, node, field, under=under, at=at, find=find)


def scope_answer(found: scopes.Scope) -> dict[str, object]:
    return {
        "state": "unavailable" if found.unavailable is not None else "ok",
        "reason": found.unavailable,
        "entries": [
            {**dataclasses.asdict(e), "problem": e.problem.to_json() if e.problem is not None else None}
            for e in found.entries
        ],
        "more": found.more,
        "problem": found.problem.to_json() if found.problem is not None else None,
    }


def draft_node(draft: Any, node: uuid.UUID) -> Mapping[str, Any] | None:
    """The step as the saved draft writes it, read without parsing: a draft that doesn't parse still has steps. Its id
    is read as a UUID, as the engine reads it: written in capitals, it's the same step."""
    nodes = draft.get("nodes") if isinstance(draft, Mapping) else None
    found = (n for n in nodes or () if isinstance(n, Mapping) and samples.as_uuid(n.get("id")) == node)
    return next(found, None)


def sample_answer(found: samples.Sample, drafted: Mapping[str, Any]) -> dict[str, object]:
    """B7's answer (4c-2a ruling 10): the sample, and whether it still represents the draft's step."""
    ran = found.node or {}
    same_type = ran.get("type") == drafted.get("type")
    # Compared as JSON, as the graph hash compares them (`true` isn't `1`); a step left without a config has an empty
    # one, as a version writes it (`GraphNode.config`)
    same_config = canonical_json(ran.get("config", {})) == canonical_json(drafted.get("config", {}))
    if found.connections:
        state = "recorded"
    elif found.mode == "simulate":
        state = "simulated"
    elif found.names_connection:
        state = "unknown"
    else:
        state = "none"
    return {
        "run_id": str(found.run_id), "run_kind": found.run_kind, "mode": found.mode,
        "version_id": str(found.version_id), "version_number": found.version_number,
        "iteration_key": found.iteration_key, "attempt": found.attempt,
        "captured_at": found.captured_at.isoformat() if found.captured_at is not None else None,
        "type": ran.get("type"), "same_type": same_type, "same_config": same_config, "output": found.output,
        "connections": {
            "state": state,
            "items": [
                {"connection_id": str(c.connection_id), "type": c.type, "name": c.name, "revision": c.revision,
                 "current_revision": c.current_revision, "state": c.state, "context": dict(c.context)}
                for c in found.connections
            ],
        },
        "stale": not same_type or not same_config or any(c.state != "unchanged" for c in found.connections),
    }  # fmt: skip


@dataclass(frozen=True)
class Published:
    version: WorkflowVersion | None
    errors: list[Diagnostic]
    warnings: list[Diagnostic]


class ArchivedError(Exception):
    """An archived workflow isn't enabled: it's restored first."""


class NotActivatableError(Exception):
    def __init__(self, errors: list[Diagnostic]) -> None:
        super().__init__("; ".join(d.message for d in errors))
        self.errors = errors


def _depth(pins: Mapping[uuid.UUID, WorkflowVersion]) -> int:
    return 1 + max(v.closure_depth for v in pins.values()) if pins else 0


def _pin_errors(workflow_id: uuid.UUID, pins: Mapping[uuid.UUID, WorkflowVersion]) -> list[Diagnostic]:
    out: list[Diagnostic] = []
    if any(wid == workflow_id or workflow_id in v.closure_workflow_ids for wid, v in pins.items()):
        out.append(
            Diagnostic(
                code="subflow.cycle",
                message="This workflow would end up running itself.",
                fix="Remove the step that runs it, directly or through another workflow.",
            )
        )
    depth = _depth(pins)
    if depth > MAX_SUBFLOW_DEPTH:
        out.append(
            Diagnostic(
                code="subflow.too_deep",
                message=f"Sub-flows can be nested at most {MAX_SUBFLOW_DEPTH} deep; this would be {depth}.",
            )
        )
    return out


def _lifecycle_errors(current: Mapping[lifecycle.Entry, str], *, refuse_deprecated: bool) -> list[Diagnostic]:
    out: list[Diagnostic] = []
    for entry, state in sorted(current.items()):
        if state in ("retired", "missing"):
            out.append(
                Diagnostic(code="lifecycle.retired", message=f"{entry} has been retired.", fix="Replace what uses it.")
            )
        elif state == "deprecated" and refuse_deprecated:
            out.append(
                Diagnostic(
                    code="lifecycle.deprecated",
                    message=f"{entry} is deprecated; new versions can't use it.",
                    fix="Migrate to its newer version.",
                )
            )
    return out


def abi_reasons(version_id: uuid.UUID, stale: list[tuple[uuid.UUID, int]], current: int) -> list[str]:
    """Why `version_id` can't start runs on the current build, of engine ABI `current`: it, or a version it runs, was
    published for another. A version runs only on a build of its ABI (spec §7): an older one is published again with
    the current build, and a newer one waits for its own build to be made current."""

    def remedy(abi: int, what: str) -> str:
        if abi > current:
            return f"make a build of ABI {abi} current first"
        return f"publish {what} again with a build of ABI {current}"

    return [
        f"This version was published for engine ABI {abi}, and the current build runs ABI {current}: "
        f"{remedy(abi, 'the workflow')}."
        if other == version_id
        else f"Version {other}, a sub-flow or failure handler it runs, was published for engine ABI {abi}, and the "
        f"current build runs ABI {current}: {remedy(abi, 'that workflow')}, then this one."
        for other, abi in stale
    ]


_CONNECTION_UNKNOWN = "No connection of this tenant has this id."
_CONNECTION_MISSING = (
    "A connection that a pinned sub-flow or failure handler (or this version) names no longer exists: publish that "
    "workflow again with another connection."
)


async def _closure_connection_errors(
    s: AsyncSession, tenant_id: uuid.UUID, version_ids: list[uuid.UUID]
) -> list[Diagnostic]:
    """Every connection the published versions of a closure name still exists, locked FOR SHARE (plugins-3 D6; the
    second review's finding 3): a new version never pins what can no longer run, nor does enabling or activating."""
    if not version_ids:
        return []
    rows = await s.execute(select(WorkflowVersion.connection_ids).where(WorkflowVersion.id.in_(version_ids)))
    named = sorted({c for (ids,) in rows.all() for c in ids or ()}, key=str)
    found = await connections.named(s, tenant_id, named)
    if all(c in found for c in named):
        return []
    return [Diagnostic(code="connection.missing", message=_CONNECTION_MISSING)]


_CONNECTION_TYPE = "This connection isn't of the type this field needs."


async def _connection_errors(
    s: AsyncSession, tenant_id: uuid.UUID, sites: tuple[tuple[str, str, uuid.UUID, str], ...]
) -> list[Diagnostic]:
    """Each connection a node names is one of the tenant's, of the type its field declares (plugins-3 D6), locked FOR
    SHARE until the version is inserted, so a deletion can't slip between the check and the insert."""
    found = await connections.named(s, tenant_id, sorted({named for _, _, named, _ in sites}, key=str))
    errors: list[Diagnostic] = []
    for node, fld, named, wanted in sites:
        if named not in found:
            errors.append(Diagnostic(code="connection.unknown", message=_CONNECTION_UNKNOWN, node=uuid.UUID(node),
                                     field=fld))  # fmt: skip
        elif found[named] != wanted:
            errors.append(Diagnostic(code="connection.wrong_type", message=_CONNECTION_TYPE, node=uuid.UUID(node),
                                     field=fld))  # fmt: skip
    return errors


_PICKER_UNKNOWN = "No connection of this tenant has that id: a picker lists options through one."
_PICKER_TYPE = "This connection isn't of a type the picker's node may use."


async def _picker_errors(
    s: AsyncSession, tenant_id: uuid.UUID, pickers: tuple[tuple[str, str, str, uuid.UUID, tuple[str, ...]], ...]
) -> list[Diagnostic]:
    """Each start-form picker's connection is one of the tenant's, of a type its node may use (plugins-3 D19), locked
    FOR SHARE as a node's are."""
    found = await connections.named(s, tenant_id, sorted({named for _, _, _, named, _ in pickers}, key=str))
    errors: list[Diagnostic] = []
    for name, _, _, named, allowed in pickers:
        where = f"/settings/input_schema/properties{pointer_str((name, PICKER))}"
        if named not in found:
            errors.append(Diagnostic(code="picker.connection_unknown", message=_PICKER_UNKNOWN, field=where))
        elif found[named] not in allowed:
            errors.append(Diagnostic(code="picker.connection_wrong_type", message=_PICKER_TYPE, field=where))
    return errors


async def _pin_abi_errors(s: AsyncSession, pins: list[WorkflowVersion]) -> list[Diagnostic]:
    """Every version a new one would run must be of the ABI it's published for, this build's (spec §7): so a parent is
    published again only after its sub-flows and failure handler."""
    stale = await service.other_abi(s, [i for v in pins for i in v.closure_version_ids], ENGINE_ABI)
    return [
        Diagnostic(
            code="subflow.engine_abi",
            message=f"Version {other}, a sub-flow or failure handler this workflow would run, was published for engine "
            f"ABI {abi}, and this build publishes ABI {ENGINE_ABI}.",
            fix="Publish that workflow again first.",
        )
        for other, abi in stale
    ]


_DECLASSIFY_FORBIDDEN = Diagnostic(
    code="declassify.forbidden",
    field="/settings/declassify",
    message="Publishing a workflow that declassifies sensitive data needs the workflow.declassify permission "
    "(tenant admins and owners).",
)


async def publish(
    s: AsyncSession,
    ctx: TenantContext,
    wf: Workflow,
    *,
    expected_revision: int,
    settings: Settings,
    expected_latest_version: int | None = None,
) -> Published:
    """Validate the draft and insert it as the new active version. `wf` must be locked FOR UPDATE. With
    `expected_latest_version`, publish only if the newest version is still that one (0: none), so the number a
    confirmation named is the number published (4b ruling 17); else VersionChangedError."""
    if wf.draft_revision != expected_revision:
        raise service.DraftConflictError(wf.draft_revision)
    if expected_latest_version is not None:
        latest = await service.latest_version_number(s, wf.id)
        if latest != expected_latest_version:
            raise service.VersionChangedError(latest)
    checked = await check_draft(s, ctx.tenant_id, wf.draft, settings)
    errors = [d for d in checked.diagnostics if d.severity == "error"]
    warnings = [d for d in checked.diagnostics if d.severity == "warning"]
    if checked.graph is None or checked.result is None or errors:
        return Published(None, errors, warnings)
    if checked.graph.settings.declassify and P.WORKFLOW_DECLASSIFY not in ROLE_PERMISSIONS[ctx.role]:
        return Published(None, [_DECLASSIFY_FORBIDDEN], warnings)
    errors = _pin_errors(wf.id, checked.pins)
    if errors:
        return Published(None, errors, warnings)
    pins = list(checked.pins.values())
    errors = await _pin_abi_errors(s, pins)
    if errors:
        return Published(None, errors, warnings)
    closure_node_refs = sorted({*checked.result.node_refs, *(r for v in pins for r in v.closure_node_refs)})
    closure_cel_profiles = sorted({CURRENT_CEL_PROFILE, *(p for v in pins for p in v.closure_cel_profiles)})
    entries = lifecycle.entries_for(closure_node_refs, closure_cel_profiles)
    await lifecycle.lock_shared(s, entries)
    await _lifecycle_locked()
    errors = _lifecycle_errors(await lifecycle.states(s, entries), refuse_deprecated=True)
    if errors:
        return Published(None, errors, warnings)
    errors = await _connection_errors(s, ctx.tenant_id, checked.result.connections)
    errors += await _picker_errors(s, ctx.tenant_id, checked.result.pickers)
    errors += await _closure_connection_errors(
        s, ctx.tenant_id, sorted({i for v in pins for i in v.closure_version_ids}, key=str)
    )
    if errors:
        return Published(None, errors, warnings)
    version_id = uuid.uuid4()
    try:
        cap, depth = await _pinned(s, checked)
    except BoundError as e:  # engine 2b spec §5.3: the continued-input bound can't be established for it
        return Published(None, [Diagnostic(code="version.unbounded", message=str(e))], warnings)
    version = await service.insert_version(s, ctx, wf, frozen(checked, wf.id, cap, depth, version_id=version_id))
    return Published(version, [], warnings)


def frozen(
    checked: Checked, workflow_id: uuid.UUID, cap: int, depth: int, *, version_id: uuid.UUID | None
) -> service.NewVersion:
    """What a version carries, from a checked draft: publish's, and a draft snapshot's (B8; the simulation design
    §6.1). A version's closure starts with its own id; a snapshot isn't a version, nothing pins it, so its closure is
    its pins' alone (`version_id` None)."""
    if checked.graph is None or checked.result is None:
        raise ValueError("a draft is frozen only once checked")
    pins = list(checked.pins.values())
    result, graph_settings = checked.result, checked.graph.settings
    authored = graph_hash(checked.graph)
    fh = result.failure_handler_version_id
    return service.NewVersion(
        id=version_id or uuid.uuid4(),
        graph=graph_json(checked.graph),
        node_refs=list(result.node_refs),
        engine_abi=ENGINE_ABI,
        cel_profile=CURRENT_CEL_PROFILE,
        subflow_version_ids=dict(result.subflow_pins),
        failure_handler_version_id=result.failure_handler_version_id,
        input_schema=dict(graph_settings.input_schema),
        output_schema=dict(result.output_schema),
        vars_schema=dict(graph_settings.vars_schema),
        closure_version_ids=[
            *([version_id] if version_id else []),
            *sorted({i for v in pins for i in v.closure_version_ids}, key=str),
        ],
        closure_workflow_ids=[workflow_id, *sorted({i for v in pins for i in v.closure_workflow_ids}, key=str)],
        closure_node_refs=sorted({*result.node_refs, *(r for v in pins for r in v.closure_node_refs)}),
        closure_cel_profiles=sorted({CURRENT_CEL_PROFILE, *(p for v in pins for p in v.closure_cel_profiles)}),
        closure_depth=_depth(checked.pins),
        expressions=[r.to_json() for r in result.expressions],
        tainted_sites=[{"node": node, "field": fld} for node, fld in result.tainted_sites],
        output_taint=dict(result.output_taint),
        open_scopes_cap=cap,
        loop_depth=depth,
        declassified=[{"node": node, "field": fld, "reveals": reveals} for node, fld, reveals in result.declassified],
        connection_ids=sorted(
            {named for _, _, named, _ in result.connections} | {named for _, _, _, named, _ in result.pickers},
            key=str,
        ),
        graph_hash=authored,
        version_hash=version_hash(
            graph_hash=authored,
            subflow_pins=result.subflow_pins,
            failure_handler_version_id=str(fh) if fh else None,
            cel_profile=CURRENT_CEL_PROFILE,
            engine_abi=ENGINE_ABI,
        ),
    )


_DECLASSIFY_SIMULATING = Diagnostic(
    code="declassify.forbidden",
    field="/settings/declassify",
    message="Simulating a draft that declassifies sensitive data needs the workflow.declassify permission "
    "(tenant admins and owners).",
)
REPORTED = ("lifecycle.deprecated",)  # what the validator refuses for publish and a simulation only reports


@dataclass(frozen=True)
class Simulatable:
    """A draft as a simulation freezes it (B8; the simulation design §6.3, steps 4 and 5): `new` unless something
    blocks it; what it reports without refusing (connections, pickers, deprecated types: a simulation opens no
    connection and runs what's installed today); the validator's warnings."""

    new: service.NewVersion | None
    blocking: list[Diagnostic]
    reported: list[Diagnostic]
    warnings: list[Diagnostic]


async def simulatable(s: AsyncSession, ctx: TenantContext, wf: Workflow, checked: Checked) -> Simulatable:
    """Blocking: any error but what's reported, `declassify.forbidden` (in a simulation's words), the sub-flows' cycle,
    depth and engine ABI, retired types in the closure, `version.unbounded`. The current build is admission's."""
    warnings = [d for d in checked.diagnostics if d.severity == "warning"]
    reported = [d for d in checked.diagnostics if d.severity == "error" and d.code in REPORTED]
    errors = [d for d in checked.diagnostics if d.severity == "error" and d.code not in REPORTED]
    if checked.graph is None or checked.result is None or errors:
        return Simulatable(None, errors, reported, warnings)
    if checked.graph.settings.declassify and P.WORKFLOW_DECLASSIFY not in ROLE_PERMISSIONS[ctx.role]:
        return Simulatable(None, [_DECLASSIFY_SIMULATING], reported, warnings)
    pins = list(checked.pins.values())
    errors = _pin_errors(wf.id, checked.pins) or await _pin_abi_errors(s, pins)
    if errors:
        return Simulatable(None, errors, reported, warnings)
    closure_node_refs = sorted({*checked.result.node_refs, *(r for v in pins for r in v.closure_node_refs)})
    closure_cel_profiles = sorted({CURRENT_CEL_PROFILE, *(p for v in pins for p in v.closure_cel_profiles)})
    entries = lifecycle.entries_for(closure_node_refs, closure_cel_profiles)
    await lifecycle.lock_shared(s, entries)
    lifecycled = _lifecycle_errors(await lifecycle.states(s, entries), refuse_deprecated=True)
    errors = [d for d in lifecycled if d.code not in REPORTED]
    reported += [d for d in lifecycled if d.code in REPORTED and d.code not in {r.code for r in reported}]
    if errors:
        return Simulatable(None, errors, reported, warnings)
    reported += await _connection_errors(s, ctx.tenant_id, checked.result.connections)
    reported += await _picker_errors(s, ctx.tenant_id, checked.result.pickers)
    reported += await _closure_connection_errors(
        s, ctx.tenant_id, sorted({i for v in pins for i in v.closure_version_ids}, key=str)
    )
    try:
        cap, depth = await _pinned(s, checked)
    except BoundError as e:
        return Simulatable(None, [Diagnostic(code="version.unbounded", message=str(e))], reported, warnings)
    return Simulatable(frozen(checked, wf.id, cap, depth, version_id=None), [], reported, warnings)


async def _pinned(s: AsyncSession, checked: Checked) -> tuple[int, int]:
    """The version's open-iteration cap and loop depth (engine 2b spec §5.3): computed from its structure, pinned in
    it, so a later change of a constant can't change how a pinned run schedules."""
    if checked.graph is None or checked.result is None:
        raise ValueError("a version is published only once checked")
    rows = await registry.load_node_types(s, checked.result.node_refs)
    program = compile_program(
        graph_json(checked.graph),
        {r.ref: r.manifest for r in rows},
        [r.to_json() for r in checked.result.expressions],
        CURRENT_CEL_PROFILE,
    )
    return await asyncio.to_thread(pinned, program)  # CPU-bound: keep the event loop serving others


async def _check_runnable(s: AsyncSession, version: WorkflowVersion) -> list[Diagnostic]:
    """Lock the version's closure (shared) and re-read its lifecycle states. Raises NotActivatableError when something
    in it is retired or missing; returns warnings for deprecated entries. Used by every operation that makes a version
    an active reference again: activate, and enabling a workflow."""
    entries = lifecycle.entries_for(version.closure_node_refs, version.closure_cel_profiles)
    await lifecycle.lock_shared(s, entries)
    await _lifecycle_locked()
    current = await lifecycle.states(s, entries)
    errors = _lifecycle_errors(current, refuse_deprecated=False)
    errors += await _closure_connection_errors(s, version.tenant_id, list(version.closure_version_ids))
    if errors:
        raise NotActivatableError(errors)
    return [
        Diagnostic(
            code="lifecycle.deprecated",
            severity="warning",
            message=f"{entry} is deprecated.",
            fix="Publish a new version that migrates it.",
        )
        for entry, state in sorted(current.items())
        if state == "deprecated"
    ]


async def activate(s: AsyncSession, ctx: TenantContext, wf: Workflow, version: WorkflowVersion) -> list[Diagnostic]:
    """Make an existing version active (rollback). Any executable version qualifies, superseded or not.
    `wf` must be locked FOR UPDATE. Returns warnings; raises NotActivatableError if the version can't run."""
    warnings = await _check_runnable(s, version)
    await service.set_active(s, ctx, wf, version)
    return warnings


async def update(
    s: AsyncSession, ctx: TenantContext, wf: Workflow, *, name: str | None, enabled: bool | None
) -> list[Diagnostic]:
    """Rename, enable or disable. Enabling makes the active version's closure an active reference again (spec §4.5),
    so it takes the lifecycle locks and re-checks executability exactly like activate(). `wf` must be locked
    FOR UPDATE. Returns warnings; raises NotActivatableError when the active version can't run."""
    warnings: list[Diagnostic] = []
    if enabled and wf.archived_at is not None:
        raise ArchivedError
    if enabled and not wf.enabled and wf.active_version_id is not None:
        version = await service.get_version(s, wf.id, wf.active_version_id)
        if version is not None:
            warnings = await _check_runnable(s, version)
    if enabled is not None and enabled != wf.enabled:  # its schedules pause or resume: the sync follows the generation
        await s.execute(
            text("update schedules set generation = generation + 1, updated_at = now() "
                 "where workflow_id = :w and deleted_at is null"), {"w": wf.id},
        )  # fmt: skip
    await service.update_workflow(s, ctx, wf, name=name, enabled=enabled)
    return warnings


async def archive(s: AsyncSession, ctx: TenantContext, wf: Workflow) -> None:
    """Out of use without losing anything: disabled, so no schedule, webhook or person starts it (its schedules pause
    as on any disable), and left out of the list. Its versions, runs and triggers stay. `wf` is locked FOR UPDATE."""
    await update(s, ctx, wf, name=None, enabled=False)
    await service.set_archived(s, ctx, wf, True)


async def restore(s: AsyncSession, ctx: TenantContext, wf: Workflow) -> None:
    """Back in the list, still disabled: enabling it is its own step, with its own checks. `wf` is locked FOR UPDATE."""
    await service.set_archived(s, ctx, wf, False)
