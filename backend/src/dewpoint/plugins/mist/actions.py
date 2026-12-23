# SPDX-License-Identifier: Apache-2.0
"""The Mist actions' nodes: a device's firmware upgrade, the claim of devices into the org's inventory, and their
assignment to a site and back. Each is a curated operation (`MistOperation`): the map allows it to its node, its site
is the connection's org's, its path values are checked. Unlike one, the map allows it to its own nodes only, never to
`mist.api.write`, and as `ambiguous` whatever its method: a step is never retried once its request was sent.

- The upgrade and the claim send the body the description gives them; each claim code is sensitive.
- The inventory's assignment is one operation whose body's `op` chooses what it does. It has a node for `assign` and
  one for `unassign`; each sends its own `op` with the fields its config takes, and nothing else, so no node sends
  `delete`, `downgrade_to_jsi` or `upgrade_to_mist`. It never reads the inventory first: the GET at its path answers
  a list, not an object to merge into. An assign's site is checked to be the connection's org's before it's sent.
- An action's answer was never seen from a live org, so its output requires no field: one Mist leaves out can't fail
  a step whose request was sent."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, ClassVar

from pydantic import BaseModel

from dewpoint.plugins.mist import display, oas, policy, routing
from dewpoint.plugins.mist.client import MistClient
from dewpoint.plugins.mist.nodes import (
    MistOperation,
    OperationUnavailable,
    _class_name,
    _description,
    _shape,
    config_schema,
    output_schema,
)
from dewpoint.plugins.mist.schemas import SCHEMA_LIST, SCHEMA_MAP, SCHEMA_ONE, converted, resolved, with_defs
from dewpoint.plugins.mist.titles import title
from dewpoint.sdk import FatalError, Node, SideEffect, StepContext, declared_model
from dewpoint.sdk.fields import CONNECTION, LITERAL, OPTIONS

ONCE = " Never retried once sent: when its answer is lost, the step's outcome is unknown."


@dataclass(frozen=True)
class Shown:
    """What an action's node shows, and, for the assignment, the `op` it sends and the body fields its config takes."""

    title: str
    description: str
    body_title: str | None = None
    op: str | None = None
    fields: tuple[str, ...] = ()


SHOWN: dict[str, Shown] = {
    "mist.site_devices.upgrade": Shown(
        "Upgrade device",
        "Starts or schedules one device's firmware upgrade to a version, or to `stable`. The answer is the upgrade's"
        " status when Mist accepted it, not its completion.",
    ),
    "mist.org_inventory.claim": Shown("Claim org inventory", "", "Claim codes"),
    "mist.org_inventory.assign": Shown(
        "Assign org inventory to a site",
        "Assigns devices of the org's inventory to a site. The answer lists the devices assigned and those in error.",
        op="assign",
        fields=("site_id", "macs", "serials", "no_reassign", "mist_configured"),
    ),
    "mist.org_inventory.unassign": Shown(
        "Unassign org inventory",
        "Unassigns devices of the org's inventory from their site. The answer lists the devices unassigned and those"
        " in error.",
        op="unassign",
        fields=("macs", "serials"),
    ),
}
# The assignment's fields as its config describes them: the description's own text speaks of every `op` at once.
DESCRIPTIONS = {
    "site_id": "The site the devices go to.",
    "macs": "The devices' MAC addresses.",
    "serials": "The devices' serial numbers. Mist's description names MAC addresses for this operation, and serial"
    " numbers only for deleting.",
    "no_reassign": "Answer an error for a device already assigned to a site, rather than moving it.",
    "mist_configured": "Whether Mist may configure the device (a switch or a gateway).",
}
DEVICES = ("macs", "serials")


class NoDevices(FatalError):
    def __init__(self) -> None:
        super().__init__("mist.no_devices", "Name at least one device, by MAC address or serial number.")


class MistAction(MistOperation):
    """An action's node. Generated subclasses set MistOperation's class attributes."""


class InventoryAssignment(MistAction):
    """One `op` of the inventory's assignment. Generated subclasses set the class attributes below too."""

    op: ClassVar[str]
    fields: ClassVar[tuple[str, ...]]

    def _body(self, values: Mapping[str, Any]) -> tuple[Any, list[str]]:
        """The node's `op` and the fields its config takes, whatever else the config holds."""
        if not any(values.get(name) for name in DEVICES):
            raise NoDevices()
        return {"op": self.op, **{name: values[name] for name in self.fields if name in values}}, []

    def _checked(self, config: Any) -> tuple[dict[str, Any], Any, list[str]]:
        values, body, clear = super()._checked(config)
        if "site_id" in body and policy.load().read(self.operation, self.type, routing.SITE_CHECK) is None:
            raise OperationUnavailable()  # the site check is a read the map must allow
        return values, body, clear

    async def simulate(self, ctx: StepContext, config: Any) -> BaseModel:
        simulated = await super().simulate(ctx, config)
        answer: Any = {**simulated.model_dump(), "op": self.op}
        return self.Output.model_construct(answer)

    async def _send(
        self, ctx: StepContext, client: MistClient, path: str, values: dict[str, Any], body: Any, clear: list[str]
    ) -> Any:
        if "site_id" in body:
            await client.check_site(body["site_id"])
        return await super()._send(ctx, client, path, values, body, clear)


def _optional(node: Any) -> Any:
    """`node`, an output schema, requiring no field at any depth."""
    if isinstance(node, list):
        return [_optional(sub) for sub in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "required":
            continue
        if (key in SCHEMA_MAP or key == "$defs") and isinstance(value, dict):
            out[key] = {name: _optional(sub) for name, sub in value.items()}
        else:
            out[key] = _optional(value) if key in SCHEMA_ONE or key in SCHEMA_LIST else value
    return out


def assignment_config(
    doc: Mapping[str, Any], op: oas.Operation, fields: tuple[str, ...], pickers: Mapping[str, str]
) -> dict[str, Any]:
    """The connection and the body fields a node of the assignment takes, each at the config's root, as the
    description types them; never `op`. A site is an id and required."""
    media = (oas.resolve(doc, op.spec["requestBody"]).get("content") or {}).get("application/json", {})
    declared = oas.resolve(doc, media.get("schema", {})).get("properties", {})
    props: dict[str, Any] = {
        "connection": {"type": "string", "format": "uuid", "title": "Connection", LITERAL: True, CONNECTION: "mist"}
    }
    required = ["connection"]
    for name in fields:
        props[name] = {
            **converted(resolved(doc, declared[name]), output=False),  # the type alone: its text is every op's
            "title": title(name) if name == "site_id" else display.setting_title(name),
            "description": DESCRIPTIONS[name],
        }
        props[name].pop("default", None)  # only what the config sets is sent
        if name == "site_id":
            props[name]["pattern"] = f"^{routing.UUID}$"
            required.append(name)
        if name in pickers:
            props[name][OPTIONS] = True
    out = {"type": "object", "properties": props, "required": required, "additionalProperties": False}
    return with_defs(doc, out, [resolved(doc, declared[name]) for name in fields], output=False, partial=False)


def build() -> tuple[type[Node], ...]:
    """Every action's nodes, in the map's order: the operations the map allows to their own nodes only, the device
    utilities aside."""
    doc, ops, entries = oas.document(), oas.operations(), policy.load().entries
    lists = {e.path: op_id for op_id, e in sorted(entries.items()) if e.state == "allowed"
             and routing.is_list(doc, ops[op_id])}  # fmt: skip
    out: list[type[Node]] = []
    for op_id, entry in sorted(entries.items()):
        if entry.state != "allowed" or entry.utility is not None or entry.generic or entry.side_effect is None:
            continue
        op = ops[op_id]
        answer = oas.answer(doc, op)
        shape, _ = _shape(doc, op, answer)
        if shape != "object":
            raise ValueError(f"{op_id}: an action answers an object")
        for type_ in entry.nodes:
            shown, name = SHOWN[type_], _class_name(type_)
            base: type[MistOperation] = MistAction
            extra: dict[str, Any] = {}
            if shown.op is None:
                pickers = {f: o for f, o in routing.pickers(op.path, entry.scope, lists).items() if o in entry.reads}
                config = config_schema(doc, op, shape, None, False, pickers)
                if shown.body_title is not None:
                    config["properties"]["body"]["title"] = shown.body_title
                config = display.titled(config)
            else:
                base, extra = InventoryAssignment, {"op": shown.op, "fields": shown.fields}
                sites = lists.get(routing.SITES)
                pickers = {"site_id": sites} if "site_id" in shown.fields and sites in entry.reads else {}
                config = assignment_config(doc, op, shown.fields, pickers)
            listed = {f: entries[o].nodes[0] for f, o in pickers.items()}  # each options field's list step
            attrs: dict[str, Any] = {
                "__module__": __name__,
                "__qualname__": name,
                "type": type_,
                "version": 1,
                "title": shown.title,
                "description": (shown.description or _description(op)) + ONCE,
                "Config": declared_model(
                    f"{name}Config", display.displayed(type_, config, lists=listed), formats=(), checked=False
                ),
                "Output": declared_model(
                    f"{name}Output", _optional(output_schema(doc, answer, shape)), formats=(), checked=False
                ),
                "side_effect": SideEffect(entry.side_effect),
                "capabilities": frozenset({entry.capability}),
                "timeout": timedelta(minutes=1),
                "operation": op_id,
                "method": op.method,
                "path": op.path,
                "scope": entry.scope,
                "shape": shape,
                "pickers": pickers,
                **extra,
            }
            out.append(type(name, (base,), attrs))
    return tuple(out)


NODES = build()
