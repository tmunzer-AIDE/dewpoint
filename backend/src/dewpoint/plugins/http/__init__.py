# SPDX-License-Identifier: Apache-2.0
"""A generic HTTP API: a read and a write of JSON, with a query, headers and the answer's body.

The connection names a base URL (`https://`, a lowercase host name or IPv4 address, an optional port and path; plain
`http://` reaches only an address on the egress allowlist, as for every connection type) and, optionally, one
authentication header: its name in the config, its whole value in the secret (`Authorization` and `Bearer <token>`,
or `X-API-Key` and the key). The runtime sends that header: the plugin never holds its value. A connection that sets
neither sends no credentials. Nothing is requested to verify a connection: no request proves an unknown API took the
credentials. One quota scope a base URL, bursts of 5, then 1 a second: an API's own limits aren't known.

Two nodes, because a node type's side effect is fixed: `http.get` reads (side effect none: it may be retried), and
`http.request` sends a POST, PUT, PATCH or DELETE with an optional JSON body of at most 1 MiB (ambiguous: once it may
have arrived it is never retried). A step's `path` is added to the base URL's path and can't leave it: it starts with
`/`, has no query, fragment or backslash, and no empty, `.` or `..` segment, encoded or not. `query` values are text,
numbers and booleans, or lists of them sent as repeated keys. `headers` are the workflow's, in the clear: none of the
client's own (`REFUSED_HEADERS`), nor the connection's authentication header.

The output is the status, the content type and the body: the parsed JSON when the answer says it's JSON and it parses,
else its text, null when empty. A 2xx whose body is over 1 MiB fails the step. A 4xx fails with a code that names the
status, and never quotes the answer's body, which could hold anything. A read retries a 408, 425, 5xx or a lost
answer; a write then ends `outcome_unknown`. No redirect is followed: it could lead outside the base URL's path."""

import codecs
import json
import math
import re
import uuid
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, field_validator

from dewpoint.sdk import (
    REFUSED_HEADERS,
    ConfigHeaderAuth,
    ConnectionType,
    FatalError,
    HttpResponse,
    Node,
    OutcomeUnknownError,
    Plugin,
    RateScope,
    RetryableError,
    RetryDefaults,
    SideEffect,
    StepContext,
    UrlField,
    connection_field,
)

MIB = 1 << 20
BODY_MAX = MIB  # bytes of a request's JSON body as sent
ANSWER_MAX = MIB  # bytes of an answer's body a step keeps
QUERY_MAX, HEADERS_MAX, LIST_MAX = 100, 50, 100
HOST = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?){0,126}"
PORT = r"(6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3})"
SEGMENT = r"[A-Za-z0-9._~!$&'()*+,;=:@-]+"
# A segment that is `.` or `..` once its path parameters (`;…`) are dropped, or that is only parameters: a server
# that drops them would resolve it above the base URL.
DOTTED = r"/(\.{1,2}(;[^/]*)?|;[^/]*)(/|$)"
# The base URL as the API checks it, the manifest's JSON Schema: no user, query or fragment, no percent-encoding and
# no such segment in its path. A schema pattern's `$` takes a final newline: `not` refuses any.
BASE_URL = rf"^(?!.*{DOTTED})https?://{HOST}(:{PORT})?(/{SEGMENT})*/?$"
NO_NEWLINE: dict[str, Any] = {"not": {"type": "string", "pattern": "\n"}}
NAME = r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}"  # an RFC 9110 header name


def _any_case(name: str) -> str:
    return "".join(f"[{c.upper()}{c}]" if c.isalpha() else c for c in name)  # letters and `-` only


# A header name a connection or a step may choose: a token, and none of the client's own, in any case (a JSON Schema
# pattern has no flag for it).
HEADER_NAME = rf"^(?!(?:{'|'.join(_any_case(n) for n in sorted(REFUSED_HEADERS))})$){NAME}$"
HEADER_NAME_RE = re.compile(HEADER_NAME)
HEADER_VALUE = r"^[^\x00-\x08\x0a-\x1f\x7f]*$"  # one line, no control character but a tab
HEADER_VALUE_RE = re.compile(HEADER_VALUE)
# An encoded `.`, `/`, `\`, `;` or `%` is refused: the last would be decoded a second time by some servers.
PATH_REFUSED = re.compile(r"[?#\\\x00-\x20\x7f]|%2[eEfF5]|%5[cC]|%3[bB]")
# The same rule for a path written in the graph, which the API checks from the schema alone.
PATH_PATTERN = rf"^(?!.*(%2[eEfF5]|%5[cC]|%3[bB]))(?!.*{DOTTED})(/[^?#\\\x00-\x20\x7f/]+)*/?$"
JSON_TYPES = re.compile(r"application/(?:[a-z0-9!#$&^_.+-]+\+)?json")
CHARSET = re.compile(r"""charset\s*=\s*"?([A-Za-z0-9._:-]{1,40})""", re.IGNORECASE)
# The charsets an answer's text is decoded with, by Python's own name for each. Any other name is read as UTF-8:
# Python also knows codecs that aren't text encodings, and some take far longer than the bytes they read.
CHARSETS = frozenset(
    {"utf-8", "ascii", "iso8859-1", "iso8859-15", "cp1252", "utf-16", "shift_jis", "euc_jp", "gb18030", "big5"}
)


class HttpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(
        max_length=2000, json_schema_extra={"pattern": BASE_URL, **NO_NEWLINE}, title="Base URL",
        description="https://, the host, then an optional port and path, e.g. https://api.example.com/v1. Each step's "
        "path is added to it. A plain http:// URL only reaches an address on the egress allowlist.",
    )  # fmt: skip
    auth_header: str | None = Field(
        None, max_length=64, json_schema_extra={"pattern": HEADER_NAME, **NO_NEWLINE}, title="Authentication header",
        description="The header that carries the secret, e.g. Authorization or X-API-Key. Leave it and its value "
        "empty for an API without authentication.",
    )  # fmt: skip


class HttpSecret(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth_value: SecretStr = Field(
        SecretStr(""), max_length=8192, json_schema_extra={"pattern": r"^[\x20-\x7e]*$", **NO_NEWLINE},
        title="Authentication header value",
        description="The header's whole value: for Authorization, write Bearer, a space, then the token.",
    )  # fmt: skip


HTTP = ConnectionType(
    key="http",
    label="HTTP API",
    Config=HttpConfig,
    Secret=HttpSecret,
    auth=ConfigHeaderAuth(header="auth_header", secret="auth_value"),  # noqa: S106 - a field's name
    host=UrlField("base_url"),
    rate_scopes=(RateScope("http.base_url", config=("base_url",), capacity=5, refill_per_s=1.0),),
)

Scalar = str | int | float | bool
Query = dict[str, Scalar | list[Scalar]]
PATH: Any = Field(
    "", max_length=2000, title="Path",
    description="Added to the connection's base URL, e.g. /users/42. It starts with / and can't leave the base URL: "
    "no .. segment, no host, no query (use Query).",
    json_schema_extra={"pattern": PATH_PATTERN, **NO_NEWLINE},
)  # fmt: skip
QUERY: Any = Field(
    default_factory=dict, max_length=QUERY_MAX, title="Query",
    description="The query parameters: text, numbers and booleans. A list is sent as one parameter a value.",
)  # fmt: skip
HEADERS: Any = Field(
    default_factory=dict, max_length=HEADERS_MAX, title="Headers",
    description="Headers sent as written, and stored with the workflow: not for secrets. A secret header is the "
    "connection's authentication header.",
    json_schema_extra={"propertyNames": {"pattern": HEADER_NAME, **NO_NEWLINE},
                       "additionalProperties": {"type": "string", "maxLength": 8192, "pattern": HEADER_VALUE,
                                                **NO_NEWLINE}},
)  # fmt: skip


def _text(value: Scalar) -> str:
    """A query value as it's sent: a boolean as `true` or `false`, a whole float without its `.0`."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return str(value)


class _Request(BaseModel):
    """What both nodes check of a request before anything is sent."""

    model_config = ConfigDict(extra="forbid")

    @field_validator("path", check_fields=False)
    @classmethod
    def _inside(cls, value: str) -> str:
        if value == "":
            return value
        if not value.startswith("/") or PATH_REFUSED.search(value):
            raise ValueError("a path starts with / and has no query, fragment, backslash, space or encoded / or .")
        *parts, last = unquote(value).split("/")[1:]
        if any(part == "" for part in parts) or any(p.split(";", 1)[0] in (".", "..") for p in (*parts, last)):
            raise ValueError("a path has no empty, . or .. segment")
        if any(p.startswith(";") for p in (*parts, last)):
            raise ValueError("a path has no segment that is only parameters")
        return value

    @field_validator("query", check_fields=False)
    @classmethod
    def _sendable(cls, value: Query) -> Query:
        for name, found in value.items():
            if not 0 < len(name) <= 200:
                raise ValueError("a query parameter's name is 1 to 200 characters")
            items = found if isinstance(found, list) else [found]
            if len(items) > LIST_MAX:
                raise ValueError(f"a query parameter has at most {LIST_MAX} values")
            if any(isinstance(v, float) and not math.isfinite(v) for v in items):
                raise ValueError("a query value is a finite number")
            if any(isinstance(v, str) and len(v) > 4000 for v in items):
                raise ValueError("a query value is at most 4,000 characters")
        return value

    @field_validator("headers", check_fields=False)
    @classmethod
    def _allowed(cls, value: dict[str, str]) -> dict[str, str]:
        seen: set[str] = set()
        for name, text in value.items():
            if not HEADER_NAME_RE.fullmatch(name) or name.lower() in REFUSED_HEADERS:
                raise ValueError("a header's name is a token, and not one the client sets itself")
            if name.lower() in seen:
                raise ValueError("a header is written once")
            seen.add(name.lower())
            if len(text) > 8192 or not HEADER_VALUE_RE.fullmatch(text):
                raise ValueError("a header's value is one line of at most 8,192 characters")
        return value


class GetConfig(_Request):
    connection: uuid.UUID = connection_field("http")
    path: str = PATH
    query: Query = QUERY
    headers: dict[str, str] = HEADERS


def _encoded(body: Any) -> bytes:
    """The body as httpx 0.28 sends it (`httpx._content.encode_json`): compact, UTF-8, never NaN."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


class RequestConfig(_Request):
    connection: uuid.UUID = connection_field("http")
    method: Literal["POST", "PUT", "PATCH", "DELETE"] = Field("POST", title="Method")
    path: str = PATH
    query: Query = QUERY
    headers: dict[str, str] = HEADERS
    body: JsonValue = Field(
        None, title="Body", description="Sent as JSON, at most 1 MiB. Left empty, the request has no body."
    )

    @field_validator("body")
    @classmethod
    def _bounded(cls, value: JsonValue) -> JsonValue:
        try:
            size = len(_encoded(value))
        except (ValueError, RecursionError):
            raise ValueError("the body must be JSON") from None
        if size > BODY_MAX:
            raise ValueError("the body is past 1 MiB")
        return value


class Answer(BaseModel):
    status: int = Field(description="The answer's status; 200 when simulated.")
    content_type: str | None = Field(description="The answer's media type, without its parameters.")
    body: JsonValue = Field(
        description="The parsed JSON when the answer is JSON, else its text; null when empty, or simulated."
    )


# A refusal's code names its status, as a constant: a step shows only what the plugin's code wrote.
REFUSALS = {
    400: ("http.bad_request", "The server answered 400: it couldn't read the request."),
    401: ("http.unauthorized", "The server answered 401: it didn't take the credentials."),
    403: ("http.forbidden", "The server answered 403: the credentials may not do this."),
    404: ("http.not_found", "The server answered 404: nothing is at this path."),
    405: ("http.method_not_allowed", "The server answered 405: the path doesn't take this method."),
    409: ("http.conflict", "The server answered 409: the request conflicts with what it holds."),
    410: ("http.gone", "The server answered 410: what was at this path is gone."),
    422: ("http.unprocessable", "The server answered 422: it refused the request's content."),
}
REFUSED = ("http.refused", "The server refused the request (a 4xx status).")
REDIRECTED = (
    "http.redirected",
    "The server redirected the request, and redirects aren't followed: write the path it leads to.",
)
RETRIED = frozenset({408, 425})  # a 4xx that says to send again


def _body(answer: HttpResponse, media: str | None) -> JsonValue:
    raw = answer.content
    if not raw:
        return None
    # JSON's own NUL escape isn't kept: a run's values are stored where a NUL can't be, so such an answer is text.
    if media is not None and JSON_TYPES.fullmatch(media) and b"\\u0000" not in raw:
        try:
            parsed: JsonValue = json.loads(raw, parse_constant=_not_json)
        except (ValueError, RecursionError):
            pass
        else:
            return parsed
    return raw.decode(_charset(answer.header("content-type") or ""), errors="replace").replace("\x00", "\ufffd")


def _charset(content_type: str) -> str:
    found = CHARSET.search(content_type)
    try:
        name = codecs.lookup(found.group(1)).name if found else "utf-8"
    except LookupError:
        return "utf-8"
    return name if name in CHARSETS else "utf-8"


def _not_json(name: str) -> Any:
    raise ValueError(name)  # NaN, Infinity: Python's decoder takes them, JSON doesn't


def _read(answer: HttpResponse) -> Answer:
    """A 2xx's output. Its body is kept only within ANSWER_MAX."""
    if len(answer.content) > ANSWER_MAX:
        raise FatalError("http.response_too_large", "The server answered, but its body is larger than 1 MiB.")
    header = answer.header("content-type")
    media = header.split(";", 1)[0].strip().lower()[:200] if header else None
    return Answer(status=answer.status_code, content_type=media or None, body=_body(answer, media or None))


async def _send(ctx: StepContext, config: GetConfig | RequestConfig, method: str, *, body: Any = None) -> HttpResponse:
    connection = await ctx.connection(config.connection)
    reserved = connection.config.get("auth_header")
    if isinstance(reserved, str) and any(name.lower() == reserved.lower() for name in config.headers):
        raise FatalError("http.header_reserved", "A header of this step is the connection's authentication header.")
    base = urlsplit(str(connection.config["base_url"])).path
    target = f"{base.rstrip('/')}{config.path}" if config.path else base or "/"
    params = {k: [_text(i) for i in v] if isinstance(v, list) else _text(v) for k, v in config.query.items()}
    return await connection.http.request(
        method, target, headers=dict(config.headers) or None, params=params or None,
        json=body,
    )  # fmt: skip


class Get(Node):
    """Reads from an HTTP API."""

    type = "http.get"
    version = 1
    title = "HTTP GET"
    description = (
        "Reads from an HTTP API with GET and gives the answer's status, content type and body (parsed when it's JSON, "
        "at most 1 MiB). A 4xx fails the step; a failed read is retried."
    )
    Config = GetConfig
    Output = Answer
    credentials = ("http",)
    side_effect = SideEffect.NONE
    retry = RetryDefaults(max_attempts=3, initial_interval=timedelta(seconds=2), backoff=2.0)

    async def simulate(self, ctx: StepContext, config: GetConfig) -> Answer:
        return Answer(status=200, content_type=None, body=None)

    async def run(self, ctx: StepContext, config: GetConfig) -> Answer:
        answer = await _send(ctx, config, "GET")
        status = answer.status_code
        if 200 <= status < 300:
            return _read(answer)
        if status in RETRIED or status == 429 or 500 <= status < 600:
            raise RetryableError("http.server_error", "The server failed or asked to try again (408, 425, 429, 5xx).")
        if 400 <= status < 500:
            raise FatalError(*REFUSALS.get(status, REFUSED))
        if status in (301, 302, 303, 307, 308):
            raise FatalError(*REDIRECTED)
        raise FatalError("http.unexpected_status", "The server answered with a status that isn't a success.")


class Request(Node):
    """Sends a POST, PUT, PATCH or DELETE to an HTTP API."""

    type = "http.request"
    version = 1
    title = "HTTP request"
    description = (
        "Sends a POST, PUT, PATCH or DELETE to an HTTP API, with an optional JSON body, and gives the answer's status, "
        "content type and body (parsed when it's JSON, at most 1 MiB). A request that fails after it may have "
        "arrived is never retried."
    )
    Config = RequestConfig
    Output = Answer
    credentials = ("http",)
    side_effect = SideEffect.AMBIGUOUS

    async def simulate(self, ctx: StepContext, config: RequestConfig) -> Answer:
        return Answer(status=200, content_type=None, body=None)

    async def run(self, ctx: StepContext, config: RequestConfig) -> Answer:
        answer = await _send(ctx, config, config.method, body=config.body)
        status = answer.status_code
        if 200 <= status < 300:
            return _read(answer)
        if 400 <= status < 500 and status not in RETRIED and status != 429:
            raise FatalError(*REFUSALS.get(status, REFUSED))
        raise OutcomeUnknownError(
            "http.outcome_unknown", "The server's answer doesn't say whether it took the request."
        )


PLUGIN = Plugin(name="http", version="1.0.0", nodes=(Get, Request), connection_types=(HTTP,))
