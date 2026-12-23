# SPDX-License-Identifier: Apache-2.0
"""The Mist actions: a device's firmware upgrade, the claim of devices into the org's inventory, and their assignment
to a site and back. Each is reviewed to its own node only and is ambiguous (never retried once sent); the assignment's
two nodes fix `op`, so `delete`, `downgrade_to_jsi` and `upgrade_to_mist` have no node; claim codes are sensitive
wherever they're written; the any-endpoint nodes reach none of them."""

import uuid
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from dewpoint.engine.registry.catalog import validate_plugin_manifest
from dewpoint.engine.runtime.projection import REDACTED, preview
from dewpoint.engine.sensitive import marked_strings
from dewpoint.plugins.mist import PLUGIN, actions, api, oas, policy, reviews
from dewpoint.plugins.mist.nodes import MistOperation
from dewpoint.sdk import FatalError, Node, OptionsQuery, SideEffect, node_manifest
from dewpoint.sdk.fields import SENSITIVE
from tests.plugins.mist.fakes import ORG, SITE, FakeConnection, FakeHttp, FakeStep, Reply

DEVICE = "00000000-0000-0000-1000-5c5b350e0060"
INVENTORY = f"/api/v1/orgs/{ORG}/inventory"
UPGRADE = f"/api/v1/sites/{SITE}/devices/{DEVICE}/upgrade"
SITE_OK = {("GET", f"/api/v1/sites/{SITE}"): Reply(200, {"id": SITE, "org_id": ORG})}
CODES = ["6JG8E-PTFV2-A9Z2N", "DVH4V-SNMSZ-PDXBR"]
TYPES = {
    "mist.site_devices.upgrade": "upgradeDevice",
    "mist.org_inventory.claim": "addOrgInventory",
    "mist.org_inventory.assign": "updateOrgInventoryAssignment",
    "mist.org_inventory.unassign": "updateOrgInventoryAssignment",
}
UNRELEASED_OPS = ("delete", "downgrade_to_jsi", "upgrade_to_mist")
VALID: dict[str, dict[str, Any]] = {
    "mist.site_devices.upgrade": {"site_id": SITE, "device_id": DEVICE, "body": {"version": "0.14.29313"}},
    "mist.org_inventory.claim": {"body": CODES},
    "mist.org_inventory.assign": {"site_id": SITE, "macs": ["5c5b350e0001"]},
    "mist.org_inventory.unassign": {"macs": ["5c5b350e0001"]},
}


def node(type_: str) -> type[Node]:
    return next(n for n in PLUGIN.nodes if n.type == type_)


def config(type_: str) -> dict[str, Any]:
    return node_manifest(node(type_))["config_schema"]


async def run(type_: str, values: dict[str, Any], script: Any, attempt: int = 1) -> tuple[Any, FakeHttp]:
    http = FakeHttp(script)
    connection = FakeConnection(http)
    kind = node(type_)
    value = kind.Config.model_validate({"connection": str(connection.id), **values})
    out = await kind().run(FakeStep(connection, attempt=attempt), value)  # type: ignore[arg-type]
    return out.model_dump(mode="json"), http


class NoConnection(FakeStep):
    async def connection(self, connection_id: uuid.UUID) -> FakeConnection:
        raise AssertionError("a simulated step opened its connection")


async def simulate(type_: str, values: dict[str, Any]) -> Any:
    kind = node(type_)
    value = kind.Config.model_validate({"connection": str(uuid.uuid4()), **values})
    step = NoConnection(FakeConnection(FakeHttp({})))
    return (await kind().simulate(step, value)).model_dump(mode="json")  # type: ignore[arg-type]


# The reviews and the map


def test_each_action_is_allowed_to_its_own_nodes_only_and_is_ambiguous() -> None:
    entries = policy.load().entries
    found = {op: e for op, e in entries.items() if e.state == "allowed" and e.utility is None and not e.generic}
    assert {op: e.nodes for op, e in found.items()} == {
        "upgradeDevice": ("mist.site_devices.upgrade",),
        "addOrgInventory": ("mist.org_inventory.claim",),
        "updateOrgInventoryAssignment": ("mist.org_inventory.assign", "mist.org_inventory.unassign"),
    }
    assert set(found) == {a.operation for a in reviews.ACTIONS}
    for op_id, e in found.items():
        assert (e.side_effect, e.capability) == ("ambiguous", "mist.write"), op_id
        assert e.evidence and e.evidence not in reviews.EVIDENCE.values(), op_id  # its own, not its method's
    assert not set(found) & set(reviews.HELD)


def test_the_nodes_carry_the_maps_side_effect_and_capability() -> None:
    made = {n.type: n for n in PLUGIN.nodes if issubclass(n, actions.MistAction)}
    assert {t: n.operation for t, n in made.items()} == TYPES
    for n in made.values():
        assert (n.version, n.side_effect, n.capabilities) == (1, SideEffect.AMBIGUOUS, frozenset({"mist.write"}))
        assert n.credentials == ("mist",) and n.merge_with is None
    assert validate_plugin_manifest(PLUGIN.manifest()) == []


def test_the_actions_titles_and_groups() -> None:
    assert {t: (node(t).title, config(t)["x-group"]["title"]) for t in TYPES} == {
        "mist.site_devices.upgrade": ("Upgrade device", "Site devices"),
        "mist.org_inventory.claim": ("Claim org inventory", "Org inventory"),
        "mist.org_inventory.assign": ("Assign org inventory to a site", "Org inventory"),
        "mist.org_inventory.unassign": ("Unassign org inventory", "Org inventory"),
    }
    assert all("x-widget" not in config(t) for t in TYPES)


def test_the_other_upgrades_stay_held() -> None:
    entries = policy.load().entries
    for op_id, e in entries.items():
        if "upgrade" in e.path.split("/")[-1] and e.method != "GET" and op_id != "upgradeDevice":
            assert e.state != "allowed", op_id
    for op_id in ("upgradeSiteDevices", "upgradeOrgDevices", "upgradeDeviceBios", "upgradeDeviceFPGA", "upgradeSsr",
                  "upgradeOrgSsrs", "upgradeSiteMxEdges", "upgradeOrgMxEdges", "upgradeOrgJsiDevice"):  # fmt: skip
        assert entries[op_id].state == "held", op_id


def test_the_version_lists_are_curated_reads() -> None:
    entries = policy.load().entries
    assert entries["listSiteAvailableDeviceVersions"].nodes == ("mist.site_device_versions.list", "mist.api.read")
    assert entries["listOrgAvailableDeviceVersions"].nodes == ("mist.org_device_versions.list", "mist.api.read")
    for type_ in ("mist.site_device_versions.list", "mist.org_device_versions.list"):
        assert (node(type_).side_effect, node(type_).capabilities) == (SideEffect.NONE, frozenset({"mist.read"}))
        assert set(config(type_)["properties"]["query"]["properties"]) == {"type", "model"}


def test_the_assignment_reads_its_site_check_and_its_picker_but_never_merges() -> None:
    entries = policy.load().entries
    assert entries["updateOrgInventoryAssignment"].reads == ("getSiteInfo", "listOrgSites")
    assert entries["addOrgInventory"].reads == ()
    assert entries["upgradeDevice"].reads == ("getSiteInfo", "listOrgSites")


def test_an_action_review_of_a_read_or_a_curated_operation_fails_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    get = reviews.Action("getOrg", ("mist.org.act",), "x")
    monkeypatch.setattr(reviews, "ACTIONS", (*reviews.ACTIONS, get))
    with pytest.raises(reviews.ReviewError, match="duplicate"):
        reviews.make_map()
    read = reviews.Action("countOrgInventory", ("mist.org_inventory.count",), "x")
    monkeypatch.setattr(reviews, "ACTIONS", (*reviews.ACTIONS[:-1], read))
    with pytest.raises(reviews.ReviewError, match="countOrgInventory"):
        reviews.make_map()
    generic = reviews.Action("upgradeSiteDevices", ("mist.site_devices.upgrade_all", "mist.api.write"), "x")
    monkeypatch.setattr(reviews, "ACTIONS", (*reviews.ACTIONS[:-1], generic))
    with pytest.raises(reviews.ReviewError, match="upgradeSiteDevices"):
        reviews.make_map()


# Config schemas


def test_an_upgrade_needs_its_site_its_device_and_a_version() -> None:
    schema = config("mist.site_devices.upgrade")
    assert set(schema["required"]) == {"connection", "site_id", "device_id", "body"}
    assert schema["additionalProperties"] is False
    assert schema["$defs"]["device_upgrade"]["required"] == ["version"]
    assert set(schema["$defs"]["device_upgrade"]["properties"]) == {
        "reboot", "reboot_at", "snapshot", "start_time", "version"
    }  # fmt: skip
    assert node_manifest(node("mist.site_devices.upgrade"))["options"] == ["site_id"]
    assert schema["properties"]["site_id"]["x-list"]["title"] == "Org sites"
    kind = node("mist.site_devices.upgrade")
    for bad in ({"site_id": SITE, "device_id": DEVICE}, {"site_id": SITE, "device_id": DEVICE, "body": {}},
                {"site_id": SITE, "device_id": "upgrade", "body": {"version": "1"}}):  # fmt: skip
        with pytest.raises(ValidationError):
            kind.Config.model_validate({"connection": str(uuid.uuid4()), **bad})


def test_a_claim_takes_a_list_of_codes_each_one_sensitive() -> None:
    schema = config("mist.org_inventory.claim")
    assert set(schema["required"]) == {"connection", "body"} and set(schema["properties"]) == {"connection", "body"}
    assert schema["properties"]["body"] == {"title": "Claim codes", "$ref": "#/$defs/claim_codes"}
    codes = schema["$defs"]["claim_codes"]
    assert codes["type"] == "array" and codes["items"]["type"] == "string" and codes["items"][SENSITIVE] is True
    kind = node("mist.org_inventory.claim")
    for bad in ({}, {"body": "6JG8E-PTFV2-A9Z2N"}, {"body": [1]}, {"body": {"codes": CODES}}):
        with pytest.raises(ValidationError):
            kind.Config.model_validate({"connection": str(uuid.uuid4()), **bad})


def test_an_assignment_takes_its_own_fields_and_never_an_op() -> None:
    assign, unassign = config("mist.org_inventory.assign"), config("mist.org_inventory.unassign")
    assert set(assign["properties"]) == {"connection", "site_id", "macs", "serials", "no_reassign", "mist_configured"}
    assert set(assign["required"]) == {"connection", "site_id"}
    assert set(unassign["properties"]) == {"connection", "macs", "serials"}
    assert set(unassign["required"]) == {"connection"}
    assert assign["additionalProperties"] is False and unassign["additionalProperties"] is False
    assert node_manifest(node("mist.org_inventory.assign"))["options"] == ["site_id"]
    assert assign["properties"]["site_id"]["x-list"] == {"plugin": "Mist", "title": "Org sites", "noun": "sites"}
    assert "options" not in node_manifest(node("mist.org_inventory.unassign"))
    titles = {name: p["title"] for name, p in assign["properties"].items()}
    assert titles == {"connection": "Connection", "site_id": "Site ID", "macs": "MACs", "serials": "Serials",
                      "no_reassign": "No reassign", "mist_configured": "Mist configured"}  # fmt: skip


@pytest.mark.parametrize("type_", ["mist.org_inventory.assign", "mist.org_inventory.unassign"])
@pytest.mark.parametrize("op", ["assign", "unassign", *UNRELEASED_OPS])
def test_no_config_can_name_an_op(type_: str, op: str) -> None:
    kind = node(type_)
    for extra in ({"op": op}, {"body": {"op": op, "macs": ["5c5b350e0001"]}}):
        with pytest.raises(ValidationError):
            kind.Config.model_validate({"connection": str(uuid.uuid4()), **VALID[type_], **extra})


def test_an_assignment_refuses_a_site_that_isnt_an_id_and_an_unassignment_any_site() -> None:
    kind = node("mist.org_inventory.assign")
    for bad in ({"macs": ["5c5b350e0001"]}, {"site_id": "lab", "macs": ["5c5b350e0001"]},
                {"site_id": SITE, "macs": "5c5b350e0001"}, {"site_id": SITE, "macs": [1]}):  # fmt: skip
        with pytest.raises(ValidationError):
            kind.Config.model_validate({"connection": str(uuid.uuid4()), **bad})
    with pytest.raises(ValidationError):
        node("mist.org_inventory.unassign").Config.model_validate(
            {"connection": str(uuid.uuid4()), "site_id": SITE, "macs": ["5c5b350e0001"]}
        )


# What each node sends


async def test_an_upgrade_checks_its_site_then_posts_its_body() -> None:
    out, http = await run(
        "mist.site_devices.upgrade",
        {"site_id": SITE, "device_id": DEVICE, "body": {"version": "0.14.29313", "reboot": True}},
        {**SITE_OK, ("POST", UPGRADE): Reply(200, {"status": "inprogress", "timestamp": 1428949501})},
    )
    assert out == {"status": "inprogress", "timestamp": 1428949501}
    assert [(s.method, s.url, s.probe) for s in http.sent] == [
        ("GET", f"/api/v1/sites/{SITE}", True), ("POST", UPGRADE, False)
    ]  # fmt: skip
    assert http.sent[1].json == {"version": "0.14.29313", "reboot": True}


async def test_an_upgrade_of_another_orgs_site_sends_nothing_more() -> None:
    with pytest.raises(FatalError) as e:
        await run("mist.site_devices.upgrade", VALID["mist.site_devices.upgrade"],
                  {("GET", f"/api/v1/sites/{SITE}"): Reply(200, {"org_id": "x"})})  # fmt: skip
    assert e.value.code == "mist.site_outside_org"


async def test_an_upgrades_answer_may_leave_fields_out() -> None:
    """Its answer was never seen from a live org: a field Mist leaves out can't fail a step whose request was sent."""
    out, _ = await run("mist.site_devices.upgrade", VALID["mist.site_devices.upgrade"],
                       {**SITE_OK, ("POST", UPGRADE): Reply(200, {"status": "scheduled"})})  # fmt: skip
    assert out == {"status": "scheduled"}
    for type_ in TYPES:
        schema = node_manifest(node(type_))["output_schema"]
        assert list(Draft202012Validator(schema).iter_errors({})) == [], type_


async def test_a_claim_posts_the_bare_list_of_codes() -> None:
    answer = {"added": [CODES[0]], "duplicated": [CODES[1]], "error": [], "inventory_added": [], "reason": []}
    out, http = await run("mist.org_inventory.claim", {"body": CODES}, {("POST", INVENTORY): Reply(200, answer)})
    assert out == answer
    assert [(s.method, s.url, s.json) for s in http.sent] == [("POST", INVENTORY, CODES)]


async def test_an_assign_checks_the_site_then_puts_exactly_its_body() -> None:
    answer = {"error": [], "op": "assign", "reason": [], "success": ["5c5b350e0001"]}
    out, http = await run(
        "mist.org_inventory.assign",
        {"site_id": SITE, "macs": ["5c5b350e0001"], "serials": ["FXLH2015150025"], "no_reassign": True,
         "mist_configured": False},
        {**SITE_OK, ("PUT", INVENTORY): Reply(200, answer)},
    )  # fmt: skip
    assert out == answer
    assert [(s.method, s.url, s.probe) for s in http.sent] == [
        ("GET", f"/api/v1/sites/{SITE}", True), ("PUT", INVENTORY, False)
    ]  # fmt: skip
    assert http.sent[1].json == {
        "op": "assign", "site_id": SITE, "macs": ["5c5b350e0001"], "serials": ["FXLH2015150025"], "no_reassign": True,
        "mist_configured": False,
    }  # fmt: skip


async def test_an_assign_sends_only_what_is_set_and_never_reads_the_inventory() -> None:
    _, http = await run("mist.org_inventory.assign", VALID["mist.org_inventory.assign"],
                        {**SITE_OK, ("PUT", INVENTORY): Reply(200, {"op": "assign"})})  # fmt: skip
    assert http.sent[-1].json == {"op": "assign", "site_id": SITE, "macs": ["5c5b350e0001"]}
    assert ("GET", INVENTORY) not in {(s.method, s.url) for s in http.sent}


async def test_an_assign_to_another_orgs_site_sends_nothing_more() -> None:
    with pytest.raises(FatalError) as e:
        await run("mist.org_inventory.assign", VALID["mist.org_inventory.assign"],
                  {("GET", f"/api/v1/sites/{SITE}"): Reply(200, {"org_id": "x"})})  # fmt: skip
    assert e.value.code == "mist.site_outside_org"


async def test_an_unassign_puts_its_op_and_its_devices_alone() -> None:
    answer = {"error": [], "op": "unassign", "reason": [], "success": ["FXLH2015150025"]}
    out, http = await run("mist.org_inventory.unassign", {"serials": ["FXLH2015150025"]},
                          {("PUT", INVENTORY): Reply(200, answer)})  # fmt: skip
    assert out == answer
    assert [(s.method, s.url, s.json) for s in http.sent] == [
        ("PUT", INVENTORY, {"op": "unassign", "serials": ["FXLH2015150025"]})
    ]


@pytest.mark.parametrize(
    ("type_", "values"),
    [
        ("mist.org_inventory.assign", {"site_id": SITE}),
        ("mist.org_inventory.assign", {"site_id": SITE, "macs": [], "serials": []}),
        ("mist.org_inventory.unassign", {}),
        ("mist.org_inventory.unassign", {"macs": []}),
    ],
)
async def test_an_assignment_naming_no_device_sends_nothing(type_: str, values: dict[str, Any]) -> None:
    http = FakeHttp({})
    connection = FakeConnection(http)
    value = node(type_).Config.model_validate({"connection": str(connection.id), **values})
    with pytest.raises(FatalError) as e:
        await node(type_)().run(FakeStep(connection), value)  # type: ignore[arg-type]
    assert e.value.code == "mist.no_devices" and http.sent == []
    with pytest.raises(FatalError) as e:
        await simulate(type_, values)
    assert e.value.code == "mist.no_devices"


async def test_a_config_built_past_its_schema_still_sends_its_nodes_op_and_fields_only() -> None:
    """A config the schema would refuse (never validated here) can't reach another op: the body is built from the
    node's own fields."""
    http = FakeHttp({("PUT", INVENTORY): Reply(200, {"op": "unassign"})})
    connection = FakeConnection(http)
    kind = node("mist.org_inventory.unassign")
    raw = {"connection": str(connection.id), "op": "delete", "macs": ["5c5b350e0001"], "site_id": SITE,
           "body": {"op": "delete"}}  # fmt: skip
    await kind().run(FakeStep(connection), kind.Config.model_construct(raw))  # type: ignore[arg-type]
    assert [s.json for s in http.sent] == [{"op": "unassign", "macs": ["5c5b350e0001"]}]


@pytest.mark.parametrize("type_", list(TYPES))
async def test_an_action_the_map_no_longer_allows_sends_nothing(type_: str, monkeypatch: pytest.MonkeyPatch) -> None:
    found = policy.load()
    op_id = TYPES[type_]
    held = policy.Entry(found.entries[op_id].method, found.entries[op_id].path, "held", reason="held for the test")
    changed = policy.PolicyMap(found.oas_sha256, {**found.entries, op_id: held})
    monkeypatch.setattr(policy, "load", lambda: changed)
    http = FakeHttp({})
    connection = FakeConnection(http)
    value = node(type_).Config.model_validate({"connection": str(connection.id), **VALID[type_]})
    with pytest.raises(FatalError) as e:
        await node(type_)().run(FakeStep(connection), value)  # type: ignore[arg-type]
    assert e.value.code == "mist.operation_unavailable" and http.sent == []


async def test_an_assign_whose_site_check_the_map_no_longer_lists_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses  # noqa: PLC0415

    found = policy.load()
    entry = dataclasses.replace(found.entries["updateOrgInventoryAssignment"], reads=("listOrgSites",))
    changed = policy.PolicyMap(found.oas_sha256, {**found.entries, "updateOrgInventoryAssignment": entry})
    monkeypatch.setattr(policy, "load", lambda: changed)
    http = FakeHttp({})
    connection = FakeConnection(http)
    kind = node("mist.org_inventory.assign")
    value = kind.Config.model_validate({"connection": str(connection.id), **VALID["mist.org_inventory.assign"]})
    with pytest.raises(FatalError) as e:
        await kind().run(FakeStep(connection), value)  # type: ignore[arg-type]
    assert e.value.code == "mist.operation_unavailable" and http.sent == []


async def test_the_assigns_site_picker_lists_the_orgs_sites() -> None:
    http = FakeHttp({("GET", f"/api/v1/orgs/{ORG}/sites"): Reply(200, [{"id": SITE, "name": "lab"}])})
    connection = FakeConnection(http)
    found = await node("mist.org_inventory.assign")().options(
        FakeStep(connection),  # type: ignore[arg-type]
        "site_id",
        OptionsQuery("", connection.id),
    )
    assert [(o.value, o.label) for o in found] == [(SITE, "lab")]


# Claim codes are secrets


def test_a_run_views_preview_of_a_claims_config_redacts_every_code() -> None:
    schema = config("mist.org_inventory.claim")
    value = {"connection": str(uuid.uuid4()), "body": list(CODES)}
    shown = preview(value, schema)
    assert shown["body"] == [REDACTED, REDACTED] and shown["connection"] == value["connection"]
    assert not any(code in str(shown) for code in CODES)
    assert marked_strings(value, schema) == sorted(CODES)  # the run's secret index takes each


def test_a_claims_answer_redacts_the_codes_it_repeats() -> None:
    schema = node_manifest(node("mist.org_inventory.claim"))["output_schema"]
    answer = {
        "added": [CODES[0]], "duplicated": [CODES[1]], "error": ["PO1025335ohoh"], "reason": ["not found"],
        "inventory_added": [{"mac": "5c5b35000018", "magic": "6JG8EPTFV2A9Z2N", "model": "AP41", "serial": "S1",
                             "type": "ap"}],
    }  # fmt: skip
    shown = preview(answer, schema)
    assert (shown["added"], shown["duplicated"], shown["error"]) == ([REDACTED], [REDACTED], [REDACTED])
    assert shown["inventory_added"][0] == {"mac": "5c5b35000018", "magic": REDACTED, "model": "AP41", "serial": "S1",
                                           "type": "ap"}  # fmt: skip
    assert shown["reason"] == ["not found"]


# Simulation


@pytest.mark.parametrize("type_", list(TYPES))
async def test_every_action_simulates_a_value_its_output_schema_accepts(type_: str) -> None:
    out = await simulate(type_, VALID[type_])
    assert isinstance(out, dict) and out
    assert list(Draft202012Validator(node_manifest(node(type_))["output_schema"]).iter_errors(out)) == []


async def test_a_simulated_assignment_answers_its_own_op() -> None:
    assert (await simulate("mist.org_inventory.assign", VALID["mist.org_inventory.assign"]))["op"] == "assign"
    assert (await simulate("mist.org_inventory.unassign", VALID["mist.org_inventory.unassign"]))["op"] == "unassign"


# The any-endpoint nodes


def test_the_generic_nodes_list_no_action() -> None:
    reached = {r.operation for n in ("mist.api.read", "mist.api.write") for r in api.routes(n)}
    assert not reached & set(TYPES.values())
    for op_id in TYPES.values():
        assert policy.load().allowed(op_id, "mist.api.write") is None
    writes = {(r.method, "/".join(r.segments)) for r in api.routes("mist.api.write")}
    assert not {m for m, path in writes if path == "/api/v1/orgs/{org_id}/inventory"}
    assert not {path for _, path in writes if path.split("/")[-1].startswith("upgrade")}
    reads = {r.operation for r in api.routes("mist.api.read")}
    assert {"listSiteAvailableDeviceVersions", "listOrgAvailableDeviceVersions", "getOrgInventory"} <= reads


@pytest.mark.parametrize(
    "raw",
    [
        {"method": "PUT", "path": INVENTORY, "body": {"op": "delete", "macs": ["5c5b350e0001"]}},
        {"method": "PUT", "path": INVENTORY, "body": {"op": "assign", "site_id": SITE, "macs": ["5c5b350e0001"]}},
        {"method": "PUT", "path": INVENTORY, "body": {"op": "upgrade_to_mist", "macs": ["5c5b350e0001"]}},
        {"method": "PUT", "path": INVENTORY, "body": {"op": "downgrade_to_jsi", "macs": ["5c5b350e0001"]}},
        {"method": "POST", "path": INVENTORY, "body": CODES},
        {"method": "DELETE", "path": INVENTORY},
        {"method": "POST", "path": UPGRADE, "body": {"version": "1"}},
        {"method": "POST", "path": f"/api/v1/sites/{SITE}/devices/upgrade", "body": {"version": "1"}},
        {"method": "POST", "path": f"/api/v1/orgs/{ORG}/devices/upgrade", "body": {"version": "1"}},
        {"method": "POST", "path": f"/api/v1/sites/{SITE}/devices/{DEVICE}/upgrade_bios", "body": {}},
        {"method": "POST", "path": f"/api/v1/sites/{SITE}/ssr/{DEVICE}/upgrade", "body": {}},
    ],
)
async def test_the_generic_write_refuses_every_action_and_unreleased_route(raw: dict[str, Any]) -> None:
    kind = node("mist.api.write")
    with pytest.raises(ValidationError):
        kind.Config.model_validate({"connection": str(uuid.uuid4()), **raw})
    http = FakeHttp({})
    connection = FakeConnection(http)
    with pytest.raises(FatalError) as e:
        await kind().run(FakeStep(connection), kind.Config.model_construct({"connection": str(connection.id), **raw}))  # type: ignore[arg-type]
    assert e.value.code == "mist.operation_unavailable" and http.sent == []


def test_no_node_but_the_two_reaches_the_inventorys_put() -> None:
    doc = oas.document()
    declared = oas.resolve(doc, doc["components"]["schemas"]["inventory_update_operation"])["enum"]
    assert set(declared) == {"assign", "unassign", *UNRELEASED_OPS}  # a new op in the description needs a review
    reaching = [n for n in PLUGIN.nodes if issubclass(n, MistOperation) and n.method == "PUT"
                and n.path == "/api/v1/orgs/{org_id}/inventory"]  # fmt: skip
    assert {n.type: n.op for n in reaching} == {  # type: ignore[attr-defined]
        "mist.org_inventory.assign": "assign", "mist.org_inventory.unassign": "unassign"
    }  # fmt: skip
