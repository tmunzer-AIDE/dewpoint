# SPDX-License-Identifier: Apache-2.0
"""Splitting a value into claims by size: a run's input before it starts (a trigger at admission, a sub-flow's input
when its parent starts it), a step's output as it leaves its activity, and the workflow's own values before a command
carries them. An input was validated against its schema first.

1. **Size:** a value larger than SIZE_CLAIM is claimed, after its own large parts, so it holds handles where they
   were.
2. **The envelope:** while the value passes its limit (TRIGGER_INLINE, or the limit a step's output is sent with), its
   largest remaining part is claimed, ties broken by pointer; a part is worth claiming only if it weighs more than the
   handle that replaces it. The root goes last, and the value is then one handle.

The result is the envelope, with handles in place of claims, and the claims in the order they were made: a claim's
nested handles always name claims made before it. Nothing is claimed for being sensitive: what a schema marks
`x-sensitive` stays in the envelope, and is redacted where a run is shown (`engine.runtime.projection`).

`sized` fits the workflow's own values within a command's room. Ids come from the caller (`new_id`): random at
admission, derived where a retry must make the same ones."""

import copy
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from dewpoint.engine.handles import ClaimRef, contains_marker, escape, tokens

TRIGGER_INLINE = 65_536  # a run's input envelope, as JSON, at most
SIZE_CLAIM = 65_536  # a value larger than this, as JSON, is a size claim (the local CEL per-value cap)
HANDLE_BYTES = len(json.dumps(ClaimRef(str(uuid.UUID(int=0))).to_json(), separators=(",", ":")))


class ForgedHandleError(ValueError):
    """An input that holds the handle marker: data from outside never crosses into a run as a handle."""


@dataclass(frozen=True)
class Claim:
    id: str
    pointer: str  # where in the input it was claimed from
    value: Any  # may hold handles to claims made before it


@dataclass(frozen=True)
class Split:
    envelope: Any
    claims: tuple[Claim, ...]


def json_bytes(value: Any) -> int:
    """A value's JSON bytes, as the SDK's converter writes it."""
    return len(json.dumps(value, separators=(",", ":")))


def _without_handles(value: Any) -> Any:
    if ClaimRef.of(value) is not None:
        return None
    if isinstance(value, dict):
        return {k: _without_handles(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_handles(v) for v in value]
    return value


class _Splitter:
    def __init__(self, value: Any, new_id: Callable[[str], str]) -> None:
        self.doc, self.new_id = copy.deepcopy(value), new_id
        self.claims: list[Claim] = []

    def _parent(self, pointer: str) -> tuple[Any, str | int]:
        parts = tokens(pointer)
        node = self.doc
        for part in parts[:-1]:
            node = node[int(part)] if isinstance(node, list) else node[part]
        last = parts[-1]
        return node, int(last) if isinstance(node, list) else last

    def claim(self, pointer: str) -> None:
        if pointer == "":
            value, self.doc = self.doc, None
        else:
            node, key = self._parent(pointer)
            value = node[key]
        made = Claim(self.new_id(pointer), pointer, value)
        self.claims.append(made)
        handle = ClaimRef(made.id).to_json()
        if pointer == "":
            self.doc = handle
        else:
            node[key] = handle

    def by_size(self, value: Any, path: list[str | int]) -> int:
        """Claims every part larger than SIZE_CLAIM, innermost first, below `path`; returns `value`'s size after. A
        part's place is written only when it's claimed: written for each, a long name above many values would cost
        far more than they hold."""
        if ClaimRef.of(value) is not None:
            return json_bytes(value)
        if isinstance(value, dict | list):
            for key in list(value) if isinstance(value, dict) else range(len(value)):
                path.append(key)
                if self.by_size(value[key], path) > SIZE_CLAIM:
                    self.claim("".join("/" + escape(part) for part in path))
                path.pop()
        return json_bytes(value)

    def _at(self, pointer: str) -> Any:
        node = self.doc
        for part in tokens(pointer):
            node = node[int(part)] if isinstance(node, list) else node[part]
        return node

    def fit(self, pointer: str, limit: int, part: int) -> None:
        """Claims the largest parts below `pointer`, largest first (ties by pointer), until it weighs at most `limit`.
        A part past `part` is fitted first, so no claim weighs more than `part` (a leaf can't be split): each fits
        one spill. A part is worth claiming only if it weighs more than the handle that replaces it."""
        node = self._at(pointer)
        while json_bytes(node) > limit:
            pairs = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
            kids = [(json_bytes(v), k) for k, v in pairs if ClaimRef.of(v) is None]
            kids = [kw for kw in kids if kw[0] > HANDLE_BYTES]
            if not kids:
                return
            # The parts of one value differ by their last token alone, so it orders them as their places would; the
            # place is written for the one chosen: written for each, a long name above many parts would cost far
            # more than they hold.
            weight, last = min(((w, escape(k)) for w, k in kids), key=lambda kw: (-kw[0], kw[1]))
            at = pointer + "/" + last
            if weight > part and isinstance(self._at(at), (dict, list)):
                self.fit(at, part, part)
                if json_bytes(self._at(at)) < weight:  # it shrank: what's largest now, and does this still pass?
                    node = self._at(pointer)
                    continue
            self.claim(at)
            node = self._at(pointer)

    def envelope(self, limit: int) -> None:
        total = json_bytes(self.doc)
        if total <= limit:
            return
        children: list[tuple[str | int, Any]] = (
            list(self.doc.items()) if isinstance(self.doc, dict) else list(enumerate(self.doc))
            if isinstance(self.doc, list) else []
        )  # fmt: skip
        sized = [(json_bytes(child), "/" + escape(key)) for key, child in children if ClaimRef.of(child) is None]
        for weight, pointer in sorted(sized, key=lambda wp: (-wp[0], wp[1])):
            if total <= limit:
                return
            if weight <= HANDLE_BYTES:
                break
            self.claim(pointer)
            total -= weight - HANDLE_BYTES
        if total > limit:
            self.claim("")


def sized(value: Any, new_id: Callable[[str], str], *, envelope: int, part: int) -> Split:
    """`value`, the workflow's own, within `envelope`: its largest parts claimed first, none weighing more than
    `part`; the root last when nothing else is left to claim. Its handles stay where they are."""
    s = _Splitter(value, new_id)
    if ClaimRef.of(s.doc) is None and json_bytes(s.doc) > envelope:
        s.fit("", envelope, part)
        if json_bytes(s.doc) > envelope:
            s.claim("")
    return Split(s.doc, tuple(s.claims))


def split(value: Any, new_id: Callable[[str], str], *, handles: bool = False, envelope: int = TRIGGER_INLINE) -> Split:
    """`value` (a validated trigger or sub-flow input, or an activity's result) as its envelope and its claims
    (above). `handles`: the value may hold the run's own handles (a sub-flow's input, from its parent), left where
    they are; any other use of the marker is still refused. `envelope`: the envelope's limit, the trigger's or the
    inline threshold a step's output is split to."""
    if contains_marker(_without_handles(value) if handles else value):
        raise ForgedHandleError("An input that holds the handle marker.")
    s = _Splitter(value, new_id)
    if ClaimRef.of(s.doc) is None:
        s.by_size(s.doc, [])
        s.envelope(envelope)
    return Split(s.doc, tuple(s.claims))
