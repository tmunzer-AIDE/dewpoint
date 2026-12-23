# SPDX-License-Identifier: Apache-2.0
"""The array-query probe (`tests/probes/mist_query_arrays.py`), offline: it asks the user MAC search for two labels,
once comma-joined and once as a repeated key, and says how Mist read each from what came back; it sends GET only, and
its report holds counts and readings, never a label, a MAC or the token."""

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.plugins.mist.fakes import FakeHttp, Reply, Sent
from tests.probes import mist_query_arrays, mist_smoke

ORG = "9777c1a0-6ef6-11e6-8bbf-02e208b2d34f"
BASE = "https://api.mist.com"
TOKEN = "tok-" + "z" * 60
PATH = f"/api/v1/orgs/{ORG}/usermacs/search"
MACS = [
    {"mac": "5684dae9ac01", "labels": ["printer-LABEL", "floor1-LABEL"]},
    {"mac": "5684dae9ac02", "labels": ["printer-LABEL"]},
    {"mac": "5684dae9ac03", "labels": ["floor1-LABEL"]},
    {"mac": "5684dae9ac04", "labels": ["camera-LABEL"]},
    {"mac": "5684dae9ac05"},
]


def asked(sent: Sent) -> list[str]:
    """The labels a request asks for, as (comma-joined or repeated) its `labels` values came."""
    params = sent.params or {}
    found = params.get("labels")
    if found is None:
        return parse_qs(urlsplit(sent.url).query).get("labels", [])
    return list(found) if isinstance(found, list) else [found]


def mist(reads: dict[str, str]) -> Any:
    """A Mist whose search reads a comma-joined value and a repeated key as `reads` says: any, all, first, last,
    unfiltered, or an HTTP status."""

    def script(sent: Sent) -> Reply:
        assert sent.method == "GET" and sent.url.split("?", 1)[0] == BASE + PATH
        values = asked(sent)
        if not values:
            return Reply(200, {"results": MACS, "total": len(MACS), "limit": 1000})
        if len(values) == 1 and "," not in values[0]:
            labels, how = values, "any"
        elif len(values) == 1:
            labels, how = values[0].split(","), reads["comma"]
        else:
            labels, how = values, reads["repeated"]
        if how.isdigit():
            return Reply(int(how), {"detail": "refused"})
        keep = {
            "any": lambda m: bool(set(m.get("labels", [])) & set(labels)),
            "all": lambda m: set(labels) <= set(m.get("labels", [])),
            "first": lambda m: labels[0] in m.get("labels", []),
            "last": lambda m: labels[-1] in m.get("labels", []),
            "unfiltered": lambda m: True,
            "literal": lambda m: ",".join(labels) in m.get("labels", []),
        }[how]
        results = [m for m in MACS if keep(m)]
        return Reply(200, {"results": results, "total": len(results), "limit": 1000})

    return script


async def probe(reads: dict[str, str]) -> tuple[dict[str, Any], FakeHttp]:
    inner = FakeHttp(mist(reads))
    report = await mist_query_arrays.probe(mist_smoke.ReadOnlyHttp(inner, BASE, TOKEN), ORG, rate=0)
    return report, inner


@pytest.mark.parametrize(
    ("reads", "comma", "repeated"),
    [
        ({"comma": "any", "repeated": "last"}, ["any"], ["last"]),
        ({"comma": "literal", "repeated": "any"}, ["nothing"], ["any"]),
        ({"comma": "all", "repeated": "all"}, ["all"], ["all"]),
        ({"comma": "unfiltered", "repeated": "first"}, ["unfiltered"], ["first"]),
        ({"comma": "400", "repeated": "any"}, [], ["any"]),
    ],
)
async def test_the_probe_says_how_each_encoding_was_read(
    reads: dict[str, str], comma: list[str], repeated: list[str]
) -> None:
    report, inner = await probe(reads)
    found = {e["encoding"]: e for e in report["encodings"]}
    assert found["single"]["reads_as"] == ["first"]  # the control: one label filters
    assert (found["comma"]["reads_as"], found["repeated"]["reads_as"]) == (comma, repeated)
    assert found["comma"]["status"] == (400 if reads["comma"] == "400" else 200)
    assert report["baseline"] == {"status": 200, "results": 5, "complete": True, "labels": 3}
    assert all(s.method == "GET" and s.json is None for s in inner.sent)
    sent = [asked(s) for s in inner.sent]
    assert [len(v) for v in sent] == [0, 1, 1, 2] and "," in sent[2][0] and "," not in sent[1][0]


async def test_the_report_holds_no_label_no_mac_and_no_token() -> None:
    report, _ = await probe({"comma": "any", "repeated": "any"})
    text = json.dumps(report)
    assert TOKEN not in text and "LABEL" not in text and "5684dae9" not in text
    assert report["operation"] == "searchOrgUserMacs" and report["parameter"] == "labels"
    assert "repeated key: any" in report["verdict"] and "comma-joined: any" in report["verdict"]


async def test_an_org_without_two_telling_labels_is_said_so_and_nothing_more_is_asked() -> None:
    inner = FakeHttp(lambda sent: Reply(200, {"results": [{"mac": "5684dae9ac01", "labels": ["only-LABEL"]}]}))
    report = await mist_query_arrays.probe(mist_smoke.ReadOnlyHttp(inner, BASE, TOKEN), ORG, rate=0)
    assert report["encodings"] == [] and "two labels" in report["verdict"] and len(inner.sent) == 1


async def test_a_refused_baseline_ends_the_probe() -> None:
    inner = FakeHttp(lambda sent: Reply(403, {"detail": "no"}))
    report = await mist_query_arrays.probe(mist_smoke.ReadOnlyHttp(inner, BASE, TOKEN), ORG, rate=0)
    assert report["baseline"]["status"] == 403 and report["encodings"] == [] and len(inner.sent) == 1
