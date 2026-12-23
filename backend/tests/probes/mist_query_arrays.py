# SPDX-License-Identifier: Apache-2.0
"""The array-query probe (each live run needs the owner's go): how Mist reads a query parameter that takes a list. The
OAS gives the four such parameters the plugin knows (`labels` of the user MAC search, `usermac_label` of the two NAC
client searches, `resp_attrs` of the NAC client event search) no encoding, so the nodes leave them out. This asks one
of them, the user MAC search's `labels`, for two labels in each encoding, and says how each was read. Run by hand,
never in CI; from `backend/`:

    PYTHONPATH=$PWD/src:$PWD .venv/bin/python -m tests.probes.mist_query_arrays --cloud global_01 \
        --org <org id> --token-file ~/.config/dewpoint/mist-smoke.token

It needs an org with user MACs carrying at least two labels that don't always go together. Read-only by construction:
it sends through the smoke probe's HTTP (`mist_smoke.ReadOnlyHttp`), which refuses anything but a GET without a body;
at most four requests. The token is read from a file and only ever applied as the request's header. Answers stay in
memory: what it prints holds statuses, counts and readings, never a label, a MAC or any other value.

How it tells: one search without `labels` lists the org's user MACs (one page), from which it takes two labels and
works out what each reading would return: `any` (a MAC with either label), `all` (with both), `first` or `last` (one
label, the other dropped), `unfiltered` (the parameter ignored), `nothing`. Then it asks for the first label alone
(the control: `first`), for both comma-joined (`labels=a,b`) and for both as a repeated key (`labels=a&labels=b`), and
names the readings each answer equals."""

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Mapping
from itertools import combinations
from pathlib import Path
from typing import Any

from dewpoint.plugins.mist.connection import MIST_CLOUDS
from dewpoint.sdk import TransportError
from tests.probes.mist_smoke import ReadOnlyHttp

OPERATION, PARAMETER = "searchOrgUserMacs", "labels"
PATH = "/api/v1/orgs/{org_id}/usermacs/search"
PAGE = 1000  # the baseline's one page
MAX_LABELS = 40  # labels tried in pairs, at most
NAMES = {"single": "one label", "comma": "comma-joined", "repeated": "repeated key"}


async def _get(http: ReadOnlyHttp, path: str, params: Mapping[str, Any]) -> tuple[int | str, Any]:
    """A GET's status and JSON body; a transport failure's code as its status."""
    try:
        answer = await http.request("GET", path, headers={"Accept": "application/json"}, params=params)
    except TransportError as e:
        return type(e).code, None
    return answer.status_code, http.last_body


def _items(body: Any) -> dict[str, set[str]]:
    """Each result's key (its MAC, else its id) and labels."""
    results = body.get("results") if isinstance(body, Mapping) else None
    out: dict[str, set[str]] = {}
    for item in results if isinstance(results, list) else ():
        key = item.get("mac", item.get("id")) if isinstance(item, Mapping) else None
        if isinstance(key, str):
            labels = item.get("labels")
            out[key] = {x for x in labels if isinstance(x, str)} if isinstance(labels, list) else set()
    return out


def readings(items: Mapping[str, set[str]], first: str, last: str) -> dict[str, frozenset[str]]:
    """What a search for the two labels returns under each reading."""
    return {
        "any": frozenset(k for k, v in items.items() if first in v or last in v),
        "all": frozenset(k for k, v in items.items() if first in v and last in v),
        "first": frozenset(k for k, v in items.items() if first in v),
        "last": frozenset(k for k, v in items.items() if last in v),
        "unfiltered": frozenset(items),
        "nothing": frozenset(),
    }


def chosen(items: Mapping[str, set[str]]) -> tuple[str, str] | None:
    """Two labels whose readings differ the most: all six apart when the org has such a pair, else at least `any`
    apart from each single label; None when no pair tells an encoding from one label alone."""
    labels = sorted({x for v in items.values() for x in v if "," not in x and x.strip() == x and x})[:MAX_LABELS]
    best: tuple[int, tuple[str, str]] | None = None
    for pair in combinations(labels, 2):
        found = readings(items, *pair)
        if found["any"] in (found["first"], found["last"]):
            continue
        apart = len(set(found.values()))
        if best is None or apart > best[0]:
            best = (apart, pair)
        if apart == len(found):
            break
    return best[1] if best is not None else None


async def probe(http: ReadOnlyHttp, org_id: str, *, rate: float = 1.0) -> dict[str, Any]:
    """The report (see the module): the baseline, each encoding's status, count and readings, and the verdict."""
    path = PATH.replace("{org_id}", org_id)
    report: dict[str, Any] = {"operation": OPERATION, "parameter": PARAMETER, "encodings": []}
    status, body = await _get(http, path, {"limit": PAGE})
    items = _items(body) if status == 200 else {}
    total = body.get("total") if isinstance(body, Mapping) else None
    paged = isinstance(body, Mapping) and "next" in body
    complete = status == 200 and not paged and not (isinstance(total, int) and total > len(items))
    report["baseline"] = {
        "status": status, "results": len(items), "complete": complete,
        "labels": len({x for v in items.values() for x in v}),
    }  # fmt: skip
    if status != 200:
        report["verdict"] = "The search without labels was refused: nothing was compared."
        return report
    pair = chosen(items)
    if pair is None:
        report["verdict"] = "Nothing to compare: the org's user MACs need two labels that don't always go together."
        return report
    expected = readings(items, *pair)
    report["readings"] = {name: len(keys) for name, keys in expected.items()}
    asked: dict[str, Any] = {"single": pair[0], "comma": ",".join(pair), "repeated": list(pair)}
    parts: list[str] = []
    for encoding, value in asked.items():
        if rate:
            await asyncio.sleep(1 / rate)
        status, body = await _get(http, path, {"limit": PAGE, PARAMETER: value})
        entry: dict[str, Any] = {"encoding": encoding, "status": status, "reads_as": []}
        if status == 200:
            got = frozenset(_items(body)) & expected["unfiltered"]  # a MAC added since the baseline isn't judged
            entry["results"] = len(got)
            entry["reads_as"] = [name for name, keys in expected.items() if keys == got]
        report["encodings"].append(entry)
        read = " or ".join(entry["reads_as"]) or ("unclear" if status == 200 else f"refused ({status})")
        parts.append(f"{NAMES[encoding]}: {read}")
    report["verdict"] = "; ".join(parts) + ("" if complete else " (the baseline was one page of more: less certain)")
    return report


async def _run(args: argparse.Namespace, token: str) -> dict[str, Any]:
    from dewpoint.core.egress.guard import Guard, SystemResolver  # noqa: PLC0415 - the live run's only
    from dewpoint.core.egress.http import GuardedHttp  # noqa: PLC0415

    async def no_entries(tenant_id: uuid.UUID) -> list[Any]:
        return []  # Mist's hosts are public: the guard needs no allowlist entry

    guarded = GuardedHttp(Guard(resolver=SystemResolver(), allowlist=no_entries), uuid.uuid4())
    try:
        http = ReadOnlyHttp(guarded, f"https://{MIST_CLOUDS[args.cloud]}", token)
        return await probe(http, args.org, rate=args.rate)
    finally:
        await guarded.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description="The array-query probe (see the module's documentation).")
    parser.add_argument("--cloud", required=True, choices=sorted(MIST_CLOUDS))
    parser.add_argument("--org", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--rate", type=float, default=1.0, help="requests a second, at most")
    args = parser.parse_args()
    try:
        uuid.UUID(args.org)
    except ValueError:
        sys.exit("--org isn't an org id")
    token = Path(args.token_file).expanduser().read_text().strip()
    if not token:
        sys.exit("the token file is empty")
    print(json.dumps(asyncio.run(_run(args, token)), indent=1, sort_keys=True))


if __name__ == "__main__":
    main()
