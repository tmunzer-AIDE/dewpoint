# SPDX-License-Identifier: Apache-2.0
"""Claims in the worker. A claim is a value too large for the workflow to hold: every resolution happens in an activity
and is checked against the stored row: the tenant is the one the activity's server-built workflow id names, and the run
it names is the claim's owner or holds a grant. Every refusal looks the same, whatever its cause (`claim_unavailable`).

`cel.evaluate` resolves the handles among its bindings, or a template's parts, evaluates, and claims a result past the
inline limit: the workflow gets its handle. A handle whose pointer passed POINTER_MAX is derived: what it addresses is
copied, as stored, into a claim of its own.

Nothing is claimed for being sensitive. The run tree's secret index holds the strings a schema marks sensitive and the
secrets of the connections the run opened; every error message is masked against it before it leaves an activity."""

import asyncio
import functools
import inspect
import json
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from temporalio import activity
from temporalio.exceptions import ApplicationError

from dewpoint.apps.inputs import FORGED, TOO_DEEP, InputRefusedError, examined, nests_too_deep
from dewpoint.core.claims.secret_index import SECRET_INDEX_LIMIT, Index, SecretIndexLimitError
from dewpoint.core.claims.service import CLAIM_UNAVAILABLE, ClaimUnavailableError, NewClaim
from dewpoint.engine.canonical import canonical_json
from dewpoint.engine.cel import evaluate as cel
from dewpoint.engine.cel import ipc
from dewpoint.engine.cel import types as T
from dewpoint.engine.cel.bind import BindingError, bind_item, check_json
from dewpoint.engine.cel.record import ExpressionRecord
from dewpoint.engine.graph.model import MAX_DEPTH
from dewpoint.engine.handles import (
    MISSING,
    NESTING_MAX,
    RESERVED,
    ClaimRef,
    Fetch,
    InputTooDeepError,
    NestingError,
    StoredClaim,
    contains_marker,
    handles_in,
    part,
    resolve_value,
)
from dewpoint.engine.matcher import Matcher
from dewpoint.engine.runtime.activities import (
    ChildInput,
    ChildInputResult,
    Claiming,
    DeriveInput,
    DeriveResult,
    GrantInput,
    MessageInput,
    MessageResult,
    SpillInput,
    StepInput,
)
from dewpoint.engine.runtime.execution import INTERNAL_ERROR, VERSION_UNUSABLE
from dewpoint.engine.runtime.ids import run_of, tenant_of
from dewpoint.engine.runtime.projection import REDACTED
from dewpoint.engine.runtime.resolve import Part, ValueFailure, join
from dewpoint.engine.runtime.size import inline_limit
from dewpoint.engine.sensitive import marked_strings
from dewpoint.engine.split import ForgedHandleError, json_bytes, split

UNAVAILABLE = "A claim this run may not read, or that doesn't exist."
UNREADABLE = (ClaimUnavailableError, NestingError)  # a claim refused as `claim_unavailable`: nested past the bound too
NO_CHILD_VERSION = "The sub-flow's pinned version isn't there, so its input can't be checked or split for it."
_OUTPUTS = uuid.uuid5(uuid.NAMESPACE_URL, "dewpoint:claims:output")  # a step output's claim ids are derived under it
_INPUTS = uuid.uuid5(uuid.NAMESPACE_URL, "dewpoint:claims:child-input")  # a child input's, under it


Evaluate = Callable[[dict[str, Any]], Awaitable[list[dict[str, Any]]]]


class ClaimStore(Protocol):
    async def fetch(self, tenant_id: str, run_id: str, claim_id: str) -> StoredClaim:
        """A whole claim, for `run_id`: its owner, or a run it was granted to. Raises ClaimUnavailableError."""
        ...

    async def nested(self, tenant_id: str, run_id: str, claim_ids: Sequence[str]) -> set[str]:
        """The claims the handles in these claims' values name, for `run_id`, in one session: each read as `fetch`
        reads one and let go once its handles are taken; one this run may not read refuses them all."""
        ...

    async def read_level(self, tenant_id: str, run_id: str, claim_ids: Sequence[str], room: int) -> "Level":
        """These claims, for `run_id`, in one session, each checked as `fetch` checks one before any is read (one
        this run may not read refuses them all), read in groups bounded by bytes: the handles each nests, and the
        values of those that fit in `room` bytes (their ciphertexts'), kept; the others let go with their group."""
        ...

    async def write(
        self,
        tenant_id: str,
        claims: Sequence[NewClaim],
        *,
        kind: str,
        step_id: str | None,
        iteration_key: str | None,
    ) -> None:
        """Claims made during a run (`step_outputs`), written once: a retry writes the same rows."""
        ...

    async def write_inputs(self, tenant_id: str, claims: Sequence[tuple[NewClaim, str]]) -> None:
        """Claims made before a run starts (`run_inputs`), each with where in its input it came from."""
        ...

    async def grant(
        self, tenant_id: str, *, granted_by: str, to: str, claim_ids: Sequence[str], root_run_id: str
    ) -> None:
        """`to` may read the claims, which `granted_by` owns or holds a grant on. Raises
        ClaimUnavailableError, granting nothing, for any other."""
        ...

    async def input_schema(self, tenant_id: str, version_id: str) -> Mapping[str, Any] | None:
        """A version's input schema, what a sub-flow's input is checked by; None if there's no such version."""
        ...

    async def index(self, tenant_id: str, root_run_id: str) -> Index:
        """The run tree's secret index: every string it treats as a secret, and its version, which every extension
        changes."""
        ...

    async def index_version(self, tenant_id: str, root_run_id: str) -> int:
        """The index's version alone: whether a copy read earlier is stale."""
        ...

    async def remember(self, tenant_id: str, root_run_id: str, strings: Sequence[str]) -> Index:
        """Strings added to the tree's index: the index as it is then, with every extension before this one (they're
        serialized). Raises SecretIndexLimitError past its bounds, changing nothing."""
        ...


class StoreUnavailableError(Exception):
    """The claim store failed to answer a call: an outage, never a refusal (a claim, an index's bound) or the caller's
    own bug. The store's error is its cause."""


class _Answering:
    def __init__(self, store: ClaimStore) -> None:
        self._store = store

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._store, name)
        if not inspect.iscoroutinefunction(method):
            return method

        @functools.wraps(method)
        async def call(*args: Any, **kwargs: Any) -> Any:
            try:
                return await method(*args, **kwargs)
            except (ClaimUnavailableError, SecretIndexLimitError):  # the store answered: a refusal
                raise
            except Exception as e:
                raise StoreUnavailableError(name) from e

        return call


def answering(store: ClaimStore) -> ClaimStore:
    """`store`, whose calls that fail raise StoreUnavailableError, a refusal apart: so a caller tells the store's
    outage from a bug in its own work around the calls."""
    return cast(ClaimStore, _Answering(store))


SECRETS_CACHE = 256  # run trees whose index and automaton a worker process keeps, the most recently used


@dataclass(frozen=True)
class Secrets:
    """A run tree's secret index at one version, its automaton, and its strings as a set."""

    index: Index
    matcher: Matcher
    known: frozenset[str]


SECRETS: "OrderedDict[tuple[str, str], Secrets]" = OrderedDict()
# The builds running, one per run tree and version (and event loop): every boundary that misses the cache meanwhile
# waits for it instead of building the same automaton again.
_BUILDING: "dict[tuple[asyncio.AbstractEventLoop, str, str, int], asyncio.Future[Secrets]]" = {}


def _built(index: Index) -> Secrets:
    return Secrets(index, Matcher(index.strings), frozenset(index.strings))


def _kept(key: tuple[str, str], held: Secrets) -> None:
    cached = SECRETS.get(key)
    if cached is None or cached.index.version < held.index.version:  # never an older version over a newer
        SECRETS[key] = held


def _ended(key: tuple[str, str], building: tuple[Any, ...], build: "asyncio.Future[Secrets]") -> None:
    """A build that ended: its automaton cached before the build is let go, in one step. The boundaries waiting for
    it resume a loop iteration later, and a boundary that ran in between found neither and built it again."""
    if not build.cancelled() and build.exception() is None:
        _kept(key, build.result())
    _BUILDING.pop(building, None)


async def secrets_for(index: Index, tenant: str, root: str) -> Secrets:
    """`index` (just read or extended) with its automaton: built once per version, in a worker thread, and cached
    with it (at the index's bounds a build takes about a second, which on the event loop would stall every activity
    and workflow task of the worker). Boundaries that miss the cache while it's built share
    the build; the cache keeps the newest version built, and an older index asked for is still the one returned."""
    key = (tenant, root)
    held = SECRETS.get(key)
    if held is None or held.index.version != index.version:
        building = (asyncio.get_running_loop(), tenant, root, index.version)
        build = _BUILDING.get(building)
        if build is None:
            build = _BUILDING[building] = asyncio.ensure_future(asyncio.to_thread(_built, index))
            build.add_done_callback(functools.partial(_ended, key, building))
        held = await asyncio.shield(build)  # a boundary cancelled meanwhile leaves the build to the others
        _kept(key, held)
    if key in SECRETS:
        SECRETS.move_to_end(key)
    while len(SECRETS) > SECRETS_CACHE:
        SECRETS.popitem(last=False)
    return held


async def secrets_of(store: ClaimStore, tenant: str, root: str) -> Secrets:
    """The tree's index as it is now, with its automaton: read again, and built, only when its version moved
    since this process last held it, which a version check tells."""
    held = SECRETS.get((tenant, root))
    if held is not None and await store.index_version(tenant, root) == held.index.version:
        return await secrets_for(held.index, tenant, root)
    return await secrets_for(await store.index(tenant, root), tenant, root)


def caller() -> tuple[str, str]:
    """The tenant and the run the current activity's server-built workflow id names: a batch's is its run's."""
    workflow_id = activity.info().workflow_id or ""
    tenant, run = tenant_of(workflow_id), run_of(workflow_id)
    if tenant is None or run is None:
        raise ApplicationError("This activity's workflow id names no run.", type=INTERNAL_ERROR, non_retryable=True)
    return tenant, run


def _fetcher(store: ClaimStore, tenant: str, run: str) -> Fetch:
    async def fetch(claim_id: str) -> StoredClaim:
        return await store.fetch(tenant, run, claim_id)

    return fetch


def _claim_id(seed: str, index: int) -> uuid.UUID:
    """A result's claim id: the same for the same request, on a retry."""
    return uuid.uuid5(uuid.UUID(seed), str(index))


async def _bindings(bindings: Mapping[str, Any], declarations: Mapping[str, str], fetch: Fetch) -> dict[str, Any]:
    """One binding set with its handles resolved and type-checked now, as binding checks a plain one."""
    out: dict[str, Any] = {}
    for name, value in bindings.items():
        if not contains_marker(value):
            out[name] = value
            continue
        found = await resolve_value(value, fetch)
        if found is MISSING:
            raise BindingError(f"`{name}` is missing")
        if not T.conforms(declarations.get(name, T.DYN), found):
            raise BindingError(f"`{name}` doesn't match its declared type {declarations.get(name, T.DYN)}")
        check_json(name, found)
        out[name] = found
    return out


async def _claimed(
    store: ClaimStore, tenant: str, run: str, claims: Claiming, results: list[tuple[int, Any]]
) -> dict[int, dict[str, Any]]:
    """`results` (an index and a value each), past the inline limit, written as size claims: each index's outcome,
    now its handle."""
    if not results:
        return {}
    rows = [
        NewClaim(_claim_id(claims.seed, i), value, uuid.UUID(run), uuid.UUID(claims.root_run_id))
        for i, value in results
    ]
    await store.write(tenant, rows, kind="cel", step_id=claims.step_id, iteration_key=claims.iteration_key)
    return {i: {"ok": ClaimRef(str(row.id)).to_json()} for (i, _), row in zip(results, rows, strict=True)}


def _large(value: Any) -> bool:
    """Larger than the workflow may hold inline: a size claim."""
    return json_bytes(value) > inline_limit()


async def _masked(outcomes: list[dict[str, Any]], store: ClaimStore, tenant: str, root: str) -> list[dict[str, Any]]:
    """Every error message masked against the run tree's secrets before it leaves the activity."""
    if not any("error" in o for o in outcomes):
        return outcomes
    secrets = (await secrets_of(store, tenant, root)).matcher
    return [
        {**o, "message": secrets.mask(str(o.get("message", "")), REDACTED)} if "error" in o else o for o in outcomes
    ]


def unforged(outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The evaluator's outcomes, a value that holds the marker refused: CEL can build such a map, and it's no
    handle."""
    return [{"error": cel.EVALUATION_ERROR, "message": RESERVED} if "ok" in o and contains_marker(o["ok"]) else o
            for o in outcomes]  # fmt: skip


# What one evaluator call may carry once the sets' handles are resolved: its frame limit, less a margin for how the
# client re-encodes the request
FRAME_BYTES = ipc.MAX_REQUEST - 4096
FRAME_TOO_LARGE = "the referenced values exceed the 4 MiB request limit"


def _cached(fetch: Fetch) -> Fetch:
    """`fetch`, each claim read once for the call: binding sets that share a claim (one handle in every set) don't each
    fetch it."""
    seen: dict[str, Any] = {}

    async def cached(claim_id: str) -> Any:
        if claim_id not in seen:
            seen[claim_id] = await fetch(claim_id)
        return seen[claim_id]

    return cached


def _within_frame(
    request: Mapping[str, Any], ready: list[tuple[int, dict[str, Any]]]
) -> list[tuple[list[tuple[int, dict[str, Any]]], list[int]]]:
    """The resolved sets in order, cut into evaluator calls within FRAME_BYTES, and with each the sets too large for any
    call alone. Resolved, a set weighs what its handles hold: a shared claim keeps the workflow's request small, but
    its 1,000 sets each carry the shared value again here."""
    base = len(canonical_json({**request, "bindings": []}))
    out: list[tuple[list[tuple[int, dict[str, Any]]], list[int]]] = []
    chunk: list[tuple[int, dict[str, Any]]] = []
    refused: list[int] = []
    size = base
    for i, bindings in ready:
        weight = len(canonical_json(bindings)) + 1
        if base + weight > FRAME_BYTES:
            refused.append(i)
            continue
        if chunk and size + weight > FRAME_BYTES:
            out.append((chunk, refused))
            chunk, refused, size = [], [], base
        chunk.append((i, bindings))
        size += weight
    if chunk or refused:
        out.append((chunk, refused))
    return out


async def evaluate_claimed(
    request: dict[str, Any], claims: Claiming, store: ClaimStore, evaluate: Evaluate
) -> list[dict[str, Any]]:
    """`cel.evaluate` over bindings that may hold handles: one outcome per binding set, in order. A set whose handles
    can't be resolved fails alone (`claim_unavailable`, or `type_mismatch` for a value of the wrong type). A result past
    the inline limit comes back as its claim's handle; every error message is masked."""
    tenant, run = caller()
    fetch = _cached(_fetcher(store, tenant, run))
    sets = request["bindings"]
    outcomes: list[dict[str, Any] | None] = [None] * len(sets)
    ready: list[tuple[int, dict[str, Any]]] = []
    for i, bindings in enumerate(sets):
        try:
            plain = await _bindings(bindings, request["declarations"], fetch)
        except UNREADABLE:
            outcomes[i] = {"error": CLAIM_UNAVAILABLE, "message": UNAVAILABLE}
            continue
        except BindingError as e:
            outcomes[i] = {"error": cel.TYPE_MISMATCH, "message": str(e)}
            continue
        ready.append((i, plain))
    for chunk, refused in _within_frame(request, ready):
        for i in refused:
            outcomes[i] = {"error": cel.INPUT_TOO_LARGE, "message": FRAME_TOO_LARGE}
        if chunk:
            answered = unforged(await evaluate({**request, "bindings": [b for _, b in chunk]}))
            for (i, _), outcome in zip(chunk, answered, strict=True):
                outcomes[i] = outcome
    done = [o if o is not None else {"error": cel.EVALUATION_ERROR, "message": UNAVAILABLE} for o in outcomes]
    large = [(i, o["ok"]) for i, o in enumerate(done) if "ok" in o and _large(o["ok"])]
    for i, outcome in (await _claimed(store, tenant, run, claims, large)).items():
        done[i] = outcome
    return await _masked(done, store, tenant, claims.root_run_id)


async def join_claimed(parts: list[Any], claims: Claiming, store: ClaimStore) -> dict[str, Any]:
    """A template whose parts are handles, joined here once they're resolved: its text, claimed past the inline
    limit."""
    tenant, run = caller()
    fetch = _fetcher(store, tenant, run)
    read: list[str | Part] = []
    for p in parts:
        if isinstance(p, str):
            read.append(p)
            continue
        found = Part.from_json(p)
        if found.found is not MISSING and contains_marker(found.found):
            try:
                resolved = await resolve_value(found.found, fetch)
            except UNREADABLE:
                return {"error": CLAIM_UNAVAILABLE, "message": UNAVAILABLE}
            found = Part(resolved, found.default, found.path)
        read.append(found)
    try:
        text = join(read)
    except ValueFailure as e:
        [failed] = await _masked(
            [{"error": e.failure.code, "message": e.failure.message}], store, tenant, claims.root_run_id
        )
        return failed
    if _large(text):
        return (await _claimed(store, tenant, run, claims, [(0, text)]))[0]
    return {"ok": text}


async def derive(data: DeriveInput, store: ClaimStore) -> DeriveResult:
    """`claims.derive`: whether a handle addresses anything, and null; past POINTER_MAX, what it addresses as a claim
    of its own, owned by the calling run."""
    tenant, run = caller()
    source = ClaimRef.of(data.handle)
    if source is None:
        raise ApplicationError("Not a handle.", type=INTERNAL_ERROR, non_retryable=True)
    try:
        found = await part(source, _fetcher(store, tenant, run))
    except UNREADABLE:
        raise ApplicationError(UNAVAILABLE, type=CLAIM_UNAVAILABLE, non_retryable=True) from None
    if found is None:
        return DeriveResult(None, present=False)
    if found.value is None:
        return DeriveResult(None)
    if not source.too_long():
        return DeriveResult(source.to_json())
    new = NewClaim(uuid.UUID(data.claim_id), found.value, uuid.UUID(run), uuid.UUID(data.root_run_id))
    await store.write(tenant, [new], kind="derived", step_id=data.step_id, iteration_key=data.iteration_key)
    return DeriveResult(ClaimRef(data.claim_id).to_json())


# --- the step boundary ----------------------------------------------------------------------------------------------


async def resolved_config(config: dict[str, Any], store: ClaimStore) -> dict[str, Any]:
    """A step's config with its handles resolved, for the run the activity's workflow id names. Raises
    ClaimUnavailableError."""
    if not contains_marker(config):
        return config
    tenant, run = caller()
    return dict(await resolve_value(config, _fetcher(store, tenant, run)))


async def claim_output(output: Any, schema: Mapping[str, Any], step: StepInput, store: ClaimStore) -> Any:
    """A step's output as it may leave the activity: the strings it holds where the node's output schema marks it
    sensitive join the run tree's index, so text that repeats one is masked where the run is shown; then what's larger
    than 64 KiB is claimed, and the envelope down to the inline limit. The claims' ids come from the attempt and their
    place, so writing them again writes the same rows. Past the index's bounds nothing is written."""
    tenant, run = caller()
    root = step.root_run_id or run
    seed = uuid.uuid5(_OUTPUTS, f"{run}/{step.step_id}/{step.iteration_key}/{step.attempt}")
    await store.remember(tenant, root, marked_strings(output, schema))
    done = split(output, lambda pointer: str(uuid.uuid5(seed, pointer)), envelope=inline_limit())
    rows = [NewClaim(uuid.UUID(c.id), c.value, uuid.UUID(run), uuid.UUID(root)) for c in done.claims]
    if rows:
        await store.write(tenant, rows, kind="output", step_id=step.step_id, iteration_key=step.iteration_key)
    return done.envelope


# --- a filter over claims ---------------------------------------------------------------------------------------------

FILTER_BATCH = 1_000  # items per evaluator request
NOT_A_LIST = "`items` must be a list."
NOT_A_DECISION = "`predicate` must give true or false."


async def filter_claimed(
    request: dict[str, Any], spec: dict[str, Any], claims: Claiming, store: ClaimStore, evaluate: Evaluate
) -> dict[str, Any]:
    """A filter over a claimed list, run whole here: its items resolved, its predicate evaluated per item in the
    evaluator, and the kept items stored as a claim. The outcome: the claim's handle, the kept count and the input
    count."""
    tenant, run = caller()
    fetch = _fetcher(store, tenant, run)
    record = ExpressionRecord.from_json(spec["record"])
    try:
        items = await resolve_value(spec["items"], fetch)
        base = await _bindings(request["bindings"][0], request["declarations"], fetch)
    except UNREADABLE:
        return {"error": CLAIM_UNAVAILABLE, "message": UNAVAILABLE}
    except BindingError as e:
        [failed] = await _masked([{"error": cel.TYPE_MISMATCH, "message": str(e)}], store, tenant, claims.root_run_id)
        return failed
    if not isinstance(items, list):
        return {"error": cel.TYPE_MISMATCH, "message": NOT_A_LIST}
    kept: list[Any] = []
    for start in range(0, len(items), FILTER_BATCH):
        try:
            sets = [
                bind_item(record, base, item, start + i) for i, item in enumerate(items[start : start + FILTER_BATCH])
            ]
        except BindingError as e:
            [failed] = await _masked(
                [{"error": cel.TYPE_MISMATCH, "message": str(e)}], store, tenant, claims.root_run_id
            )
            return failed
        for i, outcome in enumerate(await evaluate({**request, "bindings": sets}), start):
            if "error" in outcome:  # the filter fails at its first failing item
                [failed] = await _masked([outcome], store, tenant, claims.root_run_id)
                return failed
            if not isinstance(outcome["ok"], bool):
                return {"error": cel.TYPE_MISMATCH, "message": NOT_A_DECISION}
            if outcome["ok"]:
                kept.append(items[i])
    claim_id = _claim_id(claims.seed, 0)
    new = NewClaim(claim_id, kept, uuid.UUID(run), uuid.UUID(claims.root_run_id))
    await store.write(tenant, [new], kind="filter", step_id=claims.step_id, iteration_key=claims.iteration_key)
    return {"ok": {"items": ClaimRef(str(claim_id)).to_json(), "count": len(kept), "input": len(items)}}


# --- crossing between runs -----------------------------------------------------------------------------------------


CLOSURE_READS = 1_000  # claims a closure checks at once: read in groups bounded by bytes, their handles kept


async def _closure(claim_ids: Sequence[str], nested: Callable[[Sequence[str]], Awaitable[set[str]]]) -> list[str]:
    """`claim_ids` and every claim nested in them: what a run must be granted to resolve their handles. Read a level
    at a time, a thousand claims a read (a claim a session, about 7 ms each, timed a crossing of 7,500 out), keeping
    only the handles each nests: its values let go a group at a time, never a thousand large ones at once."""
    seen: set[str] = set()
    level = sorted(set(claim_ids))
    while level:
        seen.update(level)
        found: set[str] = set()
        for at in range(0, len(level), CLOSURE_READS):
            found.update(await nested(level[at : at + CLOSURE_READS]))
        level = sorted(found - seen)
    return sorted(seen)


# A crossing's claim values kept for its resolution at once, at most: their ciphertexts' bytes, a group's
HELD_BYTES = 16 * 1024 * 1024


@dataclass
class Level:
    """A level of a closure as `read_level` reads it: the values kept, their bytes, and the handles they all nest."""

    kept: dict[str, StoredClaim] = field(default_factory=dict)
    kept_bytes: int = 0
    nested: set[str] = field(default_factory=set)


async def _walked(store: ClaimStore, tenant: str, run: str, value: Any) -> tuple[dict[str, StoredClaim], list[str]]:
    """Every claim `value`'s handles reach, as `run` reads them, a level at a time and `CLOSURE_READS` a read: the
    closure (granted to the child), and the values of the first read, up to `HELD_BYTES`, which its resolution reads
    one claim at a time otherwise (a sub-flow's input of 10,000 claims took 38.5 s of its crossing's minute, a claim a
    session; never every value at once). Nested past `NESTING_MAX`, refused, as resolving it is."""
    held: dict[str, StoredClaim] = {}
    seen: set[str] = set()
    room = HELD_BYTES
    level = sorted({h.id for _, h in handles_in(value)})
    for depth in range(NESTING_MAX + 2):
        if not level:
            break
        if depth > NESTING_MAX:
            raise NestingError("Claims nested too deep.")
        seen.update(level)
        found: set[str] = set()
        for at in range(0, len(level), CLOSURE_READS):
            read = await store.read_level(tenant, run, level[at : at + CLOSURE_READS], room)
            held.update(read.kept)
            room -= read.kept_bytes
            found |= read.nested
        level = sorted(found - seen)
    return held, sorted(seen)


def _from(held: dict[str, StoredClaim], fetch: Fetch) -> Fetch:
    """`fetch`, answered from `held` where it can be."""

    async def read(claim_id: str) -> StoredClaim:
        found = held.get(claim_id)
        return found if found is not None else await fetch(claim_id)

    return read


async def _granted(store: ClaimStore, tenant: str, run: str, to: str, value: Any, root: str) -> None:
    async def nested(claim_ids: Sequence[str]) -> set[str]:
        return await store.nested(tenant, run, claim_ids)

    ids = await _closure([h.id for _, h in handles_in(value)], nested)
    if ids:
        await store.grant(tenant, granted_by=run, to=to, claim_ids=ids, root_run_id=root)


async def grant(data: GrantInput, store: ClaimStore) -> None:
    """`claims.grant`: the calling run grants the handles in `value`, and the claims they nest, to `to_run_id`."""
    tenant, run = caller()
    try:
        await _granted(store, tenant, run, data.to_run_id, data.value, data.root_run_id)
    except UNREADABLE:
        raise ApplicationError(UNAVAILABLE, type=CLAIM_UNAVAILABLE, non_retryable=True) from None


async def child_input(data: ChildInput, store: ClaimStore) -> ChildInputResult:
    """`claims.child_input`: the calling run's input for its child, checked against the child's schema with its values
    resolved, then split by size for the child with the run's own handles left in place; the run's handles, and the
    claims they nest, are granted to the child, and the strings the input holds where the child's schema marks it
    sensitive join the tree's index. With no version to read the schema from, the crossing fails here: the child never
    starts."""
    tenant, run = caller()
    schema = await store.input_schema(tenant, data.version_id)
    if schema is None:
        raise ApplicationError(NO_CHILD_VERSION, type=VERSION_UNUSABLE, non_retryable=True)
    seed = uuid.uuid5(_INPUTS, data.child_run_id)
    child, root = uuid.UUID(data.child_run_id), uuid.UUID(data.root_run_id)
    if nests_too_deep(data.value, handles=True):  # the envelope's own depth first, before any read
        return ChildInputResult(reasons=[TOO_DEEP])
    try:
        held, closure = await _walked(store, tenant, run, data.value)  # read once: checked, granted below
        fetch = _from(held, _fetcher(store, tenant, run))
        try:  # bounded through every claim it reads: a chain of shallow ones, or one deep
            resolved = await resolve_value(data.value, fetch, max_depth=MAX_DEPTH)
        except InputTooDeepError:
            return ChildInputResult(reasons=[TOO_DEEP])
        try:
            secrets, _ = await asyncio.to_thread(examined, schema, resolved)
        except InputRefusedError as e:
            return ChildInputResult(reasons=e.reasons)
    except UNREADABLE:
        raise ApplicationError(UNAVAILABLE, type=CLAIM_UNAVAILABLE, non_retryable=True) from None
    del held, fetch, resolved  # the values kept: the split and the writes need only the handles
    try:
        done = split(data.value, lambda pointer: str(uuid.uuid5(seed, pointer)), handles=True)
    except ForgedHandleError:
        return ChildInputResult(reasons=[FORGED])
    rows = [(NewClaim(uuid.UUID(c.id), c.value, child, root), c.pointer) for c in done.claims]
    try:
        await store.remember(tenant, data.root_run_id, secrets)
    except SecretIndexLimitError as e:  # the step fails with the bound's code, never retried
        raise ApplicationError(str(e), type=SECRET_INDEX_LIMIT, non_retryable=True) from None
    if rows:
        await store.write_inputs(tenant, rows)
    try:
        if closure:
            await store.grant(tenant, granted_by=run, to=data.child_run_id, claim_ids=closure,
                              root_run_id=data.root_run_id)  # fmt: skip
    except UNREADABLE:
        raise ApplicationError(UNAVAILABLE, type=CLAIM_UNAVAILABLE, non_retryable=True) from None
    return ChildInputResult(trigger=done.envelope)


async def spill(data: SpillInput, store: ClaimStore) -> None:
    """`claims.spill`: the workflow's values written as size claims owned by its run: before a command carries their
    handles, or a finished loop's collected list. Written again, a claim must hold the same content, or nothing is
    written."""
    tenant, run = caller()
    new = [
        NewClaim(uuid.UUID(entry["id"]), entry["value"], uuid.UUID(run), uuid.UUID(data.root_run_id or run))
        for entry in data.claims
    ]
    if new:
        await store.write(tenant, new, kind="spill", step_id=data.step_id, iteration_key=data.iteration_key)


async def message(data: MessageInput, store: ClaimStore) -> MessageResult:
    """`claims.message`: a failure's message (`flow.fail`), as it may be recorded: its handles resolved, and every
    secret the run knows masked, against the index as it is now, a literal's too: it may repeat a secret learned since
    it was written. The message becomes the run's error, its result's and its failure handler's."""
    tenant, run = caller()
    try:
        found = await resolve_value(data.value, _fetcher(store, tenant, run))
    except UNREADABLE:
        raise ApplicationError(UNAVAILABLE, type=CLAIM_UNAVAILABLE, non_retryable=True) from None
    value = "" if found is MISSING or found is None else found
    text = value if isinstance(value, str) else json.dumps(value)
    return MessageResult((await secrets_of(store, tenant, data.root_run_id)).matcher.mask(text, REDACTED))
