"""ReadMeABook: its request list (R1; no Audible, Prowlarr, download-client or writing request), the
token in a header, and the request projection (R4, R5)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds import readmeabook as rm
from mcparr.kinds.readmeabook import READMEABOOK, REQUESTS
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:3030"
LEAKY = "user@example.com 192.0.2.77 http://203.0.113.5/x?apikey=fake-api-key-6666"
LIST = "/api/requests"
VERSION = "/api/version"
FIRST = "0b6f1c2e-6a59-4c1d-9b0e-2f4d8a1c3e5f"
SECOND = "5d7e9f10-1a2b-4c3d-8e4f-506172839405"


def book(**fields: Any) -> dict[str, Any]:
    return {
        "id": "a1b2c3d4-0000-4000-8000-000000000001",
        "audibleAsin": "B000FAKE01",
        "title": "Example Book",
        "author": "Example Author",
        "narrator": "Example Narrator",
        "series": "Example Series",
        "status": "requested",
        "filePath": None,
        "plexGuid": "plex://album/fake-0000",
        "absItemId": "fake-abs-0000",
        "libraryAsin": None,
        "coverArtUrl": "https://203.0.113.9/cover.jpg",
        "description": "A story.",
        **fields,
    }


def request(**fields: Any) -> dict[str, Any]:
    return {
        "id": FIRST,
        "userId": "u-0001",
        "audiobookId": "a1b2c3d4-0000-4000-8000-000000000001",
        "status": "downloading",
        "progress": 42,
        "priority": 0,
        "errorMessage": f"client said {LEAKY}",
        "selectedTorrent": {"title": "x", "downloadUrl": "http://203.0.113.5/dl?passkey=fake"},
        "searchAttempts": 1,
        "downloadAttempts": 1,
        "importAttempts": 0,
        "createdAt": "2026-12-10T08:00:00.000Z",
        "updatedAt": "2026-12-10T09:30:00.000Z",
        "completedAt": None,
        "type": "audiobook",
        "customSearchTerms": "example book unabridged",
        "audiobook": book(),
        "user": {"id": "u-0001", "plexUsername": "viewer-plex"},
        "downloadAvailable": False,
        **fields,
    }


EBOOK = request(
    id=SECOND,
    type="ebook",
    status="available",
    progress=100,
    createdAt="2026-12-01T08:00:00+00:00",
    completedAt="2026-12-02T08:00:00.000Z",
    audiobook=book(title=f"Other {LEAKY}", author="Second Author"),
)
COUNTS = {"all": 14, "active": 3, "waiting": 2, "completed": 7, "failed": 1, "cancelled": 1}
LISTED = {
    "success": True,
    "requests": [request(), EBOOK],
    "nextCursor": SECOND,
    "counts": COUNTS,
    "count": 2,
}


def answers(**overrides: object) -> dict[str, object]:
    return {LIST: LISTED, **overrides}


def fenced(field: str, value: str) -> str:
    return f"<<untrusted:readmeabook.{field}>>{value}<</>>"


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_exactly_these_reads() -> None:
    assert {
        (r.method, r.path, tuple(r.fixed_query.items()), tuple(sorted(r.free_query)))
        for r in REQUESTS.rules
    } == {
        ("GET", "/api/version", (), ()),
        ("GET", "/api/requests", (), ("cursor", "status", "take", "type")),
    }


@pytest.mark.parametrize(
    "target",
    [
        "/api/health",  # its error answer quotes the database's error
        "/api/auth/me",  # the user's email
        "/api/audiobooks/search?q=x",  # Audible
        "/api/audiobooks/B000FAKE01",
        "/api/audiobooks/popular",
        "/api/authors/x",
        "/api/admin/downloads/active",  # asks the download clients
        "/api/admin/settings/prowlarr/indexers",  # asks Prowlarr
        "/api/admin/requests",
        "/api/admin/requests/recent",
        "/api/admin/metrics",
        "/api/requests/" + FIRST,
        "/api/requests?take=5&myOnly=true",
        "/api/requests?take=5&cursor=" + FIRST + "&skip=3",
        "/api/requests?limit=5",
        "/api/requests?take=5&apikey=x",
        "/api/version?x=1",
        "/api/setup/status",
    ],
)
def test_any_other_request_is_refused(target: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/requests"),  # creates a request, which starts a search
        ("POST", f"/api/requests/{FIRST}/cancel"),
        ("POST", f"/api/admin/requests/{FIRST}/approve"),
        ("POST", f"/api/requests/{FIRST}/manual-search"),
        ("DELETE", f"/api/requests/{FIRST}"),
        ("PATCH", f"/api/requests/{FIRST}"),
    ],
)
def test_a_write_is_refused(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, f"{BASE}{path}"))


async def test_the_token_goes_in_a_bearer_header() -> None:
    _, context = await call(READMEABOOK, "readmeabook_requests", answers())
    [sent] = context.sent
    assert sent.headers["Authorization"] == f"Bearer {FAKE_KEY}"
    assert FAKE_KEY not in str(sent.url)


def test_the_kind_is_registered() -> None:
    assert KINDS["readmeabook"] is READMEABOOK
    assert READMEABOOK.schema.credential_parts == frozenset({"api_key"})
    assert READMEABOOK.schema.required_parts == frozenset({"api_key"})
    assert [t.name for t in READMEABOOK.tools] == ["readmeabook_requests"]
    assert READMEABOOK.tools[0].requests == ("requests",)


# --- the probe -----------------------------------------------------------------------------------


def make_client(answer: httpx.MockTransport) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        READMEABOOK.narrowed(READMEABOOK.probe_requests),
        headers=READMEABOOK.headers({"api_key": FAKE_KEY}),
        transport=answer,
    )


def version(full: object) -> dict[str, object]:
    return {"version": f"v{full}", "fullVersion": full, "commit": "abc1234", "buildDate": "x"}


async def run_probe(version_answer: object) -> tuple[str | None, list[str]]:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url).removeprefix(BASE))
        return httpx.Response(200, json=version_answer if request.url.path == VERSION else LISTED)

    client = make_client(httpx.MockTransport(answer))
    assert READMEABOOK.probe is not None
    try:
        found = (await READMEABOOK.probe(client)).version
    finally:
        await client.aclose()
    return found, sent


async def test_the_probe_reads_the_version_then_tests_the_token() -> None:
    found, sent = await run_probe(version("1.4.0"))
    assert found == "1.4.0"
    assert sent == [VERSION, "/api/requests?take=1"]


@pytest.mark.parametrize("full", ["unknown", None, 3, "1.4.0; rm -rf /", "x" * 41])
async def test_an_unset_or_odd_version_is_unknown(full: object) -> None:
    found, _ = await run_probe(version(full))
    assert found is None


@pytest.mark.parametrize(
    "answer",
    [
        lambda r: httpx.Response(401, json={"error": "Unauthorized"}),
        lambda r: httpx.Response(200, json=[]),
        lambda r: httpx.Response(200, json=version("1.4.0") if r.url.path == VERSION else []),
        lambda r: httpx.Response(
            403 if r.url.path == LIST else 200, json=version("1.4.0")
        ),  # the token is refused
    ],
)
async def test_a_bad_probe_fails(answer: Any) -> None:
    client = make_client(httpx.MockTransport(answer))
    assert READMEABOOK.probe is not None
    with pytest.raises((ToolError, ServiceError)):
        await READMEABOOK.probe(client)
    await client.aclose()


# --- readmeabook_requests ------------------------------------------------------------------------


async def test_requests_are_projected_without_users_errors_or_releases() -> None:
    output, context = await call(READMEABOOK, "readmeabook_requests", answers(), {"limit": 2})
    assert isinstance(output, rm.Requests)
    assert dict(context.sent[0].url.params) == {"take": "2"}
    first, ebook = output.requests
    assert first.model_dump() == {
        "request_id": FIRST,
        "type": "audiobook",
        "status": "downloading",
        "progress": 42,
        "title": fenced("request.title", "Example Book"),
        "author": fenced("request.author", "Example Author"),
        "created": "2026-12-10T08:00:00Z",
        "updated": "2026-12-10T09:30:00Z",
        "completed": None,
    }
    assert (ebook.request_id, ebook.type, ebook.status, ebook.progress) == (
        SECOND,
        "ebook",
        "available",
        100,
    )
    assert (ebook.created, ebook.completed) == ("2026-12-01T08:00:00Z", "2026-12-02T08:00:00Z")
    assert ebook.author == fenced("request.author", "Second Author")
    assert (output.total, output.returned, output.truncated) == (14, 2, True)
    assert output.counts.model_dump() == COUNTS
    out = dumped(output)
    for secret in (
        "viewer-plex",
        "u-0001",
        "user@example.com",
        "192.0.2.77",
        "203.0.113",
        "fake-api-key-6666",
        "passkey",
        "unabridged",
        "B000FAKE01",
        "plex://",
        "fake-abs-0000",
        "Example Narrator",
        "client said",
    ):
        assert secret not in out, secret
    assert output.text().splitlines() == [
        "readmeabook main: 2 of 14 requests",
        f"2026-12-10T08:00:00Z: audiobook {first.title} by {first.author} (downloading)",
        f"2026-12-01T08:00:00Z: ebook {ebook.title} by {ebook.author} (available)",
    ]


async def test_untrusted_titles_are_redacted_and_fenced() -> None:
    output, _ = await call(READMEABOOK, "readmeabook_requests", answers())
    assert isinstance(output, rm.Requests)
    title = output.requests[1].title
    assert title is not None
    assert title.startswith("<<untrusted:readmeabook.request.title>>Other ")
    for secret in ("user@example.com", "192.0.2.77", "fake-api-key-6666"):
        assert secret not in title


@pytest.mark.parametrize(
    ("arguments", "params", "total"),
    [
        ({}, {"take": "50"}, 14),
        ({"status": "failed"}, {"take": "50", "status": "failed"}, 2),  # more rows than its count
        (
            {"status": "waiting", "type": "ebook"},
            {"take": "50", "status": "waiting", "type": "ebook"},
            2,
        ),
        ({"type": "audiobook", "limit": 100}, {"take": "100", "type": "audiobook"}, 14),
    ],
)
async def test_the_filters_are_sent_and_the_total_is_their_group(
    arguments: dict[str, object], params: dict[str, str], total: int
) -> None:
    output, context = await call(READMEABOOK, "readmeabook_requests", answers(), arguments)
    assert isinstance(output, rm.Requests)
    assert dict(context.sent[0].url.params) == params
    assert output.total == total
    assert output.truncated  # the fixture's page names a next cursor


async def test_a_group_count_below_what_came_back_is_not_trusted() -> None:
    odd = {**LISTED, "nextCursor": None, "counts": {**COUNTS, "failed": 0}}
    output, _ = await call(
        READMEABOOK, "readmeabook_requests", answers(**{LIST: odd}), {"status": "failed"}
    )
    assert isinstance(output, rm.Requests)
    assert (output.total, output.returned, output.truncated) == (2, 2, False)


@pytest.mark.parametrize(
    "arguments",
    [
        {"limit": 0},
        {"limit": 101},
        {"status": "downloading"},  # a literal status, not a group: not on the closed list
        {"status": "active&myOnly=true"},
        {"type": "podcast"},
        {"cursor": "../admin"},
        {"cursor": FIRST + "x"},
        {"instance": "Main"},
    ],
)
async def test_arguments_outside_the_schema_are_refused(arguments: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await call(READMEABOOK, "readmeabook_requests", answers(), arguments)


async def test_odd_values_are_dropped() -> None:
    odd = request(
        id="../admin",
        type="podcast",
        status="downloading; DROP",
        progress=101,
        createdAt="yesterday",
        updatedAt=17,
        completedAt="2026-13-40T00:00:00Z",
        audiobook="not an object",
    )
    negative = request(id=FIRST.upper(), progress=-1, audiobook=book(title="", author=7))
    boolean = request(progress=True, status=None)
    data = {
        **LISTED,
        "requests": [odd, negative, boolean, "not a request", 3],
        "nextCursor": None,
        "counts": {"all": "14", "active": -1, "waiting": True, "completed": 7.0},
    }
    output, _ = await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: data}))
    assert isinstance(output, rm.Requests)
    assert len(output.requests) == 3
    first, second, third = output.requests
    assert first.model_dump() == {
        "request_id": None,
        "type": None,
        "status": None,
        "progress": None,
        "title": None,
        "author": None,
        "created": None,
        "updated": None,
        "completed": None,
    }
    assert (second.request_id, second.progress, second.title, second.author) == (
        None,
        None,
        None,
        None,
    )
    assert (third.progress, third.status) == (None, None)
    assert output.counts.model_dump() == {
        "all": None,
        "active": None,
        "waiting": None,
        "completed": None,
        "failed": None,
        "cancelled": None,
    }
    assert (output.total, output.returned, output.truncated) == (3, 3, False)


async def test_more_rows_than_asked_for_are_cut() -> None:
    many = {**LISTED, "requests": [request()] * 5}
    output, _ = await call(
        READMEABOOK, "readmeabook_requests", answers(**{LIST: many}), {"limit": 3}
    )
    assert isinstance(output, rm.Requests)
    assert output.returned == 3


@pytest.mark.parametrize("body", [[], {"requests": {}}, {"requests": None}])
async def test_an_answer_out_of_shape_fails_closed(body: object) -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: body}))


async def test_an_answer_that_is_not_json_fails_closed() -> None:
    with pytest.raises(ToolError, match="not JSON"):
        await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: b"<html>"}))


async def test_no_counts_leaves_the_total_to_the_rows() -> None:
    data = {"requests": [request()], "nextCursor": None}
    output, _ = await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: data}))
    assert isinstance(output, rm.Requests)
    assert (output.total, output.returned, output.truncated) == (1, 1, False)
    assert output.counts.all is None


@pytest.mark.parametrize("wrapped", [f"x{FIRST}", f"{FIRST}/..", f"../{FIRST}"])
async def test_an_id_must_be_a_whole_uuid(wrapped: str) -> None:
    data = {**LISTED, "requests": [request(id=wrapped)]}
    output, _ = await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: data}))
    assert isinstance(output, rm.Requests)
    assert output.requests[0].request_id is None


@pytest.mark.parametrize("counts", [[14], "14", 14])
async def test_counts_that_are_not_an_object_are_unknown(counts: object) -> None:
    data = {**LISTED, "counts": counts}
    output, _ = await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: data}))
    assert isinstance(output, rm.Requests)
    assert output.counts.all is None
    assert output.total == 2


async def test_a_cursor_is_sent_as_given_and_the_next_one_is_the_apps() -> None:
    output, context = await call(
        READMEABOOK, "readmeabook_requests", answers(), {"cursor": FIRST, "limit": 2}
    )
    assert isinstance(output, rm.Requests)
    assert dict(context.sent[0].url.params) == {"take": "2", "cursor": FIRST}
    assert (output.next_cursor, output.truncated) == (SECOND, True)
    last = {**LISTED, "nextCursor": None}
    output, _ = await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: last}))
    assert isinstance(output, rm.Requests)
    assert (output.next_cursor, output.truncated) == (None, False)
    # An answer's cursor that is no id leads nowhere and is not passed on.
    odd = {**LISTED, "nextCursor": "../admin"}
    output, _ = await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: odd}))
    assert isinstance(output, rm.Requests)
    assert output.next_cursor is None


async def test_a_cursor_the_app_no_longer_knows_leaves_nothing_to_read_on() -> None:
    stale = {**LISTED, "requests": [], "nextCursor": SECOND}
    output, _ = await call(
        READMEABOOK, "readmeabook_requests", answers(**{LIST: stale}), {"cursor": FIRST}
    )
    assert isinstance(output, rm.Requests)
    assert (output.returned, output.truncated, output.next_cursor) == (0, False, None)
    odd = {**LISTED, "nextCursor": "not-an-id"}
    output, _ = await call(READMEABOOK, "readmeabook_requests", answers(**{LIST: odd}))
    assert isinstance(output, rm.Requests)
    assert (output.truncated, output.next_cursor) == (False, None)
