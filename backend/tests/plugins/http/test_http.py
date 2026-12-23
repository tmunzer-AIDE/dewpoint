# SPDX-License-Identifier: Apache-2.0
"""The generic HTTP API plugin: a connection type with a base URL and one optional authentication header the runtime
sends, and two nodes, `http.get` (a read, retried) and `http.request` (a POST, PUT, PATCH or DELETE, ambiguous), whose
output is the answer's status, content type and body. Here against fakes: what is validated, the exact request, how
each answer ends the step. `test_http_wire.py` sends through the runtime's guarded transport."""

import json
from typing import Any

import pydantic
import pytest
from jsonschema import Draft202012Validator

from dewpoint.apps.worker import logs
from dewpoint.core.connections.declared import DeclaredType, InvalidValueError
from dewpoint.engine.registry.catalog import validate_plugin_manifest
from dewpoint.engine.runtime import size
from dewpoint.engine.split import split
from dewpoint.plugins.http import ANSWER_MAX, BODY_MAX, HTTP, PLUGIN, REFUSALS, REFUSED, Get, Request
from dewpoint.sdk import REFUSED_HEADERS, FatalError, MaybeSent, OutcomeUnknownError, RetryableError, SideEffect
from tests.plugins.mist.fakes import FakeConnection, FakeHttp, FakeStep, Reply

CID = "00000000-0000-0000-0000-000000000001"
BASE = "https://api.example.com/v1"


def declared() -> DeclaredType:
    return DeclaredType.from_manifest("http", PLUGIN.manifest()["connection_types"][0])


def schema_of(node: Any) -> Draft202012Validator:
    manifest = next(n for n in PLUGIN.manifest()["nodes"] if n["type"] == node.type)
    return Draft202012Validator(manifest["config_schema"])


# --- the plugin and its connection type -------------------------------------------------------------------------------


def test_the_plugin_validates_and_names_its_nodes() -> None:
    manifest = PLUGIN.manifest()
    assert validate_plugin_manifest(manifest) == []
    assert [(n["type"], n["version"], n["title"], n["side_effect"]) for n in manifest["nodes"]] == [
        ("http.get", 1, "HTTP GET", "none"),
        ("http.request", 1, "HTTP request", "ambiguous"),
    ]
    assert Get.side_effect == SideEffect.NONE and Request.side_effect == SideEffect.AMBIGUOUS
    assert Get.credentials == Request.credentials == ("http",)
    [kind] = manifest["connection_types"]
    assert (kind["key"], kind["label"], kind["verify"]) == ("http", "HTTP API", False)
    assert kind["auth"] == {"kind": "config_header", "header": "auth_header", "secret": "auth_value"}
    assert kind["host"] == {"kind": "url_field", "field": "base_url"}
    assert kind["config_schema"]["required"] == ["base_url"] and "required" not in kind["secret_schema"]


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com",
        "https://api.example.com/",
        "https://api.example.com/v1",
        "https://api.example.com:8443/rest/api/2/",
        "https://203.0.113.7/x",
        "https://relay:8443/a_b~c",
        "http://relay.internal:8080/api",  # plain http: the guard decides, by its allowlist
        "https://api.example.com/a.b/c..d/...",
    ],
)
def test_a_base_url_is_taken(url: str) -> None:
    assert declared().config({"base_url": url}) == {"base_url": url}
    assert declared().base_url({"base_url": url}) == url


@pytest.mark.parametrize(
    "url",
    [
        "ftp://api.example.com",
        "api.example.com",
        "//api.example.com",
        "https://",
        "https://user:pass@api.example.com",
        "https://user@api.example.com/x",
        "https://api.example.com@evil.example.com/",
        "https://api.example.com\\@evil.example.com/",
        "https://api.example.com/x?y=1",
        "https://api.example.com/x#frag",
        "https://api.example.com/x\n",
        "https://api.example.com/a b",
        "https://API.example.com/x",
        "https://api.example.com./x",
        "https://[2001:db8::1]/x",
        "https://api.example.com:0/x",
        "https://api.example.com:65536/x",
        "https://api.example.com/a/../b",
        "https://api.example.com/..",
        "https://api.example.com/./a",
        "https://api.example.com/a//b",
        "https://api.example.com/%2e%2e/a",
        "https://api.example.com/a%2Fb",
    ],
)
def test_any_other_base_url_is_refused(url: str) -> None:
    with pytest.raises(InvalidValueError) as raised:
        declared().config({"base_url": url})
    assert raised.value.fields == ["base_url"]


@pytest.mark.parametrize("name", ["Authorization", "X-API-Key", "x-sn-apikey", "PRIVATE-TOKEN", "Cookie", "Hosting"])
def test_an_authentication_header_is_any_other_header_name(name: str) -> None:
    config = {"base_url": BASE, "auth_header": name}
    assert declared().config(config) == config
    assert declared().credentials({"auth_value": "Bearer abc123"}, config) == {name: "Bearer abc123"}


@pytest.mark.parametrize(
    "name",
    [*sorted(REFUSED_HEADERS), "Host", "HOST", "Content-Length", "TE", "X-HTTP-Method-Override", "", "X Key", "X-Key:",
     "X-Key\n", "Host\n", "é", "a" * 65],
)  # fmt: skip
def test_the_clients_own_headers_and_what_isnt_a_name_are_refused_when_saved(name: str) -> None:
    with pytest.raises(InvalidValueError) as raised:
        declared().config({"base_url": BASE, "auth_header": name})
    assert raised.value.fields == ["auth_header"]


def test_a_connection_needs_no_authentication() -> None:
    assert declared().config({"base_url": BASE}) == {"base_url": BASE}
    assert declared().secret({}) == {}
    assert declared().credentials({}, {"base_url": BASE}) == {}


@pytest.mark.parametrize("value", ["Bearer abc\n", "abc\r\nHost: evil", "tab\there", "é" * 4, "a" * 8193])
def test_a_header_value_is_one_line_of_printable_ascii(value: str) -> None:
    assert declared().secret({"auth_value": "Bearer abc.DEF_123-~+/="}) == {"auth_value": "Bearer abc.DEF_123-~+/="}
    with pytest.raises(InvalidValueError):
        declared().secret({"auth_value": value})


def test_the_quota_scope_is_the_base_url() -> None:
    [scope] = HTTP.rate_scopes
    assert (scope.kind, scope.config, scope.secret, scope.capacity, scope.refill_per_s) == (
        "http.base_url", ("base_url",), None, 5, 1.0,
    )  # fmt: skip
    [found] = declared().scopes({"base_url": BASE}, {}, lambda v: f"mac({v})")
    assert found.key == f"http.base_url:{BASE}"


# --- what a step may write --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["", "/", "/users", "/users/42/", "/a.b/c..d/...", "/users/a%20b", "/users/é", "/a:b@c/$d", "/.well-known/x"],
)
def test_a_path_under_the_base_url_is_taken(path: str) -> None:
    assert Get.Config.model_validate({"connection": CID, "path": path}).path == path
    assert schema_of(Get).is_valid({"connection": CID, "path": path})
    assert schema_of(Request).is_valid({"connection": CID, "path": path})


@pytest.mark.parametrize(
    "path",
    [
        "users",  # no leading /
        "https://evil.example.com/x",
        "//evil.example.com/x",
        "/a//b",
        "/..",
        "/../admin",
        "/a/../../admin",
        "/a/..",
        "/a/./b",
        "/.",
        "/%2e%2e/admin",
        "/a/%2E%2e/b",
        "/.%2e/admin",
        "/a%2f..%2fb",
        "/a%5c..%5cb",
        "/a\\..\\b",
        "/a/..;/b",  # a path parameter on a dot segment, which some servers drop before resolving it
        "/..;a=b/x",
        "/.;/x",
        "/a/;x/b",
        "/a/..%3b/b",
        "/a/..%3B",
        "/a/%252e%252e/b",  # decoded twice, it's ..
        "/a?x=1",
        "/a#frag",
        "/a b",
        "/a\tb",
        "/a\n",
        "/a\x00",
    ],
)
def test_a_path_that_could_leave_the_base_url_is_refused(path: str) -> None:
    for node in (Get, Request):
        with pytest.raises(pydantic.ValidationError):
            node.Config.model_validate({"connection": CID, "path": path})
        assert not schema_of(node).is_valid({"connection": CID, "path": path})  # the API's check, when it's written


@pytest.mark.parametrize(
    "name",
    [*sorted(REFUSED_HEADERS), "Host", "CONTENT-LENGTH", "Transfer-Encoding", "X-Http-Method-Override", "", "X Key",
     "X:Key", "X-Key\r\nHost", "é"],
)  # fmt: skip
def test_a_header_of_the_clients_own_is_refused(name: str) -> None:
    for node in (Get, Request):
        with pytest.raises(pydantic.ValidationError):
            node.Config.model_validate({"connection": CID, "headers": {name: "x"}})
        assert not schema_of(node).is_valid({"connection": CID, "headers": {name: "x"}})


@pytest.mark.parametrize("value", ["a\r\nHost: evil", "a\nb", "a\x00", "a" * 8193, 7, None, ["a"]])
def test_a_header_value_is_one_line_of_text(value: Any) -> None:
    for node in (Get, Request):
        with pytest.raises(pydantic.ValidationError):
            node.Config.model_validate({"connection": CID, "headers": {"X-Trace": value}})
        assert not schema_of(node).is_valid({"connection": CID, "headers": {"X-Trace": value}})


def test_a_header_is_written_once_whatever_its_case() -> None:
    with pytest.raises(pydantic.ValidationError):
        Get.Config.model_validate({"connection": CID, "headers": {"Accept": "a/b", "accept": "c/d"}})
    taken = Get.Config.model_validate({"connection": CID, "headers": {"Accept": "a/b", "X-Trace": "tab\tand é"}})
    assert taken.headers == {"Accept": "a/b", "X-Trace": "tab\tand é"}


@pytest.mark.parametrize(
    "query",
    [{"a": None}, {"a": {"b": 1}}, {"a": [[1]]}, {"a": [None]}, {"": "x"}, {"a": float("nan")}, {"a": [float("inf")]},
     {"a": list(range(101))}, {"a": "x" * 4001}, {str(i): i for i in range(101)}],
)  # fmt: skip
def test_a_query_value_is_text_a_number_a_boolean_or_a_list_of_them(query: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        Get.Config.model_validate({"connection": CID, "query": query})


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "TRACE", "CONNECT", "post", "", None, 7])
def test_a_request_is_a_post_put_patch_or_delete(method: Any) -> None:
    with pytest.raises(pydantic.ValidationError):
        Request.Config.model_validate({"connection": CID, "method": method})
    assert not schema_of(Request).is_valid({"connection": CID, "method": method})
    with pytest.raises(pydantic.ValidationError):  # and a read has no method, nor a body
        Get.Config.model_validate({"connection": CID, "method": "POST"})
    with pytest.raises(pydantic.ValidationError):
        Get.Config.model_validate({"connection": CID, "body": {}})


def test_a_body_past_its_bound_or_not_json_is_refused_before_sending() -> None:
    with pytest.raises(pydantic.ValidationError):
        Request.Config.model_validate({"connection": CID, "body": {"x": "é" * (BODY_MAX // 2)}})
    with pytest.raises(pydantic.ValidationError):
        Request.Config.model_validate({"connection": CID, "body": float("nan")})
    Request.Config.model_validate({"connection": CID, "body": {"x": "e" * (BODY_MAX - 100)}})


# --- the request sent -------------------------------------------------------------------------------------------------


async def run(node: Any, config: dict[str, Any], reply: Any, connection: dict[str, Any] | None = None) -> Any:
    http = FakeHttp(lambda sent: reply)
    conn = FakeConnection(http, config=connection or {"base_url": BASE, "auth_header": None}, type="http")
    value = node.Config.model_validate({"connection": str(conn.id), **config})
    out = await node().run(FakeStep(conn), value)
    return out.model_dump(mode="json"), http


async def test_a_get_sends_its_path_query_and_headers() -> None:
    query = {"site": "hq", "limit": 10, "ratio": 0.5, "whole": 2.0, "up": True, "down": False, "tag": ["a", 2, True]}
    config = {"path": "/users/42", "query": query, "headers": {"Accept": "application/json", "X-Trace": "t1"}}
    out, http = await run(Get, config, Reply(200, {"id": 42}, headers={"Content-Type": "application/json"}))
    assert out == {"status": 200, "content_type": "application/json", "body": {"id": 42}}
    [sent] = http.sent
    assert (sent.method, sent.url, sent.json, sent.probe) == ("GET", "/v1/users/42", None, False)
    assert sent.params == {"site": "hq", "limit": "10", "ratio": "0.5", "whole": "2", "up": "true", "down": "false",
                           "tag": ["a", "2", "true"]}  # fmt: skip
    assert sent.headers == {"Accept": "application/json", "X-Trace": "t1"}


@pytest.mark.parametrize(
    ("base", "path", "target"),
    [
        ("https://api.example.com", "", "/"),
        ("https://api.example.com/", "", "/"),
        ("https://api.example.com", "/users", "/users"),
        ("https://api.example.com/", "/users", "/users"),
        ("https://api.example.com/v1", "", "/v1"),
        ("https://api.example.com/v1/", "", "/v1/"),
        ("https://api.example.com/v1/", "/users/", "/v1/users/"),
        ("https://api.example.com/rest/api/2", "/issue/A-1", "/rest/api/2/issue/A-1"),
        ("https://api.example.com/v1", "/", "/v1/"),
    ],
)
async def test_the_path_is_added_to_the_base_urls_path(base: str, path: str, target: str) -> None:
    _, http = await run(Get, {"path": path}, Reply(204), {"base_url": base})
    [sent] = http.sent
    assert (sent.url, sent.params, sent.headers) == (target, None, None)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("body", [{"name": "x", "n": [1, 2.5, None, True]}, [1, "a"], "plain", 0, False, "", [], {}])
async def test_a_request_sends_its_method_and_json_body(method: str, body: Any) -> None:
    config = {"method": method, "path": "/items", "query": {"dry": False}, "headers": {"If-Match": '"v1"'},
              "body": body}  # fmt: skip
    out, http = await run(Request, config, Reply(201, {"id": 7}, headers={"content-type": "application/json"}))
    assert out == {"status": 201, "content_type": "application/json", "body": {"id": 7}}
    [sent] = http.sent
    assert (sent.method, sent.url, sent.params, sent.headers) == (method, "/v1/items", {"dry": "false"},
                                                                  {"If-Match": '"v1"'})  # fmt: skip
    assert sent.json == body and type(sent.json) is type(body)


async def test_a_request_without_a_body_sends_none_and_defaults_to_post() -> None:
    _, http = await run(Request, {"path": "/items/7/restart"}, Reply(202))
    assert (http.sent[0].method, http.sent[0].json) == ("POST", None)
    _, http = await run(Request, {"method": "DELETE", "path": "/items/7"}, Reply(204))
    assert (http.sent[0].method, http.sent[0].json) == ("DELETE", None)


@pytest.mark.parametrize("name", ["X-API-Key", "x-api-key", "X-Api-KEY"])
async def test_a_steps_header_cant_be_the_connections_authentication_header(name: str) -> None:
    for node in (Get, Request):
        http = FakeHttp(lambda sent: Reply(200))
        conn = FakeConnection(http, config={"base_url": BASE, "auth_header": "X-API-Key"}, type="http")
        value = node.Config.model_validate({"connection": str(conn.id), "headers": {name: "mine"}})
        with pytest.raises(FatalError) as raised:
            await node().run(FakeStep(conn), value)
        assert raised.value.code == "http.header_reserved" and http.sent == []


# --- the answer -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "raw", "media", "body"),
    [
        ("application/json", b'{"a": [1, "x", null]}', "application/json", {"a": [1, "x", None]}),
        ("Application/JSON; charset=utf-8", b"[]", "application/json", []),
        ("application/problem+json", b'{"title": "t"}', "application/problem+json", {"title": "t"}),
        ("application/vnd.api+json;v=1", b'"s"', "application/vnd.api+json", "s"),
        ("application/json", b"0", "application/json", 0),
        ("application/json", b"not json", "application/json", "not json"),  # says JSON, isn't: its text
        ("application/json", b'{"a": NaN}', "application/json", '{"a": NaN}'),  # Python's decoder alone takes it
        ("application/json", b'{"a": "x\\u0000y"}', "application/json", '{"a": "x\\u0000y"}'),  # a NUL isn't stored
        ("application/json", b"[" * 20_000 + b"]" * 20_000, "application/json", "[" * 20_000 + "]" * 20_000),
        ("text/plain", b"hello", "text/plain", "hello"),
        ("text/plain", b'{"a": 1}', "text/plain", '{"a": 1}'),  # JSON only when the answer says so
        ("text/html; charset=ISO-8859-1", b"caf\xe9", "text/html", "café"),
        ("text/plain; charset=nope", b"caf\xc3\xa9", "text/plain", "café"),
        # Only the web's ordinary charsets are decoded as named: any other codec Python knows is read as UTF-8.
        ("text/plain; charset=punycode", b"abc-", "text/plain", "abc-"),
        ("text/plain; charset=unicode_escape", b"\\u00e9", "text/plain", "\\u00e9"),
        ("text/plain; charset=utf-7", b"+AOk-", "text/plain", "+AOk-"),
        ("text/plain; charset=idna", b"xn--caf-dma", "text/plain", "xn--caf-dma"),
        ("text/plain; charset=latin1", b"caf\xe9", "text/plain", "café"),
        ("text/plain", b"caf\xe9\x00!", "text/plain", "caf\ufffd\ufffd!"),  # decoded leniently, no NUL kept
        ("application/octet-stream", b"\xff\xfe", "application/octet-stream", "\ufffd\ufffd"),
        (None, b"plain", None, "plain"),
        (None, b"", None, None),
        ("application/json", b"", "application/json", None),
    ],
)
async def test_the_body_is_json_when_the_answer_says_so_else_text_else_null(
    content_type: str | None, raw: bytes, media: str | None, body: Any
) -> None:
    headers = {"Content-Type": content_type} if content_type is not None else {}
    for node in (Get, Request):
        out, _ = await run(node, {}, Reply(200, raw=raw, headers=headers))
        assert out == {"status": 200, "content_type": media, "body": body}
        json.dumps(out, allow_nan=False)  # what a run can hold


@pytest.mark.parametrize("status", [200, 201, 202, 204, 206, 299])
async def test_a_2xx_succeeds_with_its_status(status: int) -> None:
    for node in (Get, Request):
        out, _ = await run(node, {}, Reply(status))
        assert out == {"status": status, "content_type": None, "body": None}


async def test_a_body_over_1_mib_fails_the_step() -> None:
    for node in (Get, Request):
        out, _ = await run(node, {}, Reply(200, raw=b"x" * ANSWER_MAX))
        assert len(out["body"]) == ANSWER_MAX == 1 << 20
        with pytest.raises(FatalError) as raised:
            await run(node, {}, Reply(200, raw=b"x" * (ANSWER_MAX + 1)))
        assert raised.value.code == "http.response_too_large"
        assert not isinstance(raised.value, OutcomeUnknownError | RetryableError)


async def test_the_largest_answer_leaves_the_step_as_one_claim_and_a_small_envelope() -> None:
    """Why the cap is 1 MiB: a step's output past 64 KiB is claimed where it's produced (the next step reads it whole),
    so the largest body, however its JSON escapes, leaves an envelope far under a payload's 1.75 MiB."""
    for raw in (b"x" * ANSWER_MAX, b"\x01" * ANSWER_MAX, json.dumps([{"id": i} for i in range(60_000)]).encode()):
        assert len(raw) <= ANSWER_MAX
        out, _ = await run(Get, {}, Reply(200, raw=raw, headers={"content-type": "application/json"}))
        done = split(out, lambda pointer: pointer, envelope=size.INLINE_LIMIT)
        assert done.claims and len(json.dumps(done.envelope)) < 1024


@pytest.mark.parametrize(
    ("status", "code"),
    [(400, "http.bad_request"), (401, "http.unauthorized"), (403, "http.forbidden"), (404, "http.not_found"),
     (405, "http.method_not_allowed"), (409, "http.conflict"), (410, "http.gone"), (422, "http.unprocessable"),
     (402, "http.refused"), (413, "http.refused"), (418, "http.refused"), (451, "http.refused")],
)  # fmt: skip
async def test_a_4xx_is_fatal_names_its_status_and_never_quotes_the_answer(status: int, code: str) -> None:
    for node in (Get, Request):
        with pytest.raises(FatalError) as raised:
            await run(node, {}, Reply(status, {"error": "secret-looking detail"}))
        assert raised.value.code == code and "secret-looking" not in raised.value.message
        assert not isinstance(raised.value, OutcomeUnknownError | RetryableError)
        if status in REFUSALS:
            assert str(status) in raised.value.message


def test_every_failure_shown_is_a_constant_of_the_plugins_code() -> None:
    """A step shows a code and message only when the plugin's source wrote them whole (`logs.proven`)."""
    known = logs.literals("dewpoint.plugins.http")
    for code, message in [*REFUSALS.values(), REFUSED]:
        assert logs.safe_code(code) and logs.proven(code, known) and logs.proven(message, known)


@pytest.mark.parametrize("status", [408, 425, 429, 500, 502, 503, 504, 599])
async def test_a_failed_read_is_retried_and_a_failed_write_is_unknown(status: int) -> None:
    with pytest.raises(RetryableError) as retried:
        await run(Get, {}, Reply(status, {"error": "secret-looking detail"}))
    assert retried.value.code == "http.server_error"
    with pytest.raises(OutcomeUnknownError) as unknown:
        await run(Request, {}, Reply(status, {"error": "secret-looking detail"}))
    assert unknown.value.code == "http.outcome_unknown"


@pytest.mark.parametrize("status", [100, 300, 304, 399])
async def test_any_other_status_fails_a_read_and_leaves_a_write_unknown(status: int) -> None:
    with pytest.raises(FatalError) as failed:
        await run(Get, {}, Reply(status))
    assert failed.value.code == "http.unexpected_status" and not isinstance(failed.value, RetryableError)
    with pytest.raises(OutcomeUnknownError):
        await run(Request, {}, Reply(status))


async def test_a_transport_failure_is_the_runtimes_to_classify() -> None:
    """The node catches none: the runtime retries a read's `MaybeSent` and ends a write's `outcome_unknown`."""
    for node in (Get, Request):
        with pytest.raises(MaybeSent):
            await run(node, {}, MaybeSent())


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_no_redirect_is_followed(status: int) -> None:
    """A redirect could lead outside the base URL's path with the connection's credentials: a read fails and names
    what to do, a write's outcome is unknown as after any other answer."""
    seen: list[int] = []

    class Recording(FakeHttp):
        async def request(self, method: str, url: str, **kwargs: Any) -> Any:
            seen.append(kwargs.get("follow_same_origin", 0))
            return await super().request(method, url, **kwargs)

    reply = Reply(status, headers={"location": "/admin"})
    conn = FakeConnection(Recording(lambda sent: reply), config={"base_url": BASE}, type="http")
    with pytest.raises(FatalError) as raised:
        await Get().run(FakeStep(conn), Get.Config.model_validate({"connection": str(conn.id)}))
    assert raised.value.code == "http.redirected"
    with pytest.raises(OutcomeUnknownError):
        await Request().run(FakeStep(conn), Request.Config.model_validate({"connection": str(conn.id)}))
    assert seen == [0, 0]


# --- simulation -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("node", "config"), [(Get, {"path": "/users"}), (Request, {"body": {"a": 1}})])
async def test_simulating_sends_nothing_and_knows_no_body(node: Any, config: dict[str, Any]) -> None:
    http = FakeHttp(lambda sent: Reply(200, {"real": True}))
    conn = FakeConnection(http, config={"base_url": BASE}, type="http")
    step = FakeStep(conn)
    value = node.Config.model_validate({"connection": str(conn.id), **config})
    out = (await node().simulate(step, value)).model_dump(mode="json")
    assert out == {"status": 200, "content_type": None, "body": None} and http.sent == [] and step.opened == []
