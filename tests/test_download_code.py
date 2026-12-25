"""A code for a download, the same in every app that lists it (#498): the module, its use by the
arrs and the torrent clients, and the real service, with the hash never in an answer, an error,
Activity or the log."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from deluge_server import Deluge
from deluge_server import torrent as deluge_torrent
from fake_transmission import FakeTransmission
from fake_transmission import torrent as transmission_torrent
from kind_harness import TEST_SECRET, call
from mcp import Client
from pydantic import ValidationError

from mcparr import download_code
from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import KINDS as ALL_KINDS
from mcparr.kinds.deluge import DELUGE
from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.nzbget import NZBGET
from mcparr.kinds.nzbget import PATH as NZBGET_PATH
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.sabnzbd import SABNZBD
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.transmission import TRANSMISSION
from mcparr.runtime import load_runtime
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

HASH = "8c212779b4abde7c6bc608063a0d008b7e40ce32"
OTHER = "0123456789abcdef0123456789abcdef01234567"
THIRD = "fedcba9876543210fedcba9876543210fedcba98"


# --- the module -----------------------------------------------------------------------------------


def test_a_code_has_the_form_and_no_look_alike_letters() -> None:
    found = download_code.code(HASH)
    assert found is not None
    assert re.fullmatch(r"dl-[a-hj-km-np-z2-9]{9}", found)
    assert download_code.is_code(found)
    assert not set("il01o") & set(found[3:])
    assert not download_code.is_code("dl-0il1ooooo")
    assert not download_code.is_code("dl-abc")
    assert not download_code.is_code("DL-ABCDEFGHJ")
    assert not download_code.is_code(None)


def test_the_case_and_the_space_around_an_id_do_not_matter() -> None:
    assert (
        download_code.code(HASH)
        == download_code.code(HASH.upper())
        == download_code.code(f"  {HASH}\n")
    )
    assert download_code.code(HASH) != download_code.code(OTHER)
    assert download_code.is_for(download_code.code(HASH) or "", HASH.upper())
    assert not download_code.is_for(download_code.code(HASH) or "", OTHER)


@pytest.mark.parametrize("bad", [None, "", "   ", 5, 1.5, ["a"], b"abc", True])
def test_an_id_that_is_not_a_string_has_no_code(bad: object) -> None:
    assert download_code.code(bad) is None


def test_the_same_secret_gives_the_same_code_and_another_secret_another() -> None:
    with download_code.deriving(b"a" * 32):
        first = download_code.code(HASH)
    with download_code.deriving(b"a" * 32):  # a restart: the same secret again
        again = download_code.code(HASH)
    with download_code.deriving(b"b" * 32):  # another installation
        other = download_code.code(HASH)
    assert first == again
    assert first != other


def test_the_code_is_not_the_credential_fingerprint_of_the_secret() -> None:
    """Domain separation: the HMAC every other use of the secret makes, of the same id, is not a
    code, and no code is made without the label."""
    plain = hmac.new(TEST_SECRET, HASH.encode(), hashlib.sha256).digest()
    naive = int.from_bytes(plain[:16], "big")
    letters = []
    for _ in range(download_code.LENGTH):
        naive, index = divmod(naive, len(download_code.ALPHABET))
        letters.append(download_code.ALPHABET[index])
    assert download_code.code(HASH) != download_code.PREFIX + "".join(letters)


def test_a_call_outside_the_service_has_no_key() -> None:
    token = download_code._KEY.set(None)
    try:
        with pytest.raises(RuntimeError, match="inside a tool call"):
            download_code.code(HASH)
    finally:
        download_code._KEY.reset(token)


def test_the_key_ends_with_the_call() -> None:
    token = download_code._KEY.set(None)
    try:
        with download_code.deriving(b"c" * 32):
            assert download_code.code(HASH) is not None
        with pytest.raises(RuntimeError):
            download_code.code(HASH)
    finally:
        download_code._KEY.reset(token)


def test_a_name_that_is_the_hash_shows_the_code_in_its_place() -> None:
    found = download_code.code(HASH)
    assert download_code.hide(HASH.upper(), HASH) == found
    assert download_code.hide(f"Show [{HASH}] 1080p", HASH) == f"Show [{found}] 1080p"
    assert download_code.hide("Show 1080p", HASH) == "Show 1080p"
    assert download_code.hide(None, HASH) is None
    assert download_code.hide("Show", None) == "Show"


# --- the arrs -------------------------------------------------------------------------------------


def _sonarr_row(download_id: str | None, **extra: Any) -> dict[str, Any]:
    return {
        "title": "Example.Show.S02E05.1080p",
        "seriesId": 7,
        "episodeId": 71,
        "series": {"title": "Example Show", "id": 7},
        "episode": {"seasonNumber": 2, "episodeNumber": 5, "title": "Five", "id": 71},
        "downloadId": download_id,
        "status": "downloading",
        **extra,
    }


async def test_sonarr_queue_and_history_give_the_code_and_the_ids() -> None:
    queue = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [_sonarr_row(HASH.upper())]}
    out, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": queue})
    [item] = out.model_dump()["items"]
    assert item["download"] == download_code.code(HASH)
    assert (item["series_id"], item["episode_id"]) == (7, 71)
    history = {
        "sortKey": "date",
        "sortDirection": "descending",
        "totalRecords": 1,
        "records": [
            _sonarr_row(HASH.upper(), eventType="grabbed", date="2026-12-20T07:00:00Z", id=5)
        ],
    }
    out, _ = await call(SONARR, "sonarr_history", {"/api/v3/history": history})
    [event] = out.model_dump()["items"]
    assert event["download"] == download_code.code(HASH)
    assert (event["series_id"], event["episode_id"]) == (7, 71)


async def test_a_queue_row_without_ids_or_a_download_id_has_none() -> None:
    row = {"title": "Stray.Release", "status": "queued", "series": None, "downloadId": None}
    queue = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [row]}
    out, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": queue})
    [item] = out.model_dump()["items"]
    assert (item["download"], item["series_id"], item["episode_id"]) == (None, None, None)


async def test_radarr_queue_and_history_give_the_code_and_the_movie_id() -> None:
    row = {
        "title": "Example.Movie.2024.2160p",
        "movieId": 11,
        "movie": {"title": "Example Movie", "year": 2024, "id": 11},
        "downloadId": HASH.upper(),
        "status": "downloading",
    }
    queue = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [row]}
    out, _ = await call(RADARR, "radarr_queue", {"/api/v3/queue": queue})
    [item] = out.model_dump()["items"]
    assert (item["download"], item["movie_id"]) == (download_code.code(HASH), 11)
    history = {
        "sortKey": "date",
        "sortDirection": "descending",
        "totalRecords": 1,
        "records": [{**row, "eventType": "grabbed", "date": "2026-12-20T07:00:00Z", "id": 5}],
    }
    out, _ = await call(RADARR, "radarr_history", {"/api/v3/history": history})
    [event] = out.model_dump()["items"]
    assert (event["download"], event["movie_id"]) == (download_code.code(HASH), 11)


async def test_a_release_named_by_its_hash_shows_the_code_and_never_the_hash() -> None:
    row = _sonarr_row(HASH.upper(), title=HASH)
    queue = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [row]}
    out, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": queue})
    blob = json.dumps(out.model_dump(mode="json")) + out.text()
    assert HASH not in blob.lower()


# --- the torrent clients --------------------------------------------------------------------------


def _qb(name: str, hash_: str) -> dict[str, Any]:
    return {
        "name": name,
        "hash": hash_,
        "magnet_uri": f"magnet:?xt=urn:btih:{hash_}&dn=x",
        "category": "tv",
        "state": "stalledUP",
        "progress": 1,
        "ratio": 1.5,
        "size": 1000,
        "added_on": 1765000000,
        "tracker": "https://tracker.example.org/announce",
    }


async def _qb_list(rows: list[dict[str, Any]], arguments: dict[str, Any] | None = None) -> Any:
    answers = {"/api/v2/torrents/info": rows, "/api/v2/torrents/count": b"3"}
    out, context = await call(QBITTORRENT, "qbittorrent_torrents", answers, arguments)
    return out, context


async def test_qbittorrent_gives_the_same_code_as_the_arr_for_a_hash_in_lower_case() -> None:
    queue = {
        "page": 1,
        "pageSize": 500,
        "totalRecords": 1,
        "records": [_sonarr_row(HASH.upper())],
    }
    arr, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": queue})
    client, _ = await _qb_list([_qb("Other", OTHER), _qb("Show", HASH)])
    wanted = arr.model_dump()["items"][0]["download"]
    by_name = {t["name"].split(">>")[1].split("<<")[0]: t for t in client.model_dump()["items"]}
    assert by_name["Show"]["download"] == wanted
    assert by_name["Other"]["download"] != wanted
    assert HASH not in json.dumps(client.model_dump()) + client.text()


async def test_qbittorrent_finds_one_download_by_its_code_among_many() -> None:
    rows = [_qb(f"T{n}", f"{n:040x}") for n in range(1, 400)]
    rows.append(_qb("Show", HASH))
    out, context = await _qb_list(rows, {"download": download_code.code(HASH)})
    [item] = out.model_dump()["items"]
    assert item["download"] == download_code.code(HASH)
    # The whole list was read, with no limit, since a code can't be turned back into a hash.
    info = next(r for r in context.sent if r.url.path.endswith("/torrents/info"))
    assert "limit" not in info.url.params
    # The torrents were read as a stream, so the number that has the code is exact.
    assert (out.returned, out.truncated, out.total) == (1, False, 1)
    none, _ = await _qb_list(rows, {"download": "dl-" + "a" * 9})
    assert none.model_dump()["items"] == []


@pytest.mark.parametrize(
    "bad", ["abc", HASH, "dl-", "dl-ABCDEFGHJ", "dl-0123456789", "dl-abcdefghjk", ""]
)
def test_a_download_that_is_not_a_code_is_refused_in_plain_words(bad: str) -> None:
    for kind, name in (
        (QBITTORRENT, "qbittorrent_torrents"),
        (TRANSMISSION, "transmission_torrents"),
        (DELUGE, "deluge_torrents"),
    ):
        spec = next(t for t in kind.tools if t.name == name)
        with pytest.raises(ValidationError, match="not a download code") as raised:
            spec.input_model.model_validate_json(json.dumps({"download": bad}))
        assert HASH not in str(raised.value) or bad == HASH


async def test_a_torrent_named_by_its_hash_shows_the_code_instead() -> None:
    out, _ = await _qb_list([_qb(HASH, HASH)])
    assert HASH not in json.dumps(out.model_dump()) + out.text()
    assert str(download_code.code(HASH)) in json.dumps(out.model_dump())


RPC = "/transmission/rpc"


async def test_transmission_asks_for_the_hash_and_never_returns_it() -> None:
    rows = [
        transmission_torrent(0, hashString=HASH.upper(), name="Show"),
        transmission_torrent(1, hashString=OTHER, name="Other"),
    ]
    out, _ = await call(TRANSMISSION, "transmission_torrents", {RPC: FakeTransmission(rows)})
    codes = {i["download"] for i in out.model_dump()["items"]}
    assert codes == {download_code.code(HASH), download_code.code(OTHER)}
    assert HASH not in (json.dumps(out.model_dump()) + out.text()).lower()
    found, context = await call(
        TRANSMISSION,
        "transmission_torrents",
        {RPC: FakeTransmission(rows)},
        {"download": download_code.code(HASH)},
    )
    [item] = found.model_dump()["items"]
    assert item["download"] == download_code.code(HASH)
    assert found.model_dump()["total"] == 1
    asked = [json.loads(r.content) for r in context.sent if r.content]
    assert any("hashString" in a.get("arguments", {}).get("fields", []) for a in asked)


async def test_deluge_gives_the_code_of_the_key_and_filters_by_it() -> None:
    server = Deluge(
        {
            HASH.upper(): deluge_torrent("Show", time_added=1_765_000_300),
            OTHER: deluge_torrent("Other", time_added=1_765_000_200),
            THIRD: deluge_torrent(HASH, time_added=1_765_000_100),
        }
    )
    out, _ = await call(DELUGE, "deluge_torrents", {"/json": server})
    items = out.model_dump()["items"]
    assert items[0]["download"] == download_code.code(HASH)
    assert {i["download"] for i in items} == {
        download_code.code(HASH),
        download_code.code(OTHER),
        download_code.code(THIRD),
    }
    assert HASH not in (json.dumps(out.model_dump()) + out.text()).lower()
    server = Deluge({HASH: deluge_torrent("Show"), OTHER: deluge_torrent("Other")})
    found, _ = await call(
        DELUGE, "deluge_torrents", {"/json": server}, {"download": download_code.code(OTHER)}
    )
    [only] = found.model_dump()["items"]
    assert only["download"] == download_code.code(OTHER)
    assert found.model_dump()["total"] == 1


async def test_all_three_clients_and_both_arrs_give_one_code_for_one_hash() -> None:
    queue = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [_sonarr_row(HASH.upper())]}
    sonarr, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": queue})
    radarr_row = {"title": "M", "movieId": 3, "downloadId": HASH.upper(), "movie": {"title": "M"}}
    radarr_queue = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [radarr_row]}
    radarr, _ = await call(RADARR, "radarr_queue", {"/api/v3/queue": radarr_queue})
    qb, _ = await _qb_list([_qb("Show", HASH)])
    tr_, _ = await call(
        TRANSMISSION,
        "transmission_torrents",
        {RPC: FakeTransmission([transmission_torrent(0, hashString=HASH.upper())])},
    )
    dl, _ = await call(
        DELUGE, "deluge_torrents", {"/json": Deluge({HASH.upper(): deluge_torrent("Show")})}
    )
    codes = {
        sonarr.model_dump()["items"][0]["download"],
        radarr.model_dump()["items"][0]["download"],
        qb.model_dump()["items"][0]["download"],
        tr_.model_dump()["items"][0]["download"],
        dl.model_dump()["items"][0]["download"],
    }
    assert codes == {download_code.code(HASH)}


# --- the real service, two kinds ------------------------------------------------------------------

SONARR_URL = "http://192.0.2.10:8989"
QB_URL = "http://192.0.2.20:8080"


def _handler(hash_for_arr: str, hash_for_client: str) -> Any:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "192.0.2.10":
            if request.url.path == "/api/v3/queue":
                row = _sonarr_row(hash_for_arr.upper())
                body = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [row]}
                return httpx.Response(200, json=body)
            return httpx.Response(404)
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=fake-session-0000"})
        if request.url.path == "/api/v2/torrents/info":
            rows = [_qb("Other", OTHER), _qb(f"Show {hash_for_client}", hash_for_client)]
            return httpx.Response(200, json=rows)
        if request.url.path == "/api/v2/torrents/count":
            return httpx.Response(200, text="2")
        return httpx.Response(404)

    return handle


KINDS = {"sonarr": SONARR, "qbittorrent": QBITTORRENT}
INSTANCES = [
    {
        "kind": "sonarr",
        "name": "tv",
        "url": SONARR_URL,
        "credential": {"api_key": {"env": "SONARR_KEY"}},
    },
    {
        "kind": "qbittorrent",
        "name": "dl",
        "url": QB_URL,
        "credential": {"username": {"env": "QB_USER"}, "password": {"env": "QB_PASS"}},
    },
]


def serve(data_dir: Path, handler: Any) -> McpService:
    (data_dir / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps({"instances": INSTANCES}))), encoding="utf-8"
    )
    db = Database(data_dir / "mcparr.db")
    db.confirm_binding("env:SONARR_KEY", SONARR_URL)
    db.confirm_binding("env:QB_USER", QB_URL)
    db.confirm_binding("env:QB_PASS", QB_URL)
    runtime = load_runtime(
        data_dir,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={
            "SONARR_KEY": "fake-api-key-0000",
            "QB_USER": "fake-user",
            "QB_PASS": "fake-pass-0000",
        },
        create_credentials=True,
    )
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )


async def ask(service: McpService, tool: str, arguments: dict[str, Any]) -> types.CallToolResult:
    async with Client(service.server, mode="legacy") as client:
        return await client.call_tool(tool, arguments)


def said(result: types.CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, types.TextContent))


async def test_the_queue_and_the_client_give_one_code_and_the_hash_goes_nowhere(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    service = serve(tmp_path, _handler(HASH, HASH))
    queue = await ask(service, "sonarr_queue", {})
    listed = await ask(service, "qbittorrent_torrents", {})
    assert not queue.is_error
    assert not listed.is_error
    assert queue.structured_content is not None
    assert listed.structured_content is not None
    wanted = queue.structured_content["items"][0]["download"]
    assert re.fullmatch(r"dl-[a-hj-km-np-z2-9]{9}", wanted)
    # Not taken for a key: the masker leaves it as it is, in the text and in the structure.
    assert wanted in said(queue)
    assert wanted in said(listed)
    codes = [t["download"] for t in listed.structured_content["items"]]
    assert wanted in codes
    # One download found by its code in the client.
    found = await ask(service, "qbittorrent_torrents", {"download": wanted})
    assert found.structured_content is not None
    assert [t["download"] for t in found.structured_content["items"]] == [wanted]
    # A code that is not one is refused, and says so.
    bad = await ask(service, "qbittorrent_torrents", {"download": "nonsense"})
    assert bad.is_error
    assert "not a download code" in said(bad)
    # A hash passed as a code is refused and not echoed.
    hashed = await ask(service, "qbittorrent_torrents", {"download": HASH})
    assert hashed.is_error
    assert "not a download code" in said(hashed)
    # The hash is in no answer, no error, no Activity row and no log line.
    everything = [
        said(r) + json.dumps(r.structured_content) for r in (queue, listed, found, bad, hashed)
    ]
    activity = [repr(entry) for entry in service._db.recent_activity()]
    logged = [record.getMessage() for record in caplog.records]
    for blob in (*everything, *activity, *logged):
        assert HASH not in blob.lower()
        assert HASH.upper() not in blob
    assert activity  # the calls were recorded


async def test_another_installation_gives_another_code_and_a_restart_the_same(
    tmp_path: Path,
) -> None:
    first_dir, second_dir = tmp_path / "one", tmp_path / "two"
    first_dir.mkdir()
    second_dir.mkdir()

    async def code_of(directory: Path) -> str:
        service = serve(directory, _handler(HASH, HASH))
        result = await ask(service, "sonarr_queue", {})
        assert result.structured_content is not None
        return str(result.structured_content["items"][0]["download"])

    one = await code_of(first_dir)
    assert await code_of(first_dir) == one  # a restart: the credential file is the same
    assert await code_of(second_dir) != one


async def test_text_from_an_app_that_looks_like_a_code_is_fenced_and_is_no_code(
    tmp_path: Path,
) -> None:
    forged = download_code.code(OTHER) or ""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/queue":
            row = _sonarr_row(HASH.upper(), title=f"Show {forged}")
            body = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [row]}
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    service = serve(tmp_path, handle)
    result = await ask(service, "sonarr_queue", {})
    assert result.structured_content is not None
    [item] = result.structured_content["items"]
    assert item["download"] != forged
    assert item["release"].startswith("<<untrusted:sonarr.queue.title>>")
    assert forged in item["release"]


# --- one table: every kind that lists a download --------------------------------------------------
#
# A kind that lists downloads must give each one a `download` code made by `download_code.code`
# from the app's own id, so the same download has the same code in every app. A new kind that lists
# downloads is added here, and the check at the end fails until it is.

NZO = "SABnzbd_nzo_k3m9x2pq"
RECORDS = "records"


def _page_of(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"page": 1, "pageSize": 500, "totalRecords": len(rows), RECORDS: rows}


def _arr_answers(path: str, row_for: Any) -> Any:
    def make(identifier: str) -> dict[str, Any]:
        return {path: _page_of([row_for(identifier.upper())])}

    return make


def _radarr_row(identifier: str | None) -> dict[str, Any]:
    return {"title": "M", "movieId": 3, "downloadId": identifier, "movie": {"title": "M"}}


def _lidarr_row(identifier: str | None) -> dict[str, Any]:
    return {
        "title": "Band-Record-2026-FLAC",
        "artistId": 7,
        "albumId": 70,
        "artist": {"artistName": "Band"},
        "album": {"id": 70, "title": "Record"},
        "downloadId": identifier,
        "eventType": "grabbed",
        "date": "2026-12-16T07:00:00Z",
        "sourceTitle": "Band-Record-2026-FLAC",
    }


def _qb_answers(identifier: str) -> dict[str, Any]:
    return {
        "/api/v2/torrents/info": [_qb("Other", OTHER), _qb("Show", identifier)],
        "/api/v2/torrents/count": b"2",
    }


def _tr_answers(identifier: str) -> dict[str, Any]:
    rows = [
        transmission_torrent(0, hashString=OTHER, name="Other"),
        transmission_torrent(1, hashString=identifier.upper(), name="Show"),
    ]
    return {RPC: FakeTransmission(rows)}


def _deluge_answers(identifier: str) -> dict[str, Any]:
    return {"/json": Deluge({OTHER: deluge_torrent("Other"), identifier: deluge_torrent("Show")})}


def _sab_queue(identifier: str) -> dict[str, Any]:
    from sabnzbd_fixtures import FakeSab, slot

    return {"/api": FakeSab(queue=[slot(1), slot(2, nzo_id=identifier)])}


def _sab_history(identifier: str) -> dict[str, Any]:
    from sabnzbd_fixtures import FakeSab, hist

    return {"/api": FakeSab(history=[hist(1), hist(2, nzo_id=identifier)])}


DRONE = "5f3c9a0e1b7d4c2f8a6e0d9b3c1a7f42"


def _nzbget_answers(method: str, row: Any) -> Any:
    def make(identifier: str) -> dict[str, Any]:
        from test_kind_nzbget import RESULTS, server

        parameters = [
            {"Name": "*Unpack:Password", "Value": "job-unpack-pw-77"},
            {"Name": "drone", "Value": identifier},
        ]
        rows = [
            row(1, "Other.Show", parameters=[{"Name": "drone", "Value": "0" * 32}]),
            row(2, "Show", parameters=parameters),
        ]
        return {NZBGET_PATH: server({**RESULTS, method: rows})}

    return make


def _queue_row(nzbid: int, name: str, parameters: list[dict[str, str]]) -> dict[str, Any]:
    from test_kind_nzbget import group

    return group(nzbid, name, "QUEUED", Parameters=parameters)


def _history_row(nzbid: int, name: str, parameters: list[dict[str, str]]) -> dict[str, Any]:
    from test_kind_nzbget import entry

    return entry(nzbid, name, "SUCCESS/ALL", 1766400000, Parameters=parameters)


ARR_IDS = (HASH, NZO, DRONE)  # what an arr can hold as `downloadId`
# (kind, tool, answers for an id, ids it is given, narrowed by `download`)
TABLE: list[tuple[Any, str, Any, tuple[str, ...], bool]] = [
    (SONARR, "sonarr_queue", _arr_answers("/api/v3/queue", _sonarr_row), ARR_IDS, False),
    (
        SONARR,
        "sonarr_history",
        _arr_answers("/api/v3/history", _sonarr_row),
        (HASH, NZO, DRONE),
        False,
    ),
    (RADARR, "radarr_queue", _arr_answers("/api/v3/queue", _radarr_row), ARR_IDS, False),
    (
        RADARR,
        "radarr_history",
        _arr_answers("/api/v3/history", _radarr_row),
        (HASH, NZO, DRONE),
        False,
    ),
    (LIDARR, "lidarr_queue", _arr_answers("/api/v1/queue", _lidarr_row), ARR_IDS, False),
    (
        LIDARR,
        "lidarr_history",
        _arr_answers("/api/v1/history", _lidarr_row),
        (HASH, NZO, DRONE),
        False,
    ),
    (QBITTORRENT, "qbittorrent_torrents", _qb_answers, (HASH,), True),
    (TRANSMISSION, "transmission_torrents", _tr_answers, (HASH,), True),
    (DELUGE, "deluge_torrents", _deluge_answers, (HASH,), True),
    (NZBGET, "nzbget_queue", _nzbget_answers("listgroups", _queue_row), (DRONE,), True),
    (NZBGET, "nzbget_history", _nzbget_answers("history", _history_row), (DRONE,), True),
    (SABNZBD, "sabnzbd_queue", _sab_queue, (NZO,), True),
    (SABNZBD, "sabnzbd_history", _sab_history, (NZO,), True),
]
CASES = [
    pytest.param(kind, tool, answers, identifier, narrowed, id=f"{tool}-{identifier[:6]}")
    for kind, tool, answers, ids, narrowed in TABLE
    for identifier in ids
]


def _credentials(kind: Any) -> dict[str, str] | None:
    from test_kind_nzbget import CREDENTIALS

    return CREDENTIALS if kind is NZBGET else None


def _rows(out: Any) -> list[dict[str, Any]]:
    items = out.model_dump()["items"]
    assert isinstance(items, list)
    return items


@pytest.mark.parametrize(("kind", "tool", "answers", "identifier", "narrowed"), CASES)
async def test_every_kind_gives_the_same_code_for_the_same_id(
    kind: Any, tool: str, answers: Any, identifier: str, narrowed: bool
) -> None:
    out, _ = await call(kind, tool, answers(identifier), credentials=_credentials(kind))
    wanted = download_code.code(identifier)
    assert wanted in {row["download"] for row in _rows(out)}
    blob = json.dumps(out.model_dump()) + out.text()
    # No client's own id is in any answer: not a hash, not SABnzbd's job id (#516), not an arr's
    # `downloadId`. NZBGet's `id` is its own short number (its NZBID, such as 412), which is not
    # what a code is made of (the `drone` parameter is) and is no secret, so it stays; this checks
    # the id the code is made of.
    assert identifier.lower() not in blob.lower()
    if narrowed:
        found, _ = await call(
            kind, tool, answers(identifier), {"download": wanted}, credentials=_credentials(kind)
        )
        [only] = _rows(found)
        assert only["download"] == wanted
        assert found.model_dump()["total"] == 1


def _item_model(spec: Any) -> Any:
    items: Any = spec.output_model.model_fields["items"].annotation
    return items.__args__[0]


def _item_fields(spec: Any) -> set[str]:
    return set(_item_model(spec).model_fields)


# Kinds that list downloads: each of these tools must name its download, and be in TABLE.
DOWNLOAD_LISTS = {
    "sonarr": ("queue", "history"),
    "radarr": ("queue", "history"),
    "lidarr": ("queue", "history"),
    "qbittorrent": ("torrents",),
    "transmission": ("torrents",),
    "deluge": ("torrents",),
    "sabnzbd": ("queue", "history"),
    "nzbget": ("queue", "history"),
}


def test_no_kind_that_lists_downloads_is_missing_from_the_table() -> None:
    covered = {tool for _, tool, *_ in TABLE}
    listed = set()
    for kind in ALL_KINDS.values():
        for spec in kind.tools:
            lists = DOWNLOAD_LISTS.get(kind.name, ())
            if spec.name.removeprefix(f"{kind.name}_") in lists:
                listed.add(spec.name)
                assert "download" in _item_fields(spec), f"{spec.name} gives no download code"
    assert listed <= covered, f"add to TABLE: {sorted(listed - covered)}"
    assert covered <= listed
    # Any other tool whose rows have a `download` field is a kind to add to DOWNLOAD_LISTS.
    named = {
        spec.name
        for kind in ALL_KINDS.values()
        for spec in kind.tools
        if "items" in spec.output_model.model_fields and "download" in _item_fields(spec)
    }
    assert named == covered, f"add to DOWNLOAD_LISTS and TABLE: {sorted(named - covered)}"


# --- NZBGet: only `drone`, and no code from the job's own number ----------------------------------


async def _nzbget(method: str, rows: list[dict[str, Any]], tool: str, **arguments: Any) -> Any:
    from test_kind_nzbget import CREDENTIALS, RESULTS, server

    out, _ = await call(
        NZBGET,
        tool,
        {NZBGET_PATH: server({**RESULTS, method: rows})},
        arguments,
        credentials=CREDENTIALS,
    )
    return out


async def test_a_job_with_no_drone_has_no_code_not_one_made_of_its_number() -> None:
    from test_kind_nzbget import group

    rows = [
        group(412, "By.Hand"),
        group(413, "Short", Parameters=[{"Name": "drone", "Value": "412"}]),
        group(414, "Other.Name", Parameters=[{"Name": "Drone", "Value": DRONE}]),
        group(415, "Not.A.Text", Parameters=[{"Name": "drone", "Value": 99999999999999999}]),
        group(416, "Arr", Parameters=[{"Name": "drone", "Value": DRONE}]),
    ]
    out = await _nzbget("listgroups", rows, "nzbget_queue")
    codes = {i["id"]: i["download"] for i in _rows(out)}
    assert codes == {
        412: None,
        413: None,
        414: None,
        415: None,
        416: download_code.code(DRONE),
    }


async def test_only_the_drone_parameter_is_read_and_nothing_else_of_parameters_is_shown() -> None:
    from test_kind_nzbget import JOB_PASSWORD, group

    parameters = [
        {"Name": "*Unpack:Password", "Value": JOB_PASSWORD},
        {"Name": "Indexer:Username", "Value": "indexer-login-x"},
        {"Name": "drone", "Value": DRONE},
        {"Name": "category-note", "Value": "a" * 40},
    ]
    seen: list[Any] = []
    real = download_code.code

    def spy(identifier: object) -> str | None:
        seen.append(identifier)
        return real(identifier)

    try:
        download_code.code = spy
        out = await _nzbget("listgroups", [group(5, "Show", Parameters=parameters)], "nzbget_queue")
    finally:
        download_code.code = real
    assert seen == [DRONE]
    blob = json.dumps(out.model_dump()) + out.text()
    for secret in (JOB_PASSWORD, "indexer-login-x", DRONE, "a" * 40):
        assert secret not in blob
    # And it is the drone that finds a job, not another parameter's value.
    found = await _nzbget(
        "listgroups",
        [group(5, "Show", Parameters=parameters)],
        "nzbget_queue",
        download=download_code.code("a" * 40),
    )
    assert _rows(found) == []


# --- a short id has no code and is not hidden -----------------------------------------------------

# 24 letters and digits, so no key-shaped rule of the masker takes it, and above the shortest id.
LONG_ID = "k3m9x2pq7n4v8w5t6r2y3c9a"


def test_an_id_under_the_shortest_has_no_code_and_hides_nothing() -> None:
    assert download_code.MIN_ID == 16
    assert download_code.code("a" * 15) is None
    assert download_code.code("a" * 16) is not None
    assert download_code.code(" " + "a" * 15 + " ") is None
    title = "Example.Show.S02E12.1080p"
    assert download_code.hide(title, "12") == title
    assert download_code.hide(title, "E12") == title


async def test_a_short_download_id_gives_null_and_leaves_the_title_alone() -> None:
    row = _sonarr_row("12", title="Example.Show.S02E12.1080p")
    out, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": _page_of([row])})
    [item] = _rows(out)
    assert item["download"] is None
    assert "S02E12.1080p" in item["release"]


def test_the_field_says_once_for_every_kind_what_a_null_means() -> None:
    said = download_code.DESCRIPTION
    assert str(download_code.MIN_ID) in said
    for kind in ALL_KINDS.values():
        for spec in kind.tools:
            if "items" not in spec.output_model.model_fields:
                continue
            if "download" not in _item_fields(spec):
                continue
            model = _item_model(spec)
            assert model.model_fields["download"].description == said, spec.name


# --- a title that holds the id shows the code, in every kind that names one -----------------------


def _titled(path: str, row_for: Any) -> Any:
    def make(title: str) -> dict[str, Any]:
        return {path: _page_of([row_for(LONG_ID.upper(), title)])}

    return make


TITLED = [
    pytest.param(
        SONARR, "sonarr_queue", _titled("/api/v3/queue", lambda i, t: _sonarr_row(i, title=t))
    ),
    pytest.param(
        SONARR,
        "sonarr_history",
        _titled("/api/v3/history", lambda i, t: _sonarr_row(i, sourceTitle=t, title=None)),
    ),
    pytest.param(
        RADARR,
        "radarr_queue",
        _titled("/api/v3/queue", lambda i, t: {**_radarr_row(i), "title": t}),
    ),
    pytest.param(
        RADARR,
        "radarr_history",
        _titled("/api/v3/history", lambda i, t: {**_radarr_row(i), "sourceTitle": t}),
    ),
    pytest.param(
        LIDARR,
        "lidarr_queue",
        _titled("/api/v1/queue", lambda i, t: {**_lidarr_row(i), "title": t}),
    ),
    pytest.param(
        LIDARR,
        "lidarr_history",
        _titled("/api/v1/history", lambda i, t: {**_lidarr_row(i), "sourceTitle": t}),
    ),
]


@pytest.mark.parametrize(("kind", "tool", "answers"), TITLED)
async def test_a_title_that_is_the_id_shows_the_code_in_the_arrs(
    kind: Any, tool: str, answers: Any
) -> None:
    out, _ = await call(kind, tool, answers(f"Show [{LONG_ID}] 1080p"))
    blob = json.dumps(out.model_dump()) + out.text()
    assert LONG_ID not in blob.lower()
    assert download_code.code(LONG_ID) in _rows(out)[0]["release"]


async def test_a_torrent_named_by_an_id_the_masker_does_not_take_shows_the_code() -> None:
    out, _ = await _qb_list([_qb(f"Show {LONG_ID}", LONG_ID)])
    blob = json.dumps(out.model_dump()) + out.text()
    assert LONG_ID not in blob.lower()
    assert download_code.code(LONG_ID) in out.model_dump()["items"][0]["name"]


# --- SABnzbd: found where it is, refused only when not found within the limit -----------------


async def _sab_find(count: int, at: int, tool: str = "sabnzbd_history") -> tuple[Any, Any]:
    from sabnzbd_fixtures import FakeSab, hist

    rows = [hist(n) for n in range(count)]
    rows[at] = hist(at, nzo_id=NZO)
    fake = FakeSab(history=rows)
    out, _ = await call(SABNZBD, tool, {"/api": fake}, {"download": download_code.code(NZO)})
    return out, fake


async def test_a_job_on_the_third_page_of_a_history_is_found() -> None:
    out, fake = await _sab_find(1300, 1100)
    [item] = _rows(out)
    assert (item["download"], out.total) == (download_code.code(NZO), 1)
    assert sum(1 for f in fake.seen if f.get("mode") == "history") == 3


async def test_a_recent_job_is_found_in_a_history_of_over_10000_jobs() -> None:
    out, fake = await _sab_find(10_001, 3)
    assert [i["download"] for i in _rows(out)] == [download_code.code(NZO)]
    assert sum(1 for f in fake.seen if f.get("mode") == "history") == 1


async def test_a_job_past_10000_is_refused_and_one_that_is_not_there_is_empty() -> None:
    from mcparr.tools.registry import TooLarge

    with pytest.raises(TooLarge, match="first 10000 jobs"):
        await _sab_find(10_001, 10_000)
    out, _ = await _sab_find(300, 5)
    assert _rows(out)[0]["download"] == download_code.code(NZO)
    from sabnzbd_fixtures import FakeSab, hist

    none, _ = await call(
        SABNZBD,
        "sabnzbd_history",
        {"/api": FakeSab(history=[hist(n) for n in range(300)])},
        {"download": download_code.code(NZO)},
    )
    assert _rows(none) == []


async def test_sabnzbd_has_no_id_field_and_a_name_or_message_with_an_id_shows_the_code() -> None:
    from sabnzbd_fixtures import FakeSab, hist, recent, slot

    other = "SABnzbd_nzo_zz99yy88"
    queue = [slot(1, nzo_id=NZO, filename=f"Pack {NZO} extra")]
    history = [
        hist(1, nzo_id=NZO, name=f"Done {NZO}", status="Failed", fail_message=f"{NZO} and {other}")
    ]
    warned = [recent(f"Job {other} was paused"), recent(f"Job {NZO.upper()} again")]
    fake = FakeSab(queue=queue, history=history, warnings=warned)
    outs = [
        (await call(SABNZBD, name, {"/api": fake}))[0]
        for name in ("sabnzbd_queue", "sabnzbd_history", "sabnzbd_warnings")
    ]
    for out in outs:
        shown = (json.dumps(out.model_dump()) + out.text()).lower()
        assert NZO.lower() not in shown
        assert other.lower() not in shown
        for row in _rows(out):
            assert "id" not in row
    assert str(download_code.code(NZO)) in json.dumps(outs[0].model_dump())
    assert str(download_code.code(other)) in json.dumps(outs[2].model_dump())


async def test_a_job_with_a_short_id_has_no_code_and_no_id() -> None:
    from sabnzbd_fixtures import FakeSab, slot

    queue = [slot(1, nzo_id="12", filename="Same.Name"), slot(2, nzo_id="13", filename="Same.Name")]
    out, _ = await call(SABNZBD, "sabnzbd_queue", {"/api": FakeSab(queue=queue)})
    rows = _rows(out)
    assert [r["download"] for r in rows] == [None, None]
    assert all("id" not in r for r in rows)
    assert "12" not in out.model_dump()["items"][0]["name"].replace("Same.Name", "")


async def test_transmission_names_a_torrent_by_its_hash_until_it_has_metadata() -> None:
    row = transmission_torrent(0, hashString=HASH.upper(), name=f"{HASH}.part")
    out, _ = await call(TRANSMISSION, "transmission_torrents", {RPC: FakeTransmission([row])})
    shown = json.dumps(out.model_dump()) + out.text()
    assert HASH not in shown.lower()
    # The code stands where the hash stood, in the name itself.
    assert str(download_code.code(HASH)) in out.model_dump()["items"][0]["name"]


async def test_deluge_names_a_torrent_by_its_hash_until_it_has_metadata() -> None:
    server = Deluge({HASH: deluge_torrent(f"{HASH.upper()}.part")})
    out, _ = await call(DELUGE, "deluge_torrents", {"/json": server})
    shown = json.dumps(out.model_dump()) + out.text()
    assert HASH not in shown.lower()
    # The code stands where the hash stood, in the name itself.
    assert str(download_code.code(HASH)) in out.model_dump()["items"][0]["name"]
