"""Maintainerr: its request list (R1; mutating and outbound GETs refused), projections, due."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from kind_harness import call, dumped
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds import maintainerr as mt
from mcparr.kinds.maintainerr import MAINTAINERR, REQUESTS
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:6246"
LEAKY = "user@example.com 192.0.2.77 http://203.0.113.5/x?X-Plex-Token=fakeplextoken0000"
OVERLAY = "/api/collections/overlay-data"


def item(**fields: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "collectionId": 1,
        "mediaServerId": "4348",
        "tmdbId": None,
        "tvdbId": None,
        "addDate": "2026-11-01T05:00:00.000Z",
        "image_path": f"http://203.0.113.5/poster?{LEAKY}",
        "isManual": False,
        "includedByRule": True,
        "manualMembershipSource": None,
        "sizeBytes": 123456789,
        "ruleEvaluationFailed": False,
        **fields,
    }


def collection(**fields: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "mediaServerId": "fake-collection-0000",
        "mediaServerType": "plex",
        "libraryId": "1",
        "title": "Old films",
        "description": f"about {LEAKY}",
        "isActive": True,
        "arrAction": 0,
        "deleteAfterDays": 30,
        "manualCollection": False,
        "manualCollectionName": f"name {LEAKY}",
        "type": "movie",
        "keepLogsForMonths": 6,
        "addDate": "2026-01-01T00:00:00.000Z",
        "radarrSettingsId": 1,
        "sonarrSettingsId": None,
        "totalSizeBytes": 999,
        "media": [],
        "mediaCount": 0,
        **fields,
    }


FILMS = collection(
    media=[
        item(id=11, tmdbId=603),
        item(id=12, tmdbId=604, addDate="2026-10-01T05:00:00.000Z", ruleEvaluationFailed=True),
        item(
            id=13,
            tmdbId=605,
            addDate="2026-10-15T05:00:00.000Z",
            ruleEvaluationFailed=True,
            manualMembershipSource="user",
        ),
    ]
)
SHOWS = collection(
    id=2,
    title=f"Shows {LEAKY}",
    type="show",
    libraryId="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
    arrAction=7,  # change_quality_profile: due at once, whatever window is stored
    deleteAfterDays=90,
    media=[
        item(
            id=21,
            collectionId=2,
            tvdbId=81189,
            mediaServerId="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
            addDate="2026-12-01T05:00:00.000Z",
        )
    ],
)
INACTIVE = collection(id=3, title="Paused", isActive=False, deleteAfterDays=10, media=[item()])
NOTHING = collection(id=4, title="Watch only", arrAction=4, media=[item()])
NO_WINDOW = collection(id=5, title="No window", arrAction=1, deleteAfterDays=None, media=[item()])
COLLECTIONS = [FILMS, SHOWS, INACTIVE, NOTHING, NO_WINDOW]


def answers(found: object = COLLECTIONS) -> dict[str, object]:
    return {OVERLAY: found}


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_exactly_these_reads() -> None:
    assert {
        (r.method, r.path, tuple(r.fixed_query.items()), tuple(r.free_query))
        for r in REQUESTS.rules
    } == {
        ("GET", "/api/settings/version", (), ()),
        ("GET", "/api/collections/overlay-data", (), ()),
    }


@pytest.mark.parametrize(
    "target",
    [
        "/api/collections",  # can ask the media server and TMDB or TVDB
        "/api/collections/activate/1",  # GETs that change the media server's collections
        "/api/collections/deactivate/1",
        "/api/collections/overlay-data?libraryId=1",
        "/api/collections/overlay-data?typeId=movie",
        "/api/collections/media/1/content/1",
        "/api/collections/exclusions/1/content/1",
        "/api/collections/collection/1",
        "/api/collections/handle",
        "/api/app/status",  # asks GitHub for updates
        "/api/app/releases",
        "/api/settings",
        "/api/settings/database/download",
        "/api/settings/api/generate",
        "/api/settings/version?x=1",
        "/api/health",
        "/api/rules",
        "/",
    ],
)
def test_any_other_request_is_refused(target: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


def test_a_write_is_refused() -> None:
    for method in ("POST", "PUT", "DELETE"):
        with pytest.raises(RequestNotAllowed):
            REQUESTS.match(httpx.Request(method, f"{BASE}{OVERLAY}"))


async def test_no_credential_is_sent() -> None:
    _, context = await call(MAINTAINERR, "maintainerr_collections", answers())
    [request] = context.sent
    assert request.url.path == OVERLAY
    assert request.url.query == b""
    for header in ("authorization", "x-api-key", "cookie"):
        assert header not in request.headers


def test_the_kind_is_registered_without_a_credential() -> None:
    assert KINDS["maintainerr"] is MAINTAINERR
    assert MAINTAINERR.schema.credential_parts == frozenset()
    assert [t.name for t in MAINTAINERR.tools] == ["maintainerr_collections", "maintainerr_pending"]


# --- the probe -----------------------------------------------------------------------------------


async def run_probe(body: bytes, status: int = 200) -> str | None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(status, content=body, headers={"content-type": "text/html"})

    client = ServiceClient(
        "main",
        BASE,
        MAINTAINERR.narrowed(MAINTAINERR.probe_requests),
        transport=httpx.MockTransport(answer),
    )
    assert MAINTAINERR.probe is not None
    try:
        return (await MAINTAINERR.probe(client)).version
    finally:
        await client.aclose()
        assert sent == ["/api/settings/version"]


@pytest.mark.parametrize(
    ("body", "version"),
    [
        (b"3.34.0", "3.34.0"),
        (b"3.34.0\n", "3.34.0"),
        (b"2.19.0-beta.1", "2.19.0-beta.1"),
        (b"0.0.0", None),
    ],
)
async def test_the_probe_reads_the_plain_text_version(body: bytes, version: str | None) -> None:
    assert await run_probe(body) == version


@pytest.mark.parametrize(
    "body",
    [
        b"<!DOCTYPE html><html><body>Maintainerr</body></html>",  # its web page, not the API
        b"",
        b'"3.34.0"',
        b"3.34.0 " + b"x" * 64,
        "3.34.0é".encode(),
        b"\xff\xfe",
        b"3.34.0" + b" " * 100 + b"\xff",
    ],
)
async def test_an_answer_that_is_not_a_version_fails_the_probe(body: bytes) -> None:
    with pytest.raises(ToolError, match="not in the expected shape"):
        await run_probe(body)


async def test_a_failing_probe_fails() -> None:
    with pytest.raises(Exception, match="HTTP 503"):
        await run_probe(b"", status=503)


# --- maintainerr_collections ---------------------------------------------------------------------


async def test_collections_are_projected_without_free_text_ids_or_settings() -> None:
    output, _ = await call(MAINTAINERR, "maintainerr_collections", answers())
    assert isinstance(output, mt.Collections)
    films, shows, inactive, nothing, no_window = output.collections
    assert films.title == "<<untrusted:maintainerr.collection.title>>Old films<</>>"
    assert (films.collection_id, films.type, films.library_id, films.active) == (
        1,
        "movie",
        "1",
        True,
    )
    assert (films.action, films.delete_after_days, films.scheduled, films.items) == (
        "delete",
        30,
        True,
        3,
    )
    assert films.created == "2026-01-01T00:00:00Z"
    assert (shows.action, shows.scheduled, shows.library_id) == (
        "change_quality_profile",
        True,
        "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
    )
    assert (inactive.active, inactive.scheduled) == (False, False)
    assert (nothing.action, nothing.scheduled) == ("do_nothing", False)
    assert (no_window.action, no_window.delete_after_days, no_window.scheduled) == (
        "unmonitor_delete_all",
        None,
        False,
    )
    assert output.more_collections is False
    text = dumped(output)
    for secret in (
        "example.com",
        "192.0.2",
        "203.0.113",
        "fakeplextoken",
        "fake-collection",
        "about",
        "999",
    ):
        assert secret not in text, secret
    assert "Old films" in output.text()
    assert "delete after 30 days" in output.text()
    assert "not scheduled" in output.text()


async def test_collections_are_bounded_by_the_limit_and_read_on_with_the_offset() -> None:
    # With no limit a client gets what it always got: up to MAX_COLLECTIONS.
    assert mt.CollectionsInput.model_fields["limit"].default == mt.MAX_COLLECTIONS == 200
    output, _ = await call(MAINTAINERR, "maintainerr_collections", answers(), {"limit": 2})
    assert isinstance(output, mt.Collections)
    assert (len(output.collections), output.more_collections, output.truncated) == (2, True, True)
    assert output.total == 5
    output, _ = await call(MAINTAINERR, "maintainerr_collections", answers(), {"limit": 5})
    assert isinstance(output, mt.Collections)
    assert (len(output.collections), output.more_collections) == (5, False)
    last, _ = await call(
        MAINTAINERR, "maintainerr_collections", answers(), {"limit": 2, "offset": 4}
    )
    assert isinstance(last, mt.Collections)
    assert (len(last.collections), last.more_collections, last.total) == (1, False, 5)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"type": "album"}, (None, "delete")),
        ({"type": 3}, (None, "delete")),
        ({"arrAction": 8}, ("movie", None)),
        ({"arrAction": -1}, ("movie", None)),
        ({"arrAction": "0"}, ("movie", None)),
        ({"arrAction": True}, ("movie", None)),
    ],
)
async def test_values_out_of_range_are_dropped(
    fields: dict[str, Any], expected: tuple[Any, Any]
) -> None:
    found = collection(**fields)
    output, _ = await call(MAINTAINERR, "maintainerr_collections", answers([found]))
    assert isinstance(output, mt.Collections)
    [only] = output.collections
    assert (only.type, only.action) == expected


def test_every_action_has_its_name() -> None:
    assert [mt._action(n) for n in range(8)] == [
        "delete",
        "unmonitor_delete_all",
        "unmonitor_delete_existing",
        "unmonitor",
        "do_nothing",
        "delete_show_if_empty",
        "unmonitor_show_if_empty",
        "change_quality_profile",
    ]


# --- maintainerr_pending -------------------------------------------------------------------------


async def test_pending_items_are_soonest_first_as_the_worker_computes_them() -> None:
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers())
    assert isinstance(output, mt.Pending)
    assert [(i.tmdb_id, i.tvdb_id, i.due) for i in output.items] == [
        (605, None, "2026-11-14T05:00:00Z"),  # added by hand: kept though its evaluation failed
        (603, None, "2026-12-01T05:00:00Z"),
        (None, 81189, "2026-12-01T05:00:00Z"),  # a quality-profile change is due when added
    ]
    first, _, show = output.items
    assert first.collection == "<<untrusted:maintainerr.collection.title>>Old films<</>>"
    assert (first.collection_id, first.action, first.type) == (1, "delete", "movie")
    assert (first.media_server_id, first.added) == ("4348", "2026-10-15T05:00:00Z")
    assert (show.action, show.type, show.media_server_id) == (
        "change_quality_profile",
        "show",
        "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
    )
    assert (output.total, output.returned, output.truncated) == (3, 3, False)
    assert (output.skipped_items, output.unscheduled_collections) == (1, 3)
    text = dumped(output)
    for secret in ("example.com", "192.0.2", "203.0.113", "fakeplextoken", "poster", "123456789"):
        assert secret not in text, secret
    assert "2026-11-14T05:00:00Z: delete movie tmdb 605" in output.text()


async def test_pending_of_one_collection_and_paged() -> None:
    output, _ = await call(
        MAINTAINERR, "maintainerr_pending", answers(), {"collection_id": 1, "limit": 1}
    )
    assert isinstance(output, mt.Pending)
    assert [i.tmdb_id for i in output.items] == [605]
    assert (output.collection_id, output.total, output.returned, output.truncated) == (
        1,
        2,
        1,
        True,
    )
    assert output.unscheduled_collections == 0


async def test_pending_of_an_unknown_collection_is_empty() -> None:
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers(), {"collection_id": 99})
    assert isinstance(output, mt.Pending)
    assert (output.total, output.items, output.unscheduled_collections) == (0, [], 0)


@pytest.mark.parametrize(
    "fields",
    [
        {"isActive": "true"},
        {"isActive": None},
        {"arrAction": 9},
        {"arrAction": None},
        {"deleteAfterDays": -1},
        {"deleteAfterDays": 36501},
        {"deleteAfterDays": "30"},
        {"deleteAfterDays": 1.5},
    ],
)
async def test_a_collection_the_worker_would_not_handle_is_unscheduled(
    fields: dict[str, Any],
) -> None:
    found = collection(media=[item()], **fields)
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers([found]))
    assert isinstance(output, mt.Pending)
    assert (output.total, output.unscheduled_collections) == (0, 1)


@pytest.mark.parametrize(
    ("days", "due"), [(0, "2026-11-01T05:00:00Z"), (36500, "2126-10-08T05:00:00Z")]
)
async def test_the_window_bounds(days: int, due: str) -> None:
    found = collection(deleteAfterDays=days, media=[item()])
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers([found]))
    assert isinstance(output, mt.Pending)
    assert [i.due for i in output.items] == [due]


async def test_a_due_time_past_the_year_9999_is_none_not_an_error() -> None:
    # #59: the window added to a date near the end of the calendar overflowed.
    found = collection(
        deleteAfterDays=30,
        media=[item(tmdbId=1, addDate="9999-12-31T00:00:00.000Z"), item(tmdbId=2)],
    )
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers([found]))
    assert isinstance(output, mt.Pending)
    assert [(i.tmdb_id, i.due) for i in output.items] == [
        (2, "2026-12-01T05:00:00Z"),
        (1, None),
    ]
    assert output.items[1].added is not None


async def test_a_quality_profile_change_is_shown_as_at_once() -> None:
    # #59: the worker changes the profile without waiting for deleteAfterDays.
    found = collection(arrAction=7, deleteAfterDays=90, media=[item()])
    output, _ = await call(MAINTAINERR, "maintainerr_collections", answers([found]))
    assert isinstance(output, mt.Collections)
    assert "change_quality_profile at once" in output.text()
    assert "after 90 days" not in output.text()


async def test_an_item_without_a_readable_date_is_last_with_no_due_time() -> None:
    found = collection(
        media=[item(tmdbId=1, addDate="someday"), item(tmdbId=2), item(tmdbId=3, addDate=None)]
    )
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers([found]))
    assert isinstance(output, mt.Pending)
    assert [(i.tmdb_id, i.due) for i in output.items] == [
        (2, "2026-12-01T05:00:00Z"),
        (1, None),
        (3, None),
    ]
    assert "?: delete" in output.text()


async def test_an_item_marked_manual_is_kept_when_its_evaluation_failed() -> None:
    found = collection(
        media=[
            item(tmdbId=1, ruleEvaluationFailed=True, isManual=True),
            item(tmdbId=2, ruleEvaluationFailed=True, isManual="yes"),
            item(tmdbId=3, ruleEvaluationFailed="yes"),
        ]
    )
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers([found]))
    assert isinstance(output, mt.Pending)
    assert [i.tmdb_id for i in output.items] == [1, 3]
    assert output.skipped_items == 1


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"tmdbId": 0}, (None, None)),
        ({"tmdbId": -5}, (None, None)),
        ({"tmdbId": "603"}, (None, None)),
        ({"tmdbId": 2**53}, (None, None)),
        ({"mediaServerId": "../4348"}, (None, None)),
        ({"mediaServerId": "x" * 65}, (None, None)),
        ({"tmdbId": 2**53 - 1, "mediaServerId": "x" * 64}, (2**53 - 1, "x" * 64)),
    ],
)
async def test_item_ids_are_checked(fields: dict[str, Any], expected: tuple[Any, Any]) -> None:
    found = collection(media=[item(**fields)])
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers([found]))
    assert isinstance(output, mt.Pending)
    [only] = output.items
    if "mediaServerId" in fields:
        assert only.media_server_id == expected[1]
    if "tmdbId" in fields:
        assert only.tmdb_id == expected[0]


@pytest.mark.parametrize(
    "arguments",
    [
        {"collection_id": 0},
        {"collection_id": -1},
        {"collection_id": 2**31},
        {"collection_id": "1"},
        {"limit": 0},
        {"limit": 501},
    ],
)
async def test_pending_arguments_are_closed(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await call(MAINTAINERR, "maintainerr_pending", answers(), arguments)


# --- shapes --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["maintainerr_collections", "maintainerr_pending"])
@pytest.mark.parametrize("answer", [{}, "x", True, [1], [[]]])
async def test_an_answer_out_of_shape_is_an_error(name: str, answer: object) -> None:
    with pytest.raises(ToolError):
        await call(MAINTAINERR, name, answers(answer))


@pytest.mark.parametrize("media", [None, {}, "x", [1]])
async def test_media_out_of_shape_in_a_scheduled_collection_is_an_error(media: object) -> None:
    with pytest.raises(ToolError):
        await call(MAINTAINERR, "maintainerr_pending", answers([collection(media=media)]))


async def test_media_out_of_shape_counts_no_items_in_the_list_of_collections() -> None:
    output, _ = await call(
        MAINTAINERR, "maintainerr_collections", answers([collection(media=None)])
    )
    assert isinstance(output, mt.Collections)
    assert output.collections[0].items == 0


async def test_no_collections() -> None:
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answers([]))
    assert isinstance(output, mt.Pending)
    assert (output.total, output.items, output.skipped_items, output.unscheduled_collections) == (
        0,
        [],
        0,
        0,
    )


@pytest.mark.parametrize("name", ["maintainerr_collections", "maintainerr_pending"])
async def test_an_empty_answer_is_an_error(name: str) -> None:
    """On a failure Maintainerr's service returns ``undefined``: a 200 with no body."""
    with pytest.raises(ToolError, match="not JSON"):
        await call(MAINTAINERR, name, {OVERLAY: lambda _: httpx.Response(200, content=b"")})


@pytest.mark.parametrize("library", [f"1 {LEAKY}", "1/../2", "x" * 65, 1])
async def test_a_library_id_out_of_shape_is_dropped(library: object) -> None:
    output, _ = await call(
        MAINTAINERR, "maintainerr_collections", answers([collection(libraryId=library)])
    )
    assert isinstance(output, mt.Collections)
    assert output.collections[0].library_id is None
