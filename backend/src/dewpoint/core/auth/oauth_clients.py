# SPDX-License-Identifier: Apache-2.0
"""An OAuth client's metadata document (the MCP design §7.2): its `client_id` is the HTTPS URL of a JSON document that
names it and lists where its answers may go. Read through the egress guard, from public addresses only, and validated:
anyone can publish one. A refused document leaves nothing: neither in the cache, nor in the error, which says why."""

import ipaddress
import re
import time
import unicodedata
import uuid
from collections.abc import Sequence
from typing import Literal
from urllib.parse import SplitResult, urlsplit

from dewpoint.core.auth.oauth import CLIENT_MAX, Client, shown_host
from dewpoint.core.egress.addresses import AllowEntry
from dewpoint.core.egress.guard import (
    EgressRefusedError,
    Guard,
    InvalidRequestError,
    MaybeSentError,
    NotSentError,
    SystemResolver,
    TlsVerificationError,
)
from dewpoint.core.egress.http import (
    GuardedHttp,
    HttpLimits,
    HttpResponse,
    ResponseTooLargeError,
    ResponseUnreadableError,
)

LIMITS = HttpLimits(connect_s=5, read_s=5, total_s=5, max_response_bytes=65536)
NO_TENANT = uuid.UUID(int=0)
CACHE_ENTRIES = 256
CACHE_DEFAULT_S, CACHE_MAX_S = 300, 86400
UNREACHABLE = (EgressRefusedError, NotSentError, MaybeSentError, InvalidRequestError, TlsVerificationError,
               ResponseUnreadableError, UnicodeError)  # fmt: skip # the last: a host name that can't be encoded
# Control characters, invisible ones that can reorder the text around them, halves of a character, line breaks.
UNSHOWABLE = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
URL_TEXT = re.compile(r"[!-\[\]-~]+")  # printable ASCII but the backslash, which some parsers take for a slash
URL_HOST = re.compile(r"[a-z0-9._:-]{1,253}")
BRACKETED = re.compile(r"\[([0-9a-f:.]+)\](?::[0-9]*)?", re.IGNORECASE)  # an IPv6 address, and nothing around it
DOT_SEGMENT = re.compile(r"(?:\.|%2e){1,2}", re.IGNORECASE)
LOOPBACK = re.compile(r"(http://(?:localhost|127\.0\.0\.1|\[::1\]))(?::[0-9]+)?((?:[/?].*)?)")

type Reason = Literal[
    "not_https", "no_path", "unreachable", "too_large", "not_json", "id_mismatch", "no_name", "no_redirect_uris",
    "bad_redirect_uri",
]  # fmt: skip


class InvalidClientError(Exception):
    """The client's document can't be read or doesn't validate."""

    def __init__(self, reason: Reason) -> None:
        super().__init__("The client's metadata document was refused.")
        self.reason: Reason = reason


_cache: dict[str, tuple[float, Client]] = {}  # by client_id, oldest first: when it expires, on the monotonic clock


def api_guard() -> Guard:
    """Public addresses only, whatever any tenant allows."""

    async def nothing(_: uuid.UUID) -> Sequence[AllowEntry]:
        return ()

    return Guard(resolver=SystemResolver(), allowlist=nothing)


async def load_client(guard: Guard, client_id: str, *, now: float | None = None) -> Client:
    """The client whose document is at `client_id`, from the cache while its headers allow. Raises InvalidClientError.
    `now` is a reading of the monotonic clock."""
    now = time.monotonic() if now is None else now
    kept = _cache.get(client_id)
    if kept is not None and now < kept[0]:
        return kept[1]
    _cache.pop(client_id, None)
    host = _publisher(client_id)
    answer = await _fetch(guard, client_id)
    client = _validated(answer, client_id, host)
    keep_s = _keep_s(answer)
    if keep_s > 0:
        _cache.pop(client_id, None)  # another request may have stored it meanwhile
        while len(_cache) >= CACHE_ENTRIES:
            del _cache[next(iter(_cache))]
        _cache[client_id] = (now + keep_s, client)
    return client


def redirect_allowed(client: Client, redirect_uri: str) -> bool:
    """Whether the client lists `redirect_uri`, exactly; on a loopback host over http, whatever its port."""
    if redirect_uri in client.redirect_uris:
        return True
    asked = _portless(redirect_uri) if _redirect_valid(redirect_uri) else None
    return asked is not None and asked in [_portless(listed) for listed in client.redirect_uris]


def _split(url: str) -> SplitResult | None:
    """The URL's parts; None for one with a fragment, userinfo, a bad host or port, or a character no URL holds."""
    if not URL_TEXT.fullmatch(url) or "#" in url:
        return None
    try:
        parts = urlsplit(url)
        _ = parts.port  # read for its check
        if "[" in parts.netloc:
            bracketed = BRACKETED.fullmatch(parts.netloc)
            if bracketed is None:
                return None
            ipaddress.IPv6Address(bracketed[1])
    except ValueError:
        return None
    if "@" in parts.netloc or not URL_HOST.fullmatch(parts.hostname or ""):
        return None
    return parts


def _portless(url: str) -> tuple[str, str] | None:
    """A loopback http URL without its port; None for any other URL."""
    match = LOOPBACK.fullmatch(url)
    return (match[1], match[2]) if match else None


def _redirect_valid(uri: object) -> bool:
    if not isinstance(uri, str) or _split(uri) is None:
        return False
    return uri.startswith("https://") or _portless(uri) is not None


def _publisher(client_id: str) -> str:
    """The host of a `client_id` that can be fetched, as a person is shown it: with its port, unless that is 443."""
    if not client_id.startswith("https://"):
        raise InvalidClientError("not_https")
    parts = _split(client_id)
    if parts is None or parts.hostname is None:
        raise InvalidClientError("id_mismatch")
    if any(DOT_SEGMENT.fullmatch(segment) for segment in parts.path.split("/")):
        raise InvalidClientError("id_mismatch")  # the HTTP client resolves them: it would fetch another URL
    host = shown_host(client_id)
    if len(host) > CLIENT_MAX:
        raise InvalidClientError("id_mismatch")
    if parts.path in ("", "/"):
        raise InvalidClientError("no_path")
    return host


async def _fetch(guard: Guard, client_id: str) -> HttpResponse:
    http = GuardedHttp(guard, NO_TENANT, limits=LIMITS)
    try:
        answer = await http.request("GET", client_id, headers={"Accept": "application/json"}, follow_same_origin=0)
    except ResponseTooLargeError:
        raise InvalidClientError("too_large") from None
    except UNREACHABLE:
        raise InvalidClientError("unreachable") from None
    finally:
        await http.aclose()
    if answer.status_code != 200 or not answer.content:
        raise InvalidClientError("unreachable")
    return answer


def _validated(answer: HttpResponse, client_id: str, host: str) -> Client:
    try:
        document = answer.json()
    except ValueError:
        raise InvalidClientError("not_json") from None
    if not isinstance(document, dict):
        raise InvalidClientError("not_json")
    if document.get("client_id") != client_id:
        raise InvalidClientError("id_mismatch")
    name = document.get("client_name")
    if not isinstance(name, str) or not name.strip() or any(unicodedata.category(c) in UNSHOWABLE for c in name):
        raise InvalidClientError("no_name")
    uris = document.get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        raise InvalidClientError("no_redirect_uris")
    if not all(_redirect_valid(uri) for uri in uris):
        raise InvalidClientError("bad_redirect_uri")
    return Client(id=client_id, name=name.strip()[:CLIENT_MAX], host=host, redirect_uris=tuple(uris))


def _keep_s(answer: HttpResponse) -> int:
    """How long the answer may be kept, in seconds; 0 when it may not, or says so in a way that can't be read."""
    ages: list[int] = []
    for header, value in answer.headers:
        if header.lower() != "cache-control":
            continue
        for directive in value.lower().split(","):
            name, _, argument = directive.strip().partition("=")
            if name in ("no-store", "no-cache"):
                return 0
            if name == "max-age":
                digits = argument.strip('"')
                if not re.fullmatch(r"[0-9]+", digits):
                    return 0
                ages.append(int(digits) if len(digits) < 10 else CACHE_MAX_S)
    return min([*ages, CACHE_MAX_S]) if ages else CACHE_DEFAULT_S
