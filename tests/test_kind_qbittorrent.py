"""qBittorrent: a login first, never retried once rejected (R1), and no passkey or path out (R4)."""

from __future__ import annotations

import gc
from typing import Any

import httpx
import pytest
from kind_harness import FAKE_PASSWORD, FAKE_SESSION, FAKE_USER, FakeContext, call, dumped, tool
from pydantic import ValidationError

from mcparr import download_code
from mcparr.kinds import KINDS
from mcparr.kinds import qbittorrent as qb
from mcparr.kinds.common import InstanceInput
from mcparr.kinds.qbittorrent import QBITTORRENT, REQUESTS, TorrentFilter, Torrents, probe, transfer
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed, build_request
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _warnings_not_yet_given() -> None:
    qb._warn_malformed.cache_clear()


BASE = "http://192.0.2.10:8080"
LOGIN = "/api/v2/auth/login"
PASSKEY = "0123456789abcdef0123456789abcdef"

TRANSFER = {
    "connection_status": "connected",
    "dht_nodes": 312,
    "dl_info_data": 123456789,
    "dl_info_speed": 2048,
    "dl_rate_limit": 0,
    "up_info_data": 98765432,
    "up_info_speed": 1024,
    "up_rate_limit": 512000,
}


def torrent(name: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": name,
        "hash": "8c212779b4abde7c6bc608063a0d008b7e40ce32",
        "magnet_uri": f"magnet:?xt=urn:btih:8c21&tr=https://tracker.example.org/{PASSKEY}/announce",
        "category": "tv",
        "state": "stalledUP",
        "progress": 1,
        "ratio": 1.52,
        "size": 1073741824,
        "seeding_time": 86400,
        "added_on": 1765000000,
        "completion_on": 1765003600,
        "last_activity": 1765090000,
        "tracker": f"https://tracker.example.org:443/{PASSKEY}/announce?passkey={PASSKEY}",
        "private": True,
        "save_path": "/data/torrents/tv",
        "download_path": "/data/incomplete",
        "content_path": "/data/torrents/tv/Show.S01E01",
        "root_path": "/data/torrents/tv/Show.S01E01",
        "comment": "uploaded by someone@example.com",
        "created_by": "mktorrent 1.1",
    }
    base.update(extra)
    return base


TORRENTS = [
    torrent("Show.S01E02.1080p"),
    torrent(
        "Film.2024.2160p",
        category="",
        state="downloading",
        progress=0.44,
        completion_on=-1,
        tracker="",
        private=None,
    ),
    torrent("Other.Thing", tracker="udp://open.example.net:1337/announce"),
]
CATEGORIES = {
    "tv": {"name": "tv", "savePath": "/data/torrents/tv"},
    "movies": {"name": "movies", "savePath": "/data/torrents/movies"},
}


INFO = "/api/v2/torrents/info"
COUNT = "/api/v2/torrents/count"


def listing(listed: object, count: bytes = b"3") -> dict[str, object]:
    return {INFO: listed, COUNT: count}


def info(sent: list[httpx.Request]) -> httpx.Request:
    [request] = [r for r in sent if r.url.path == INFO]
    return request


def paths(sent: list[httpx.Request]) -> list[str]:
    return [r.url.path for r in sent]


# --- the request list ---------------------------------------------------------------------------


def test_qbittorrent_is_registered() -> None:
    assert KINDS["qbittorrent"] is QBITTORRENT
    assert QBITTORRENT.schema.credential_parts == {"username", "password", "api_key"}
    assert QBITTORRENT.schema.required_parts == set()
    assert QBITTORRENT.schema.alternative_parts == (
        frozenset({"username", "password"}),
        frozenset({"api_key"}),
    )


def test_the_request_list_is_the_login_and_reads() -> None:
    assert [(r.method, r.path) for r in REQUESTS.rules] == [
        ("POST", LOGIN),
        ("GET", "/api/v2/app/version"),
        ("GET", "/api/v2/transfer/info"),
        ("GET", "/api/v2/torrents/info"),
        ("GET", "/api/v2/torrents/count"),
        ("GET", "/api/v2/torrents/categories"),
        ("GET", "/api/v2/log/main"),
        ("GET", "/api/v2/torrents/tags"),
    ]
    assert QBITTORRENT.login is not None
    assert QBITTORRENT.login.rule == "login"
    # Every client of qBittorrent holds the login, the probe's and each tool's included.
    assert [r.name for r in QBITTORRENT.narrowed(QBITTORRENT.probe_requests).rules] == [
        "login",
        "version",
    ]
    for spec in QBITTORRENT.tools:
        assert "login" in {r.name for r in QBITTORRENT.narrowed(spec.requests).rules}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v2/app/preferences"),
        ("POST", "/api/v2/app/setPreferences"),
        ("POST", "/api/v2/auth/logout"),
        ("GET", "/api/v2/sync/maindata"),
        ("GET", "/api/v2/torrents/properties"),
        ("GET", "/api/v2/torrents/trackers"),
        ("POST", "/api/v2/torrents/delete"),
        ("POST", "/api/v2/torrents/stop"),
        ("POST", "/api/v2/torrents/pause"),
        ("POST", "/api/v2/torrents/setCategory"),
        ("POST", "/api/v2/torrents/reannounce"),
        ("POST", "/api/v2/search/start"),
        ("GET", "/api/v2/rss/items"),
        ("GET", "/api/v2/log/peers"),
        ("GET", "/api/v2/log/main?last_known_id=3"),
        ("POST", "/api/v2/log/main"),
        ("GET", "/api/v2/torrents/info?sort=added_on&reverse=true&hashes=abc"),
        ("GET", "/api/v2/torrents/info?sort=name&reverse=true"),
        ("GET", "/api/v2/torrents/info?sort=added_on&reverse=true&includeTrackers=true"),
        ("GET", "/api/v2/auth/login"),
    ],
)
def test_no_write_search_or_preferences_route_is_on_the_list(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, f"{BASE}{path}"))


def test_the_torrent_list_is_pinned_newest_first() -> None:
    request = build_request(
        REQUESTS, "torrents", BASE, query={"filter": "seeding", "category": "tv"}
    )
    assert dict(request.url.params) == {
        "sort": "added_on",
        "reverse": "true",
        "filter": "seeding",
        "category": "tv",
    }
    for extra in ({"hashes": "abc"}, {"includeTrackers": "true"}, {"sort": "name"}):
        with pytest.raises((RequestNotAllowed, ValueError)):
            build_request(REQUESTS, "torrents", BASE, query=extra)


# --- the login ------------------------------------------------------------------------------------


async def test_a_tool_logs_in_then_reads_with_the_session() -> None:
    output, context = await call(
        QBITTORRENT, "qbittorrent_transfer", {"/api/v2/transfer/info": TRANSFER}
    )
    assert paths(context.sent) == [LOGIN, "/api/v2/transfer/info"]
    login, read = context.sent
    assert login.method == "POST"
    assert httpx.QueryParams(login.content.decode()) == httpx.QueryParams(
        {"username": FAKE_USER, "password": FAKE_PASSWORD}
    )
    assert read.headers["cookie"] == f"SID={FAKE_SESSION}"
    assert FAKE_PASSWORD not in dumped(output)


# --- the API key (5.2 and later) -----------------------------------------------------------------

FAKE_API_KEY = "qbt_fakefakefakefakefakefakefake"


async def test_an_api_key_is_sent_as_a_bearer_token_and_nothing_logs_in() -> None:
    output, context = await call(
        QBITTORRENT,
        "qbittorrent_transfer",
        {"/api/v2/transfer/info": TRANSFER},
        credentials={"api_key": FAKE_API_KEY},
    )
    assert paths(context.sent) == ["/api/v2/transfer/info"]
    [read] = context.sent
    assert read.headers["authorization"] == f"Bearer {FAKE_API_KEY}"
    assert "cookie" not in read.headers
    assert FAKE_API_KEY not in dumped(output)


async def test_a_login_sends_no_bearer_token() -> None:
    _, context = await call(
        QBITTORRENT, "qbittorrent_transfer", {"/api/v2/transfer/info": TRANSFER}
    )
    assert all("authorization" not in request.headers for request in context.sent)


@pytest.mark.parametrize(
    "key",
    [
        "fake-api-key-0000",
        "qbt_short",
        FAKE_API_KEY + "x",
        "qbt_fakefakefakefakefakefake\r\nX: y",
        "qbt_fakefakefakefakefakefak!",
    ],
)
async def test_a_key_not_shaped_as_qbittorrent_issues_is_not_sent(
    key: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        _, context = await call(
            QBITTORRENT,
            "qbittorrent_transfer",
            {"/api/v2/transfer/info": TRANSFER},
            credentials={"api_key": key},
        )
    # Sent with no credential and no login: qBittorrent refuses it, and nothing counts as a failed
    # login.
    assert paths(context.sent) == ["/api/v2/transfer/info"]
    assert "authorization" not in context.sent[0].headers
    assert "api_key is not sent" in caplog.text
    assert key not in caplog.text


async def test_a_malformed_key_is_warned_of_once_however_often_a_client_is_built(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        for _ in range(3):
            await call(
                QBITTORRENT,
                "qbittorrent_transfer",
                {"/api/v2/transfer/info": TRANSFER},
                credentials={"api_key": "fake-api-key-once"},
            )
        await call(
            QBITTORRENT,
            "qbittorrent_transfer",
            {"/api/v2/transfer/info": TRANSFER},
            credentials={"api_key": "fake-api-key-other"},
        )
    assert caplog.text.count("api_key is not sent") == 2


def test_the_warning_is_remembered_without_the_key(caplog: pytest.LogCaptureFixture) -> None:
    # A malformed key is a credential: what the warning's cache keeps of it is an HMAC.
    key = "fake-api-key-not-kept"
    with caplog.at_level("WARNING"):
        for _ in range(2):
            assert qb.headers({"api_key": key}) == {}
    assert caplog.text.count("api_key is not sent") == 1
    [cache] = [
        r
        for r in gc.get_referents(qb._warn_malformed)
        if isinstance(r, dict) and r is not qb._warn_malformed.__dict__
    ]
    assert len(cache) == 1
    assert key not in repr(list(cache))


@pytest.mark.parametrize(
    ("credentials", "logs_in"),
    [
        ({"username": FAKE_USER, "password": FAKE_PASSWORD}, True),
        ({"api_key": FAKE_API_KEY}, False),
        ({}, False),
    ],
)
def test_only_a_username_and_password_log_in(credentials: dict[str, str], logs_in: bool) -> None:
    assert QBITTORRENT.login is not None
    assert QBITTORRENT.login.applies_to(credentials) is logs_in


@pytest.mark.parametrize(
    ("answer", "cookie"),
    [
        # Up to 5.1: "Ok." and SID.
        (
            httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=abc123+/=; path=/"}),
            "SID=abc123+/=",
        ),
        # From 5.2: an empty body and QBT_SID_<port>.
        (
            httpx.Response(200, headers={"set-cookie": "QBT_SID_8080=xyz789; HttpOnly"}),
            "QBT_SID_8080=xyz789",
        ),
        # Another cookie first: only the session cookie is sent back.
        (
            httpx.Response(
                200,
                headers=[("set-cookie", "theme=dark"), ("set-cookie", "SID=s3ss10n; HttpOnly")],
            ),
            "SID=s3ss10n",
        ),
        # Authentication bypassed for this address: no cookie, and none is sent.
        (httpx.Response(200, text="Ok."), None),
        # A cookie of another name, or a session value that is not a token, is not sent.
        (httpx.Response(200, headers={"set-cookie": "QBT_SID_x=abc"}), None),
        (httpx.Response(200, headers={"set-cookie": "SID=a b"}), None),
    ],
)
async def test_the_session_cookie_of_each_version_is_used(
    answer: httpx.Response, cookie: str | None
) -> None:
    _, context = await call(
        QBITTORRENT,
        "qbittorrent_transfer",
        {LOGIN: lambda _: answer, "/api/v2/transfer/info": TRANSFER},
    )
    assert context.sent[-1].headers.get("cookie") == cookie
    assert not context.rejected


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(200, text="Fails."), httpx.Response(200, text="Fails.\n"), httpx.Response(401)],
    ids=["fails-up-to-5.1", "fails-newline", "401-from-5.2"],
)
async def test_a_rejected_login_is_stored_and_nothing_is_read(answer: httpx.Response) -> None:
    with pytest.raises(ServiceError) as raised:
        await call(
            QBITTORRENT,
            "qbittorrent_torrents",
            {LOGIN: lambda _: answer, "/api/v2/torrents/info": TORRENTS},
        )
    assert "login rejected" in str(raised.value)
    assert FAKE_PASSWORD not in str(raised.value)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html><body>Sign in to continue</body></html>"),
        httpx.Response(200, text='{"ok": true}'),
    ],
    ids=["a proxy's page", "json"],
)
async def test_an_answer_with_no_session_and_not_qbittorrents_is_no_acceptance(
    answer: httpx.Response,
) -> None:
    context = FakeContext(
        QBITTORRENT,
        tool(QBITTORRENT, "qbittorrent_transfer"),
        {LOGIN: lambda _: answer, "/api/v2/transfer/info": TRANSFER},
    )
    with pytest.raises(ServiceError, match="unexpected login answer"):
        await transfer(context, InstanceInput())
    # Nothing is stored as a rejection, and the read is never sent.
    assert not context.rejected
    assert paths(context.sent) == [LOGIN]


async def test_a_rejected_login_is_recorded_and_the_read_is_never_sent() -> None:
    context = FakeContext(
        QBITTORRENT,
        tool(QBITTORRENT, "qbittorrent_transfer"),
        {LOGIN: lambda _: httpx.Response(401), "/api/v2/transfer/info": TRANSFER},
    )
    for _ in range(3):
        with pytest.raises(ServiceError):
            await transfer(context, InstanceInput())
    assert context.rejected
    assert paths(context.sent) == [LOGIN]


async def test_a_banned_address_is_reported_and_not_stored() -> None:
    context = FakeContext(
        QBITTORRENT,
        tool(QBITTORRENT, "qbittorrent_transfer"),
        {LOGIN: lambda _: httpx.Response(403, text="Your IP address has been banned")},
    )
    with pytest.raises(ServiceError) as raised:
        await transfer(context, InstanceInput())
    assert "banned" in str(raised.value)
    assert not context.rejected
    assert paths(context.sent) == [LOGIN]


# --- qbittorrent_transfer -----------------------------------------------------------------------


async def test_transfer() -> None:
    output, _ = await call(QBITTORRENT, "qbittorrent_transfer", {"/api/v2/transfer/info": TRANSFER})
    assert output.model_dump() == {
        "instance": "main",
        "connection_status": "connected",
        "download_speed": 2048,
        "upload_speed": 1024,
        "downloaded_session": 123456789,
        "uploaded_session": 98765432,
        "download_limit": 0,
        "upload_limit": 512000,
        "dht_nodes": 312,
    }
    assert output.text() == "qbittorrent main: connected, down 2048 B/s, up 1024 B/s, 312 DHT nodes"


async def test_transfer_of_odd_values() -> None:
    odd = {"connection_status": "<b>up</b>", "dht_nodes": True, "dl_info_speed": "fast"}
    output, _ = await call(QBITTORRENT, "qbittorrent_transfer", {"/api/v2/transfer/info": odd})
    dump = output.model_dump()
    assert dump["connection_status"] is None
    assert dump["dht_nodes"] is None
    assert dump["download_speed"] is None
    assert "unknown" in output.text()


# --- qbittorrent_torrents -----------------------------------------------------------------------


async def test_torrents_return_no_passkey_hash_path_or_comment() -> None:
    output, context = await call(QBITTORRENT, "qbittorrent_torrents", listing(TORRENTS))
    assert isinstance(output, Torrents)
    dump = dumped(output)
    for leak in (
        PASSKEY,
        "magnet",
        "8c212779b4abde7c6bc608063a0d008b7e40ce32",
        "/data/",
        "someone@example.com",
        "uploaded by",
        "mktorrent",
        "announce",
        ":443",
        ":1337",
    ):
        assert leak not in dump, leak
    for field in ("hash", "magnet_uri", "save_path", "content_path", "comment", "created_by"):
        assert f'"{field}"' not in dump
    assert dict(info(context.sent).url.params) == {
        "sort": "added_on",
        "reverse": "true",
        "filter": "all",
        "limit": "51",
    }
    # One login for both reads.
    assert paths(context.sent) == [LOGIN, INFO, COUNT]


async def test_torrents_project_each_field() -> None:
    output, _ = await call(QBITTORRENT, "qbittorrent_torrents", listing(TORRENTS))
    first, second, third = output.model_dump()["items"]
    # The goal is the new field (#453); every field there was is as it was.
    assert first.pop("goal")["status"] == "not_checked"  # the fixture holds no limits
    assert first == {
        "name": "<<untrusted:qbittorrent.torrent.name>>Show.S01E02.1080p<</>>",
        "category": "<<untrusted:qbittorrent.torrent.category>>tv<</>>",
        "state": "stalledUP",
        "standing": "seeding",
        "progress": 1.0,
        "ratio": 1.52,
        "size": 1073741824,
        "seeding_time": 86400,
        "added": "2025-12-06T05:46:40Z",
        "completed": "2025-12-06T06:46:40Z",
        "last_activity": "2025-12-07T06:46:40Z",
        "tracker": "<<untrusted:qbittorrent.torrent.tracker>>tracker.example.org<</>>",
        "private": True,
        "download": download_code.code("8c212779b4abde7c6bc608063a0d008b7e40ce32"),
    }
    # An empty category, a time of -1 (never), no tracker yet, and private unknown (4.6, or no
    # metadata yet).
    assert (second["category"], second["completed"], second["tracker"], second["private"]) == (
        None,
        None,
        None,
        None,
    )
    assert isinstance(output, Torrents)
    assert second["progress"] == 0.44
    assert third["tracker"] == "<<untrusted:qbittorrent.torrent.tracker>>open.example.net<</>>"
    assert output.total == 3
    assert output.returned == 3
    assert not output.truncated
    assert "[downloading] 44%" in output.text()


async def test_torrents_are_cut_at_the_limit_and_filtered_as_asked() -> None:
    output, context = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        listing(TORRENTS),
        {"limit": 2, "filter": "stalled_uploading", "category": "tv shows"},
    )
    assert isinstance(output, Torrents)
    # A filtered list has no total: qBittorrent counts every torrent.
    assert (output.total, output.returned, output.truncated) == (None, 2, True)
    assert dict(info(context.sent).url.params) == {
        "sort": "added_on",
        "reverse": "true",
        "filter": "stalled_uploading",
        "category": "tv shows",
        "limit": "3",
    }
    assert paths(context.sent) == [LOGIN, INFO]
    assert output.text().startswith("qbittorrent main: 2 (more not shown) torrents")


@pytest.mark.parametrize(
    ("arguments", "counted"),
    [({"category": "tv"}, False), ({"filter": "seeding"}, False), ({"filter": "all"}, True)],
)
async def test_the_count_is_read_only_without_a_filter(
    arguments: dict[str, Any], counted: bool
) -> None:
    output, context = await call(
        QBITTORRENT, "qbittorrent_torrents", listing(TORRENTS, b"1234"), arguments
    )
    assert isinstance(output, Torrents)
    assert (COUNT in paths(context.sent)) is counted
    assert output.total == (1234 if counted else None)


@pytest.mark.parametrize(("listed", "truncated"), [(2, False), (3, True)])
async def test_one_more_than_the_limit_means_some_were_left(listed: int, truncated: bool) -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        listing([torrent(f"t{i}") for i in range(listed)], b"9"),
        {"limit": 2},
    )
    assert isinstance(output, Torrents)
    assert (output.returned, output.truncated) == (2, truncated)
    assert output.text().startswith("qbittorrent main: 2 of 9 torrents")


@pytest.mark.parametrize("count", [b'"3"', b"-1.5", b"true", b"{}"])
async def test_a_count_that_is_not_a_number_is_left_out(count: bytes) -> None:
    output, _ = await call(QBITTORRENT, "qbittorrent_torrents", listing([], count))
    assert isinstance(output, Torrents)
    assert output.total is None


@pytest.mark.parametrize("value", list(TorrentFilter))
async def test_each_filter_is_sent_as_given(value: TorrentFilter) -> None:
    _, context = await call(
        QBITTORRENT, "qbittorrent_torrents", listing([]), {"filter": value.value}
    )
    assert info(context.sent).url.params["filter"] == value.value


@pytest.mark.parametrize(
    "arguments",
    [
        {"filter": "paused"},
        {"filter": "stopped"},
        {"filter": "all&hashes=x"},
        {"category": ""},
        {"category": "tv\nmovies"},
        {"category": "x" * 101},
        {"limit": 0},
        {"limit": 501},
        {"hashes": "abc"},
    ],
)
async def test_bad_torrent_arguments_are_refused(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await call(QBITTORRENT, "qbittorrent_torrents", {}, arguments)


@pytest.mark.parametrize(
    "tracker",
    [
        "not a url",
        "https://",
        "http://[::1",
        "https://user:pass@tracker.example.org/announce",
        "https://bad_host!.example/announce",
        7,
    ],
)
async def test_an_odd_tracker_is_left_out_or_reduced_to_its_host(tracker: object) -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        listing([torrent("x", tracker=tracker)]),
    )
    assert isinstance(output, Torrents)
    shown = output.model_dump()["items"][0]["tracker"]
    assert shown in (None, "<<untrusted:qbittorrent.torrent.tracker>>tracker.example.org<</>>")
    assert "user" not in dumped(output)
    assert "pass" not in dumped(output)


@pytest.mark.parametrize("seconds", [0, -1, 1, 5_000_000_000, "1765000000", 1.5e9])
async def test_a_time_that_is_not_a_real_time_is_left_out(seconds: object) -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        listing([torrent("x", added_on=seconds)]),
    )
    assert isinstance(output, Torrents)
    assert output.model_dump()["items"][0]["added"] is None


async def test_odd_torrent_entries_are_skipped() -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        listing(["x", 3, None, torrent("kept")]),
    )
    assert isinstance(output, Torrents)
    assert output.returned == 1
    assert output.model_dump()["items"][0]["name"].endswith("kept<</>>")


async def test_a_count_that_is_not_json_is_an_error() -> None:
    with pytest.raises(ToolError, match="not JSON"):
        await call(QBITTORRENT, "qbittorrent_torrents", listing([], b"many"))


@pytest.mark.parametrize("answer", [{"a": 1}, "list", 3])
async def test_a_torrent_list_of_the_wrong_shape_is_an_error(answer: object) -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(QBITTORRENT, "qbittorrent_torrents", listing(answer))


# --- qbittorrent_categories ---------------------------------------------------------------------


async def test_categories_are_names_and_what_their_torrents_hold() -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_categories",
        {"/api/v2/torrents/categories": CATEGORIES, INFO: TORRENTS},
    )
    dump = output.model_dump()
    # The names are as they were; the usage is beside them (#453).
    assert dump["categories"] == [
        "<<untrusted:qbittorrent.category.name>>movies<</>>",
        "<<untrusted:qbittorrent.category.name>>tv<</>>",
    ]
    assert dump["instance"] == "main"
    assert dump["overall"]["total"]["torrents"] == 3
    assert "/data/" not in dumped(output)
    assert "savePath" not in dumped(output)
    assert output.text().startswith("qbittorrent main: 2 categories")


@pytest.mark.parametrize("answer", [[], "tv", 3])
async def test_categories_of_the_wrong_shape_are_an_error(answer: object) -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(
            QBITTORRENT,
            "qbittorrent_categories",
            {"/api/v2/torrents/categories": answer, INFO: []},
        )


# --- the probe ----------------------------------------------------------------------------------


def probe_client(answers: dict[str, httpx.Response]) -> tuple[ServiceClient, list[httpx.Request]]:
    from mcparr.outbound.login import LoginGate

    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return answers.get(request.url.path, httpx.Response(404))

    assert QBITTORRENT.login is not None
    gate = LoginGate(
        form=QBITTORRENT.login,
        credentials={"username": FAKE_USER, "password": FAKE_PASSWORD},
        is_rejected=lambda: False,
        record_rejection=lambda: None,
    )
    client = ServiceClient(
        "main",
        BASE,
        QBITTORRENT.narrowed(QBITTORRENT.probe_requests),
        transport=httpx.MockTransport(handle),
        login=gate,
    )
    return client, sent


async def test_the_probe_logs_in_and_reads_the_version() -> None:
    client, sent = probe_client(
        {
            LOGIN: httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=abc"}),
            "/api/v2/app/version": httpx.Response(200, text="v5.0.1"),
        }
    )
    result = await probe(client)
    await client.aclose()
    assert result.version == "v5.0.1"
    assert paths(sent) == [LOGIN, "/api/v2/app/version"]
    assert sent[1].headers["cookie"] == "SID=abc"


@pytest.mark.parametrize(("body", "version"), [(b"v4.6.7\n", "v4.6.7"), (b"5.0.2", "5.0.2")])
async def test_the_probe_reports_only_a_version_shaped_answer(
    body: bytes, version: str | None
) -> None:
    client, _ = probe_client(
        {
            LOGIN: httpx.Response(200, text="Ok."),
            "/api/v2/app/version": httpx.Response(200, content=body),
        }
    )
    result = await probe(client)
    await client.aclose()
    assert result.version == version


@pytest.mark.parametrize("body", [b"<html>", b"", b"OK", b'"text"', b"[1]"])
async def test_the_probe_refuses_an_answer_that_is_not_a_version(body: bytes) -> None:
    client, _ = probe_client(
        {
            LOGIN: httpx.Response(200, text="Ok."),
            "/api/v2/app/version": httpx.Response(200, content=body),
        }
    )
    with pytest.raises(ToolError, match="not in the expected shape"):
        await probe(client)
    await client.aclose()


async def test_the_probe_refuses_a_version_that_is_not_ascii() -> None:
    client, _ = probe_client(
        {
            LOGIN: httpx.Response(200, text="Ok."),
            "/api/v2/app/version": httpx.Response(200, content=b"v5.\xff"),
        }
    )
    with pytest.raises(ToolError, match="not in the expected shape"):
        await probe(client)
    await client.aclose()


async def test_the_probe_reports_a_rejected_login() -> None:
    client, sent = probe_client({LOGIN: httpx.Response(401)})
    with pytest.raises(ServiceError, match="login rejected"):
        await probe(client)
    await client.aclose()
    assert paths(sent) == [LOGIN]


def test_the_instance_form_offers_the_login_or_the_key() -> None:
    from mcparr.web.instances import kind_views

    [view] = kind_views({"qbittorrent": QBITTORRENT})
    assert view["alternatives"] == [["username", "password"], ["api_key"]]
    assert all(not part["required"] for part in view["credential_parts"])
    # A user name first and in clear text, then the password, then the key (#102).
    assert [(p["name"], p["label"], p["secret"]) for p in view["credential_parts"]] == [
        ("username", "User name", False),
        ("password", "Password", True),
        ("api_key", "API key", True),
    ]


@pytest.mark.parametrize(
    ("tracker", "masked"),
    [
        ("https://trackuser:fake-pass-9@tracker.example.org/announce", "[REDACTED] uploads"),
        ("https://trackuser@tracker.example.org/announce", "[REDACTED] uploads"),
        ("https://tracker.example.org/announce", "TrackUser uploads"),
        ("https://tu:fake-pass-9@tracker.example.org/announce", "TrackUser uploads"),
    ],
)
async def test_the_user_name_of_a_tracker_url_is_masked_in_a_torrent_s_name(
    tracker: str, masked: str
) -> None:
    # In the tracker field, and in the magnet link's own ``tr=`` (#333, step 4g).
    from urllib.parse import quote

    only = torrent("TrackUser uploads", tracker=tracker, magnet_uri="magnet:?xt=urn:btih:8c21")
    magnet = torrent(
        "TrackUser uploads",
        tracker="",
        magnet_uri=f"magnet:?xt=urn:btih:8c21&tr={quote(tracker, safe='')}",
    )
    for item in (only, magnet):
        output, _ = await call(QBITTORRENT, "qbittorrent_torrents", listing([item]))
        assert isinstance(output, Torrents)
        assert [t.name for t in output.items] == [
            f"<<untrusted:qbittorrent.torrent.name>>{masked}<</>>"
        ]


async def test_a_tracker_user_name_is_shown_when_the_setting_shows_it() -> None:
    from mcparr.masking_policy import MaskPolicy
    from mcparr.masking_policy import ValueKind as V
    from mcparr.safety import shown

    item = torrent(
        "TrackUser uploads", tracker="https://trackuser:fake-pass-9@tracker.example.org/announce"
    )
    for kinds, text in (
        (frozenset(), "[REDACTED] uploads"),
        (frozenset({V.USER_NAME}), "TrackUser uploads"),
    ):
        policy = MaskPolicy({"qbittorrent": kinds}, {"qbittorrent": QBITTORRENT.values})
        with shown.calling(policy, "qbittorrent"):
            output, _ = await call(QBITTORRENT, "qbittorrent_torrents", listing([item]))
        assert isinstance(output, Torrents)
        assert output.items[0].name == f"<<untrusted:qbittorrent.torrent.name>>{text}<</>>", kinds


# --- where each torrent stands, in the words every download client shares (#531) ----------------


@pytest.mark.parametrize(
    ("state", "word"),
    [
        ("error", "failed"),
        ("missingFiles", "failed"),
        ("uploading", "seeding"),
        ("forcedUP", "seeding"),
        ("stalledUP", "seeding"),
        ("pausedUP", "paused"),
        ("stoppedUP", "paused"),
        ("pausedDL", "paused"),
        ("stoppedDL", "paused"),
        ("queuedUP", "queued"),
        ("queuedDL", "queued"),
        ("checkingUP", "checking"),
        ("checkingDL", "checking"),
        ("checkingResumeData", "checking"),
        ("allocating", "waiting"),
        ("metaDL", "waiting"),
        ("forcedMetaDL", "waiting"),
        ("downloading", "downloading"),
        ("forcedDL", "downloading"),
        ("stalledDL", "stalled"),
        ("moving", "moving"),
        ("unknown", None),
        ("somethingNew", None),
    ],
)
async def test_a_torrent_stands_in_the_words_every_download_client_shares(
    state: str, word: str | None
) -> None:
    output, _ = await call(
        QBITTORRENT, "qbittorrent_torrents", listing([torrent("T", state=state)], b"1")
    )
    assert isinstance(output, Torrents)
    assert output.items[0].standing == word
    assert output.items[0].state == state
