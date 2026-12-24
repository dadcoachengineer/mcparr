"""One real tool call per service and per kind of name it offers (#333, 4b): tracker names, display
names and IRC nicks, each in the field that holds it and in another text of the same result.

Each fixture function takes the ``value`` of the kind and puts it in the field, and again in
another text of the answer, upper case, as a title or a torrent's name holds it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from deluge_server import Deluge
from deluge_server import torrent as deluge_torrent
from fake_transmission import FakeTransmission, torrent, tracker
from kind_harness import Answer

from mcparr.kinds.autobrr import AUTOBRR
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.deluge import DELUGE
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.nzbget import NZBGET
from mcparr.kinds.plex import PLEX
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.tautulli import TAUTULLI
from mcparr.kinds.tracearr import TRACEARR
from mcparr.kinds.transmission import TRANSMISSION
from mcparr.masking_policy import ValueKind

# What no setting hides: it stands beside the value in every fixture.
BESIDE = "plainword"


@dataclass(frozen=True)
class NameCase:
    """``tool`` of ``kind`` called with ``arguments`` over ``answers(value)``, where ``value`` is
    a ``name_kind`` the service offers."""

    kind: ServiceKind
    name_kind: ValueKind
    tool: str
    value: str
    answers: Callable[[str], Mapping[str, Answer]]
    arguments: Mapping[str, Any] | None = None
    # What the result shows beside the value, whatever the setting; and whether the fixture holds
    # the value (upper case) in another text too.
    beside: str = BESIDE
    twice: bool = True

    @property
    def service(self) -> str:
        return self.kind.name


def _queue(value: str) -> Mapping[str, Answer]:
    record = {
        "title": f"Show.S01.{value.upper()}-GRP",
        "indexer": value,
        "downloadClient": BESIDE,
        "status": "downloading",
        "protocol": "torrent",
    }
    return {"/api/v3/queue": {"page": 1, "pageSize": 10, "totalRecords": 1, "records": [record]}}


def _lidarr_queue(value: str) -> Mapping[str, Answer]:
    record = {
        "title": f"Artist-Album-{value.upper()}-FLAC",
        "indexer": value,
        "downloadClient": BESIDE,
        "status": "downloading",
        "protocol": "torrent",
    }
    return {"/api/v1/queue": {"page": 1, "pageSize": 10, "totalRecords": 1, "records": [record]}}


def _lidarr_history(value: str) -> Mapping[str, Answer]:
    # The indexer is only in the row's data, which the tool never returns: the name is masked
    # in the release title only because the tool declared it.
    record = {
        "id": 1,
        "eventType": "grabbed",
        "date": "2026-01-02T03:04:05Z",
        "sourceTitle": f"Artist-Album-{value} {value.upper()} {BESIDE}",
        "data": {"indexer": value},
    }
    return {"/api/v1/history": {"page": 1, "pageSize": 10, "totalRecords": 1, "records": [record]}}


def _prowlarr_indexers(value: str) -> Mapping[str, Answer]:
    indexer = {"id": 1, "name": value, "protocol": "torrent", "enable": True, "priority": 25}
    return {"/api/v1/indexer": [indexer], "/api/v1/indexerstatus": []}


def _prowlarr_history(value: str) -> Mapping[str, Answer]:
    event = {
        "id": 5,
        "indexerId": 1,
        "eventType": "indexerQuery",
        "successful": True,
        "date": "2026-01-02T03:04:05Z",
        "data": {"query": f"{value.upper()} {BESIDE}", "source": BESIDE},
    }
    indexer = {"id": 1, "name": value}
    page = {"page": 1, "pageSize": 10, "totalRecords": 1, "records": [event]}
    return {"/api/v1/history": page, "/api/v1/indexer": [indexer]}


def _qbittorrent(value: str) -> Mapping[str, Answer]:
    torrent = {
        "name": f"[{value.upper()}] linux {BESIDE}",
        "state": "stalledUP",
        "progress": 1,
        "ratio": 1.5,
        "size": 1073741824,
        "tracker": f"https://{value}/announce",
    }
    return {"/api/v2/torrents/info": [torrent], "/api/v2/torrents/count": b"1"}


def _nzbget(value: str) -> Mapping[str, Answer]:
    entry = {
        "ID": 7,
        "Name": f"Release.{value}.{value.upper()}.1080p {BESIDE}",
        "Status": "FAILURE/FETCH",
        "Kind": "URL",
        "URL": f"https://{value}/getnzb?i=1",
        "HistoryTime": 1_766_000_000,
        "Category": BESIDE,
    }

    def answer(request: httpx.Request) -> httpx.Response:
        method = json.loads(request.content)["method"]
        return httpx.Response(
            200, json={"version": "1.1", "result": [entry] if method == "history" else []}
        )

    return {"/jsonrpc": answer}


def _deluge(value: str) -> Mapping[str, Answer]:
    item = deluge_torrent(f"[{value.upper()}] linux {BESIDE}", tracker_host=value)
    item["trackers"] = [{"url": f"https://{value}/announce"}]
    return {"/json": Deluge({"a" * 40: item})}


def _transmission(value: str) -> Mapping[str, Answer]:
    row = torrent(0, name=f"[{value.upper()}] linux {BESIDE}", trackers=[tracker(host=value)])
    return {"/transmission/rpc": FakeTransmission([row])}


def _plex(value: str) -> Mapping[str, Answer]:
    meta = {
        "ratingKey": "1",
        "type": "movie",
        "title": f"{BESIDE} for {value.upper()}",
        "User": {"id": "1", "title": value},
        "Player": {"state": "playing", "product": BESIDE},
    }
    return {"/status/sessions": {"MediaContainer": {"size": 1, "Metadata": [meta]}}}


def _jellyfin(value: str) -> Mapping[str, Answer]:
    playing = {
        "UserName": value,
        "Client": BESIDE,
        "NowPlayingItem": {
            "Id": "a" * 32,
            "Type": "Movie",
            "Name": f"{BESIDE} for {value.upper()}",
        },
        "PlayState": {"IsPaused": False},
    }
    return {"/Sessions": [playing]}


def _emby(value: str) -> Mapping[str, Answer]:
    answers = _jellyfin(value)
    return {"/emby/Sessions": answers["/Sessions"]}


def _tautulli(value: str) -> Mapping[str, Answer]:
    session = {
        "media_type": "movie",
        "title": f"{BESIDE} for {value.upper()}",
        "friendly_name": value,
        "state": "playing",
        "progress_percent": "40",
    }
    data = {"stream_count": "1", "sessions": [session]}
    body = {"response": {"result": "success", "message": None, "data": data}}

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return {"/api/v2": answer}


def _tautulli_history(value: str) -> Mapping[str, Answer]:
    row = {
        "date": 1700000000,
        "started": 1700000000,
        "stopped": 1700003600,
        "friendly_name": value,
        "full_title": f"{BESIDE} for {value.upper()}",
        "media_type": "movie",
        "watched_status": 1,
    }
    body = {
        "response": {
            "result": "success",
            "message": None,
            "data": {"recordsFiltered": 1, "data": [row]},
        }
    }

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return {"/api/v2": answer}


def _seerr(value: str) -> Mapping[str, Answer]:
    request = {
        "id": 12,
        "status": 2,
        "type": "movie",
        "is4k": False,
        "media": {"tmdbId": 603, "status": 3},
        "seasons": [],
        "requestedBy": {"id": 3, "displayName": value},
    }
    page = {"pages": 1, "pageSize": 10, "results": 1, "page": 1}
    return {"/api/v1/request": {"pageInfo": page, "results": [request]}}


def _autobrr_irc(value: str) -> Mapping[str, Answer]:
    network = {
        "id": 1,
        "name": value,
        "enabled": True,
        "connected": True,
        "healthy": True,
        "nick": value,
        "connection_errors": [f"{BESIDE}: nick {value.upper()} refused"],
        "channels": [],
    }
    return {"/api/irc": [network]}


def _autobrr_filter_item(value: str) -> dict[str, Any]:
    return {
        "id": 1,
        "name": f"{BESIDE} for {value.upper()}",
        "enabled": True,
        "priority": 1,
        "indexers": [{"id": 1, "name": value}],
    }


def _autobrr_filters(value: str) -> Mapping[str, Answer]:
    return {"/api/filters": [_autobrr_filter_item(value)]}


def _autobrr_filter(value: str) -> Mapping[str, Answer]:
    return {"/api/filters/1": _autobrr_filter_item(value)}


def _autobrr_releases(value: str) -> Mapping[str, Answer]:
    release = {
        "id": 1,
        "name": f"Show.S01.{value.upper()}-GRP {BESIDE}",
        "indexer": {"id": 1, "name": value},
        "filter": BESIDE,
        "filter_status": "FILTER_APPROVED",
        "protocol": "torrent",
        "size": 1,
        "action_status": [],
    }
    return {"/api/release": {"count": 1, "data": [release]}}


TRACKER = ValueKind.TRACKER_NAME
DISPLAY = ValueKind.DISPLAY_NAME
INDEXER = "NimbusIndex"
VIEWER = "Quill Harbor"


def _tracearr_streams(value: str) -> Mapping[str, Answer]:
    stream = {
        "username": value,
        "media_title": f"{BESIDE} for {value.upper()}",
        "media_type": "movie",
        "state": "playing",
        "progress_ms": 40,
        "duration_ms": 100,
    }
    return {"/api/v2/public/streams": {"data": [stream], "summary": {"total": 1}}}


def _tracearr_history(value: str) -> Mapping[str, Answer]:
    play = {
        "user": {"id": "3a7c91d4-62b8-4f05-9e1a-d84b0c7f2e56", "username": value},
        "media_title": f"{BESIDE} for {value.upper()}",
        "media_type": "movie",
        "started_at": "2026-12-16T16:00:00.000Z",
    }
    return {"/api/v2/public/history": {"data": [play], "meta": {"nextCursor": None}}}


def _tracearr_violations(value: str) -> Mapping[str, Answer]:
    violation = {
        "id": "e5b20f68-1c49-47d3-8a6e-0f93d2b7c1a8",
        "severity": "high",
        "created_at": "2026-12-16T17:00:05.000Z",
        "rule": {"name": f"{BESIDE} for {value.upper()}"},
        "user": {"id": "3a7c91d4-62b8-4f05-9e1a-d84b0c7f2e56", "username": value},
        "data": {},
    }
    return {"/api/v2/public/violations": {"data": [violation], "meta": {"nextCursor": None}}}


DEVICE = ValueKind.DEVICE_NAME
TELEVISION = "Quill Harbor Lounge TV"


def _plex_device(value: str) -> Mapping[str, Answer]:
    meta = {
        "ratingKey": "1",
        "type": "movie",
        "title": f"{BESIDE} for the evening",
        "User": {"id": "1", "title": BESIDE},
        "Player": {"state": "playing", "product": BESIDE, "title": value},
    }
    return {"/status/sessions": {"MediaContainer": {"size": 1, "Metadata": [meta]}}}


def _jellyfin_device(value: str) -> Mapping[str, Answer]:
    playing = {
        "UserName": BESIDE,
        "Client": BESIDE,
        "DeviceName": value,
        "NowPlayingItem": {
            "Id": "a" * 32,
            "Type": "Movie",
            "Name": f"{BESIDE} for the evening",
        },
        "PlayState": {"IsPaused": False},
    }
    return {"/Sessions": [playing]}


def _emby_device(value: str) -> Mapping[str, Answer]:
    return {"/emby/Sessions": _jellyfin_device(value)["/Sessions"]}


def _tautulli_device(value: str) -> Mapping[str, Answer]:
    session = {
        "media_type": "movie",
        "title": f"{BESIDE} for the evening",
        "friendly_name": BESIDE,
        "player": value,
        "state": "playing",
        "progress_percent": "40",
    }
    data = {"stream_count": "1", "sessions": [session]}
    body = {"response": {"result": "success", "message": None, "data": data}}

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return {"/api/v2": answer}


def _tautulli_history_device(value: str) -> Mapping[str, Answer]:
    row = {
        "date": 1700000000,
        "started": 1700000000,
        "stopped": 1700003600,
        "friendly_name": BESIDE,
        "player": value,
        "full_title": f"{BESIDE} for the evening",
        "media_type": "movie",
        "watched_status": 1,
    }
    body = {
        "response": {
            "result": "success",
            "message": None,
            "data": {"recordsFiltered": 1, "data": [row]},
        }
    }

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return {"/api/v2": answer}


def _tracearr_streams_device(value: str) -> Mapping[str, Answer]:
    stream = {
        "username": BESIDE,
        "player": value,
        "media_title": f"{BESIDE} for the evening",
        "media_type": "movie",
        "state": "playing",
        "progress_ms": 40,
        "duration_ms": 100,
    }
    return {"/api/v2/public/streams": {"data": [stream], "summary": {"total": 1}}}


def _tracearr_history_device(value: str) -> Mapping[str, Answer]:
    play = {
        "user": {"id": "3a7c91d4-62b8-4f05-9e1a-d84b0c7f2e56", "username": BESIDE},
        "player": value,
        "media_title": f"{BESIDE} for the evening",
        "media_type": "movie",
        "started_at": "2026-12-16T16:00:00.000Z",
    }
    return {"/api/v2/public/history": {"data": [play], "meta": {"nextCursor": None}}}


CASES: tuple[NameCase, ...] = (
    NameCase(SONARR, TRACKER, "sonarr_queue", INDEXER, _queue),
    NameCase(RADARR, TRACKER, "radarr_queue", INDEXER, _queue),
    NameCase(LIDARR, TRACKER, "lidarr_queue", INDEXER, _lidarr_queue),
    NameCase(LIDARR, TRACKER, "lidarr_history", INDEXER, _lidarr_history),
    NameCase(
        PROWLARR,
        TRACKER,
        "prowlarr_indexers",
        INDEXER,
        _prowlarr_indexers,
        beside="torrent",
        twice=False,
    ),
    NameCase(PROWLARR, TRACKER, "prowlarr_history", INDEXER, _prowlarr_history),
    NameCase(
        QBITTORRENT, TRACKER, "qbittorrent_torrents", "tracker.nimbus.example.org", _qbittorrent
    ),
    NameCase(NZBGET, TRACKER, "nzbget_history", "indexer.nimbus.example.org", _nzbget),
    NameCase(DELUGE, TRACKER, "deluge_torrents", "tracker.nimbus.example.org", _deluge),
    NameCase(
        TRANSMISSION,
        TRACKER,
        "transmission_torrents",
        "tracker.nimbus.example.org",
        _transmission,
    ),
    NameCase(AUTOBRR, TRACKER, "autobrr_filters", INDEXER, _autobrr_filters, beside="plainword"),
    NameCase(AUTOBRR, TRACKER, "autobrr_filters", INDEXER, _autobrr_filter, arguments={"id": 1}),
    NameCase(AUTOBRR, TRACKER, "autobrr_releases", INDEXER, _autobrr_releases),
    NameCase(AUTOBRR, ValueKind.IRC_NICK, "autobrr_irc", "NimbusNick", _autobrr_irc),
    NameCase(PLEX, DISPLAY, "plex_sessions", VIEWER, _plex),
    NameCase(JELLYFIN, DISPLAY, "jellyfin_sessions", VIEWER, _jellyfin),
    NameCase(EMBY, DISPLAY, "emby_sessions", VIEWER, _emby),
    NameCase(TAUTULLI, DISPLAY, "tautulli_activity", VIEWER, _tautulli),
    NameCase(TAUTULLI, DISPLAY, "tautulli_history", VIEWER, _tautulli_history),
    NameCase(TRACEARR, DISPLAY, "tracearr_streams", VIEWER, _tracearr_streams),
    NameCase(TRACEARR, DISPLAY, "tracearr_history", VIEWER, _tracearr_history),
    NameCase(TRACEARR, DISPLAY, "tracearr_violations", VIEWER, _tracearr_violations),
    NameCase(SEERR, DISPLAY, "seerr_requests", VIEWER, _seerr, beside="tmdb 603", twice=False),
    NameCase(PLEX, DEVICE, "plex_sessions", TELEVISION, _plex_device, twice=False),
    NameCase(JELLYFIN, DEVICE, "jellyfin_sessions", TELEVISION, _jellyfin_device, twice=False),
    NameCase(EMBY, DEVICE, "emby_sessions", TELEVISION, _emby_device, twice=False),
    NameCase(TAUTULLI, DEVICE, "tautulli_activity", TELEVISION, _tautulli_device, twice=False),
    NameCase(
        TAUTULLI, DEVICE, "tautulli_history", TELEVISION, _tautulli_history_device, twice=False
    ),
    NameCase(
        TRACEARR, DEVICE, "tracearr_streams", TELEVISION, _tracearr_streams_device, twice=False
    ),
    NameCase(
        TRACEARR, DEVICE, "tracearr_history", TELEVISION, _tracearr_history_device, twice=False
    ),
)
