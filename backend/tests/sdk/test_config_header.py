# SPDX-License-Identifier: Apache-2.0
"""SDK 0.9.0: a connection type's credentials as one header whose name the connection's config holds and whose value
its secret holds (`ConfigHeaderAuth`), both optional together. The SDK and the catalog check the declaration as data;
the runtime reads the name from the stored config and refuses one that isn't a header name or is the client's own."""

from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from dewpoint.apps.worker.network import METHOD_OVERRIDES
from dewpoint.core.connections.declared import DeclaredType, InvalidValueError
from dewpoint.core.egress.http import RESERVED_HEADERS
from dewpoint.engine.registry.catalog import validate_plugin_manifest
from dewpoint.sdk import REFUSED_HEADERS, ConfigHeaderAuth, ConnectionType, ManifestError, Plugin, UrlField
from dewpoint.sdk.version import SDK_VERSION


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    header: str | None = None


class Secret(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: SecretStr = Field(SecretStr(""))


KIND = ConnectionType("demo", "Demo API", Config, Secret, auth=ConfigHeaderAuth("header", "value"),
                      host=UrlField("url"))  # fmt: skip


def plugin(*kinds: ConnectionType) -> Plugin:
    return Plugin("demo", "1.0.0", (), connection_types=kinds)


def declared() -> DeclaredType:
    return DeclaredType.from_manifest("demo", KIND.manifest())


def test_the_sdk_is_0_9_0() -> None:
    assert SDK_VERSION == "0.9.0"


def test_a_config_header_is_data() -> None:
    assert KIND.manifest()["auth"] == {"kind": "config_header", "header": "header", "secret": "value"}
    assert validate_plugin_manifest(plugin(KIND).manifest()) == []


def test_the_refused_names_are_the_clients_own_and_the_method_overrides() -> None:
    """The SDK can't import the client: its list is the client's reserved headers and the headers a read-only request
    never carries, exactly."""
    assert REFUSED_HEADERS == RESERVED_HEADERS | METHOD_OVERRIDES


@pytest.mark.parametrize(
    ("name", "value"),
    [("Authorization", "Bearer abc.def-123"), ("X-API-Key", "k" * 40), ("x-custom_token.v2", "a b c")],
)
def test_the_runtime_sends_the_named_header_with_the_secret_whole(name: str, value: str) -> None:
    assert declared().credentials({"value": value}, {"url": "https://a.test", "header": name}) == {name: value}
    assert declared().body_credentials({"value": value}) == {}


@pytest.mark.parametrize("config", [{}, {"header": None}, {"header": ""}])
@pytest.mark.parametrize("secret", [{}, {"value": ""}])
def test_a_connection_that_sets_neither_sends_no_credentials(config: dict[str, Any], secret: dict[str, Any]) -> None:
    assert declared().credentials(secret, {"url": "https://a.test", **config}) == {}


@pytest.mark.parametrize(
    ("config", "secret"),
    [
        ({"header": "Authorization"}, {}),  # a name without its value: never sent unauthenticated
        ({"header": "Authorization"}, {"value": ""}),
        ({}, {"value": "Bearer abc"}),  # a value without its name
        ({"header": None}, {"value": "Bearer abc"}),
        ({"header": "Host"}, {"value": "evil.example.com"}),
        ({"header": "content-LENGTH"}, {"value": "0"}),
        ({"header": "Transfer-Encoding"}, {"value": "chunked"}),
        ({"header": "X-HTTP-Method-Override"}, {"value": "DELETE"}),  # would turn a read into a write
        ({"header": "X-Method-Override"}, {"value": "DELETE"}),
        ({"header": "X Key"}, {"value": "abc"}),
        ({"header": "X-Key:"}, {"value": "abc"}),
        ({"header": "X-Key\r\nHost"}, {"value": "abc"}),
        ({"header": 7}, {"value": "abc"}),
        ({"header": "X-Key"}, {"value": "abc\r\nHost: evil"}),
        ({"header": "X-Key"}, {"value": "abc\ndef"}),
        ({"header": "X-Key"}, {"value": "abc\0"}),
        ({"header": "X-Key"}, {"value": 7}),
    ],
)
def test_half_a_header_or_one_of_the_clients_own_makes_the_connection_unusable(
    config: dict[str, Any], secret: dict[str, Any]
) -> None:
    with pytest.raises(InvalidValueError) as raised:
        declared().credentials(secret, {"url": "https://a.test", **config})
    assert raised.value.fields == ["header"] and "abc" not in str(raised.value)  # the field's name, never a value


def test_a_fixed_header_still_reads_no_config() -> None:
    fixed = {**KIND.manifest(), "auth": {"kind": "header", "header": "X-Key", "template": "{value}"}}
    kind = DeclaredType.from_manifest("demo", fixed)
    assert kind.credentials({"value": "abc"}) == {"X-Key": "abc"}
    assert kind.credentials({"value": "abc"}, {"header": "Other"}) == {"X-Key": "abc"}


@pytest.mark.parametrize(
    ("auth", "problem"),
    [
        (ConfigHeaderAuth("nope", "value"), "auth header field 'nope' isn't a config field"),
        (ConfigHeaderAuth("header", "nope"), "auth secret field 'nope' isn't a secret field"),
        (ConfigHeaderAuth("value", "header"), "auth header field 'value' isn't a config field"),
    ],
)
def test_the_sdk_checks_a_config_header(auth: ConfigHeaderAuth, problem: str) -> None:
    kind = ConnectionType("demo", "D", Config, Secret, auth=auth, host=UrlField("url"))
    with pytest.raises(ManifestError) as raised:
        plugin(kind).manifest()
    assert any(problem in p for p in raised.value.problems), raised.value.problems


def _kind(change: Any) -> dict[str, Any]:
    m = plugin(KIND).manifest()
    change(m["connection_types"][0])
    return m


@pytest.mark.parametrize(
    ("manifest", "problem"),
    [
        (_kind(lambda t: t["auth"].update(header="nope")), "isn't a config field"),
        (_kind(lambda t: t["auth"].update(secret="nope")), "isn't a secret field"),
        (_kind(lambda t: t["auth"].update(extra=1)), "auth must be {kind: config_header"),
        (_kind(lambda t: t["auth"].pop("secret")), "auth must be {kind: config_header"),
        (_kind(lambda t: t["auth"].update(header=["header"])), "isn't a config field"),
    ],
)
def test_the_catalog_checks_a_received_config_header(manifest: dict[str, Any], problem: str) -> None:
    problems = validate_plugin_manifest(manifest)
    assert any(problem in p for p in problems), problems


def test_an_auth_kind_the_runtime_doesnt_know_is_still_unusable() -> None:
    unknown = DeclaredType.from_manifest("demo", {**KIND.manifest(), "auth": {"kind": "query", "name": "key"}})
    with pytest.raises(InvalidValueError):
        unknown.credentials({"value": "abc"}, {"header": "X-Key"})
