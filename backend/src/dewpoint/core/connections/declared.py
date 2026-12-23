# SPDX-License-Identifier: Apache-2.0
"""Connection types as synced manifests declare them (plugins-3 D11). The API never runs plugin code: it validates a
connection's config and secret against the declared JSON Schemas, lists the types and computes each quota scope from
this data alone; the worker computes base URLs, credentials and scope keys with the same functions from its own
plugins' manifests, so the two always agree."""

import hashlib
import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dewpoint.core.egress.smtp import SmtpTarget
from dewpoint.core.models.plugins import PluginManifest
from dewpoint.core.ratelimit.buckets import Scope
from dewpoint.sdk.connections import HEADER_RE, REFUSED_HEADERS, fill

_FORMATS = FormatChecker(formats=())


@_FORMATS.checks("uuid", raises=ValueError)
def _canonical_uuid(value: object) -> bool:
    """Only the canonical form: a scope key and a lookup made from it must match whoever wrote the value."""
    return not isinstance(value, str) or str(uuid.UUID(value)) == value


class InvalidValueError(ValueError):
    """A config or secret the type's schema refuses. It names fields, never values."""

    def __init__(self, fields: list[str]) -> None:
        super().__init__(f"invalid fields: {', '.join(fields)}")
        self.fields = fields


def _fields(schema: Mapping[str, Any], value: Any) -> list[str]:
    props = schema.get("properties", {})
    found: set[str] = set()
    for error in Draft202012Validator(schema, format_checker=_FORMATS).iter_errors(value):
        if error.path:
            found.add(str(error.path[0]))
        elif error.validator == "required" and isinstance(error.instance, dict):
            found.update(str(r) for r in error.validator_value if r not in error.instance)
        elif error.validator == "additionalProperties" and isinstance(error.instance, dict):
            found.update(str(k) for k in error.instance if k not in props)
        else:
            found.add("")
    return sorted(found)


def declaration_hash(m: Mapping[str, Any]) -> str:
    """The identity of a type's declaration: a worker serves a call through a connection only when its own declaration
    of the type is the synced one (the 3a-2 review's finding 8)."""
    return hashlib.sha256(json.dumps(m, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class DeclaredType:
    plugin: str
    key: str
    label: str
    config_schema: Mapping[str, Any]
    secret_schema: Mapping[str, Any]
    auth: Mapping[str, Any] | None
    host: Mapping[str, Any] | None
    rate_scopes: tuple[Mapping[str, Any], ...]
    verify: bool
    hash: str = ""
    stream: Mapping[str, Any] | None = None  # its websocket (plugins-3 D26): a host map, a path, its own scopes
    smtp: Mapping[str, Any] | None = None  # its mail server (D20): the config and secret fields naming it

    @classmethod
    def from_manifest(cls, plugin: str, m: Mapping[str, Any]) -> "DeclaredType":
        return cls(
            plugin=plugin,
            key=m["key"],
            label=m["label"],
            config_schema=m["config_schema"],
            secret_schema=m["secret_schema"],
            auth=m.get("auth"),
            host=m.get("host"),
            rate_scopes=tuple(m.get("rate_scopes", ())),
            verify=bool(m.get("verify")),
            hash=declaration_hash(m),
            stream=m.get("stream"),
            smtp=m.get("smtp"),
        )

    def _checked(self, schema: Mapping[str, Any], value: Any) -> dict[str, Any]:
        fields = _fields(schema, value)
        if fields:
            raise InvalidValueError(fields)
        return dict(value)

    def config(self, value: Any) -> dict[str, Any]:
        """The config as written, once the schema accepts it."""
        return self._checked(self.config_schema, value)

    def secret(self, value: Any) -> dict[str, Any]:
        """The secret as written, once the schema accepts it, a secret URL matches its type's pattern whole, and each
        scope's `secret_pattern` finds its part (plugins-3 D4, D9)."""
        found = self._checked(self.secret_schema, value)
        if self.exact:  # https whatever the pattern admits: its text can't prove what it matches (3c-1 review, 1)
            url = str(found.get(self.host["field"]))  # type: ignore[index]
            if not url.startswith("https://") or not re.fullmatch(self.host["pattern"], url):  # type: ignore[index]
                raise InvalidValueError([self.host["field"]])  # type: ignore[index]
        for s in (*self.rate_scopes, *(self.stream["rate_scopes"] if self.stream else ())):
            if s.get("secret_pattern") is not None:
                _part(s, str(found.get(s["secret"])))
        return found

    @property
    def exact(self) -> bool:
        """Whether the base URL is a secret field's: requests then go to that URL exactly (`SecretUrl`)."""
        return self.host is not None and self.host.get("kind") == "secret_url"

    def base_url(self, config: Mapping[str, Any], secret: Mapping[str, Any] | None = None) -> str | None:
        if self.host is None:
            return None
        if self.exact:  # read from the secret, once `secret()` accepted it
            found = (secret or {}).get(self.host["field"])
            return found if isinstance(found, str) and found.startswith("https://") else None
        value = config.get(self.host["field"])
        if self.host["kind"] == "map":
            host = self.host["hosts"].get(value) if isinstance(value, str) else None
            return f"https://{host}" if host else None
        return value if isinstance(value, str) else None

    def smtp_target(self, config: Mapping[str, Any], secret: Mapping[str, Any]) -> SmtpTarget | None:
        """The type's mail server, as the stored config and secret name it (plugins-3 D20), or None for a type without
        one. EHLO names the sender's domain. An empty username or password is none; the values are checked where
        they're used (`core.egress.smtp`), so a wrong one sends nothing."""
        if self.smtp is None:
            return None
        s = self.smtp
        host: Any = config.get(s["host"])  # each value is checked where it's used: any of another kind sends nothing
        port: Any = config.get(s["port"])
        security: Any = config.get(s["security"])
        sender: Any = config.get(s["sender"])
        domain = sender.rsplit("@", 1)[-1].lower() if isinstance(sender, str) else ""
        username = config.get(s["username"]) if s["username"] else None
        password = secret.get(s["password"]) if s["password"] else None
        return SmtpTarget(
            host=host, port=port, security=security, sender=sender, username=username or None,
            password=password or None, ehlo_name=domain,
        )  # fmt: skip

    def credentials(self, secret: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> dict[str, str]:
        """The header the runtime sends (plugins-3 D4); the plugin never sees it. A `config_header`'s name is read
        from `config`."""
        self._known_auth()
        if self.auth is not None and self.auth.get("kind") == "config_header":
            return self._config_header(secret, config or {})
        if self.auth is None or self.auth.get("kind") != "header":
            return {}
        try:
            return {self.auth["header"]: fill(self.auth["template"], secret)}
        except (KeyError, ValueError):
            raise InvalidValueError(["auth"]) from None

    def _config_header(self, secret: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, str]:
        """The header a connection names in its config, with its secret's value whole; none when the connection sets
        neither. Only one of the two, a name that isn't a header name or is one of the client's own, or a value that
        isn't one line, makes the connection unusable: it never sends without credentials it was given, nor a header
        that changes what the request is."""
        assert self.auth is not None  # noqa: S101 - the caller read its kind
        name, value = config.get(self.auth["header"]), secret.get(self.auth["secret"])
        if name in (None, "") and value in (None, ""):
            return {}
        if (
            not isinstance(name, str)
            or not isinstance(value, str)
            or not value
            or not HEADER_RE.fullmatch(name)
            or name.lower() in REFUSED_HEADERS
            or any(c in value for c in "\r\n\0")
        ):
            raise InvalidValueError([self.auth["header"]])
        return {name: value}

    def body_credentials(self, secret: Mapping[str, Any]) -> dict[str, str]:
        """The JSON body field the runtime puts into every request (D4's `body_field`); the plugin never sees it."""
        self._known_auth()
        if self.auth is None or self.auth.get("kind") != "body_field":
            return {}
        value = secret.get(self.auth["secret"])
        if not isinstance(value, str) or not value:
            raise InvalidValueError([self.auth["secret"]])
        return {self.auth["field"]: value}

    def _known_auth(self) -> None:
        """An auth kind the runtime doesn't know makes the type unusable, never sent without its credentials."""
        if self.auth is not None and self.auth.get("kind") not in ("header", "body_field", "config_header"):
            raise InvalidValueError(["auth"])

    def scopes(self, config: Mapping[str, Any], secret: Mapping[str, Any], mac: Callable[[str], str]) -> list[Scope]:
        """Each quota scope a request charges (plugins-3 D9): its kind, the named config values, then a MAC of the
        named secret field under the tenant's scope key, never the secret itself."""
        return _scopes(self.rate_scopes, config, secret, mac)

    def stream_url(self, config: Mapping[str, Any]) -> str | None:
        """The type's stream (plugins-3 D26): `wss://`, the host the config field's value maps to, the declared path;
        None for a type without one."""
        if self.stream is None:
            return None
        value = config.get(self.stream["field"])
        host = self.stream["hosts"].get(value) if isinstance(value, str) else None
        return f"wss://{host}{self.stream['path']}" if host else None

    def stream_scopes(
        self, config: Mapping[str, Any], secret: Mapping[str, Any], mac: Callable[[str], str]
    ) -> list[Scope]:
        """Each quota scope opening a stream charges, keyed as `scopes` keys a request's."""
        return _scopes(tuple(self.stream["rate_scopes"]) if self.stream else (), config, secret, mac)

    def listing(self) -> dict[str, object]:
        """What `GET /connection-types` shows; a host map on `cloud` is shown as `clouds`, as the web app reads it."""
        out: dict[str, object] = {
            "key": self.key,
            "label": self.label,
            "config_schema": self.config_schema,
            "secret_fields": list(self.secret_schema.get("properties", {})),
            "secret_schema": self.secret_schema,  # what a form asks for: names, titles and limits, never a value
        }
        if self.host is not None and self.host["kind"] == "map" and self.host["field"] == "cloud":
            out["clouds"] = dict(self.host["hosts"])
        return out


def _part(scope: Mapping[str, Any], value: str) -> str:
    """The part of a secret a scope is keyed by: its `secret_pattern`'s group, which must take part in the match and
    not be empty, so one provider scope is never keyed by nothing (3c-1 review, finding 2)."""
    found = re.search(scope["secret_pattern"], value)
    part = found.group(1) if found is not None else None
    if not part:
        raise InvalidValueError([scope["secret"]])
    return part


def _scopes(
    declared: tuple[Mapping[str, Any], ...],
    config: Mapping[str, Any],
    secret: Mapping[str, Any],
    mac: Callable[[str], str],
) -> list[Scope]:
    out: list[Scope] = []
    for s in declared:
        parts = [s["kind"], *(str(config[name]) for name in s["config"])]
        if s["secret"] is not None:
            value = str(secret[s["secret"]])
            if s.get("secret_pattern") is not None:  # keyed by its part only (a Chat space), `secret()` checked it
                value = _part(s, value)
            parts.append(mac(value))
        out.append(Scope(":".join(parts), float(s["capacity"]), float(s["refill_per_s"])))
    return out


async def declared_types(s: AsyncSession) -> dict[str, DeclaredType]:
    """Every connection type the synced manifests declare, by key. A type no plugin declares any more is unknown."""
    # Only the declarations, never the whole manifest (every node's schemas): the review's finding 13.
    declared = PluginManifest.manifest["connection_types"]
    rows = await s.execute(select(PluginManifest.name, declared).order_by(PluginManifest.name))
    out: dict[str, DeclaredType] = {}
    for name, kinds in rows.all():
        for m in kinds if isinstance(kinds, list) else []:
            out[m["key"]] = DeclaredType.from_manifest(name, m)
    return out
