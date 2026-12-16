"""Prowlarr: its request list (R1, nothing that reaches an indexer), projections and arguments."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds.prowlarr import PROWLARR, REQUESTS
from mcparr.outbound.rules import RequestNotAllowed

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:9696"

INDEXERS = [
    {
        "id": 1,
        "name": "Example Indexer",
        "protocol": "torrent",
        "privacy": "private",
        "enable": True,
        "priority": 25,
        "implementation": "Cardigann",
        "fields": [
            {"name": "username", "value": "fake-user-0000"},
            {"name": "password", "value": "********"},
            {"name": "cookie", "value": "fake-cookie-0000"},
        ],
        "indexerUrls": ["https://indexer.example.com/"],
        "infoLink": "https://wiki.example.com/",
    },
    {"id": 2, "name": "Other Indexer", "protocol": "usenet", "enable": False, "priority": 50},
]
STATUS = [
    {
        "indexerId": 1,
        "disabledTill": "2026-12-16T10:00:00Z",
        "mostRecentFailure": "2026-12-16T09:00:00Z",
        "initialFailure": "2026-12-16T08:00:00Z",
    }
]
HISTORY: dict[str, Any] = {
    "totalRecords": 2,
    "records": [
        {
            "id": 9,
            "indexerId": 1,
            "date": "2026-12-16T09:00:00Z",
            "eventType": "indexerQuery",
            "successful": False,
            "downloadId": "fake-download-id-0000",
            # As Prowlarr's API sends it: the data keys camelCase.
            "data": {
                "query": "example show apikey=fake-secret-9999",
                "queryType": "tvsearch",
                "source": "Sonarr user@example.com",
                "queryResults": "0",
                "elapsedTime": "1234",
                "host": "sonarr.internal.example",
                "url": "https://indexer.example.com/api?t=search&apikey=fake-api-key-7777",
                "infoUrl": "https://indexer.example.com/details/1?passkey=fake-passkey-8888",
            },
        },
        {
            "indexerId": 2,
            "date": "2026-12-16T08:00:00Z",
            "eventType": "releaseGrabbed",
            "successful": True,
            # PascalCase, as stored, is matched too.
            "data": {"GrabTitle": "Example.Show.S02E05.1080p", "DownloadClient": "fake-client"},
        },
    ],
}


async def test_the_request_list_is_exactly_these_reads() -> None:
    assert {(r.method, r.path) for r in REQUESTS.rules} == {
        ("GET", "/api/v1/system/status"),
        ("GET", "/api/v1/health"),
        ("GET", "/api/v1/indexer"),
        ("GET", "/api/v1/indexerstatus"),
        ("GET", "/api/v1/history"),
    }
    assert KINDS["prowlarr"] is PROWLARR


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/search?query=example"),  # a search of every indexer
        ("GET", "/api/v1/indexer/1"),
        ("GET", "/api/v1/indexer/1/newznab?t=caps"),  # reaches the indexer
        ("GET", "/api/v1/indexer/1/download?link=x"),
        ("GET", "/1/api?t=search"),
        ("GET", "/1/download?link=x"),
        ("POST", "/api/v1/indexer/test"),
        ("POST", "/api/v1/indexer/testall"),
        ("POST", "/api/v1/indexer/1/action/checkCaptcha"),
        ("POST", "/api/v1/command"),
        ("GET", "/api/v1/indexer/schema"),
        ("GET", "/api/v1/indexerstats"),
        ("GET", "/api/v1/indexer?apikey=x&extra=1"),
        ("GET", "/api/v1/history?page=1&sortKey=date&sortDirection=descending&indexerIds=1"),
    ],
)
async def test_nothing_that_reaches_an_indexer_is_allowed(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, BASE + path))


async def test_indexers_show_their_stored_state_and_never_their_settings() -> None:
    answers = {"/api/v1/indexer": INDEXERS, "/api/v1/indexerstatus": STATUS}
    output, context = await call(PROWLARR, "prowlarr_indexers", answers)
    assert [r.url.path for r in context.sent] == ["/api/v1/indexer", "/api/v1/indexerstatus"]
    assert {r.headers["X-Api-Key"] for r in context.sent} == {FAKE_KEY}
    first, second = output.model_dump()["items"]
    assert (first["enabled"], first["priority"], first["privacy"]) == (True, 25, "private")
    assert first["disabled_until"] == "2026-12-16T10:00:00Z"
    assert (second["enabled"], second["most_recent_failure"]) == (False, None)
    body = dumped(output)
    for leaked in ("fake-user", "fake-cookie", "indexer.example.com", "wiki", "Cardigann"):
        assert leaked not in body


async def test_history_keeps_only_safe_data_and_names_the_indexer() -> None:
    answers = {"/api/v1/history": HISTORY, "/api/v1/indexer": INDEXERS}
    output, context = await call(
        PROWLARR, "prowlarr_history", answers, {"event": "indexerQuery", "limit": 2}
    )
    params = context.sent[0].url.params
    assert (params["eventType"], params["pageSize"], params["sortDirection"]) == (
        "2",
        "2",
        "descending",
    )
    query, grab = output.model_dump()["items"]
    assert query["indexer"] == "<<untrusted:prowlarr.indexer.name>>Example Indexer<</>>"
    assert (query["query_type"], query["results"], query["elapsed_ms"]) == ("tvsearch", 0, 1234.0)
    assert query["successful"] is False
    assert query["query"].startswith("<<untrusted:prowlarr.history.query>>example show apikey=")
    assert query["source"].startswith("<<untrusted:prowlarr.history.source>>Sonarr ")
    assert (
        grab["release"] == "<<untrusted:prowlarr.history.grab_title>>Example.Show.S02E05.1080p<</>>"
    )
    body = dumped(output)
    for leaked in ("fake-api-key-7777", "fake-passkey-8888", "192.0.2.30", "indexer.example.com"):
        assert leaked not in body
    for leaked in ("fake-download-id", "fake-client", "fake-secret-9999", "user@example.com"):
        assert leaked not in body
    for leaked in ("sonarr.internal.example",):
        assert leaked not in body


async def test_odd_data_values_are_dropped() -> None:
    odd = {
        "records": [
            {
                "indexerId": 99,
                "data": {"QueryResults": "-1", "ElapsedTime": "1e9", "QueryType": "a b<"},
            },
            {"data": "not a mapping"},
        ]
    }
    output, _ = await call(
        PROWLARR, "prowlarr_history", {"/api/v1/history": odd, "/api/v1/indexer": []}
    )
    first, second = output.model_dump()["items"]
    for key in ("results", "elapsed_ms", "query_type", "indexer"):
        assert first[key] is None, key
    assert second["query"] is None


async def test_status_reads_version_and_health() -> None:
    answers = {
        "/api/v1/system/status": {"version": "1.30.2.4939", "appData": "/config"},
        "/api/v1/health": [
            {"source": "IndexerStatusCheck", "type": "warning", "message": "1 down"}
        ],
    }
    output, _ = await call(PROWLARR, "prowlarr_status", answers)
    data = output.model_dump()
    assert data["version"] == "1.30.2.4939"
    assert "/config" not in dumped(output)


@pytest.mark.parametrize("arguments", [{"event": "search"}, {"limit": 0}, {"instance": "../x"}])
async def test_bad_arguments_are_refused(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        tool(PROWLARR, "prowlarr_history").input_model.model_validate_json(json.dumps(arguments))
