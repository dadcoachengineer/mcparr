"""One real tool call for each service, for the table of ``tests/test_masking_apply.py`` (#333, 4b).

Each case calls a tool of a kind over fake answers in which one free-text field, the kind of field
a hostile or sloppy app could fill, holds the text a test gives. Every other field is plain.

A kind read from files has its fixture written, in the log format the kind reads, into a folder
the case keeps for the run: ``answers(text)`` writes it, and the case's ``files`` and ``options``
name it. So ``answers`` is called before the tool.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
from kind_harness import Answer
from masking_apply_case import Case
from test_kind_kometa import run_log as kometa_log
from test_kind_openaudible import STATUS_TIME
from test_kind_openaudible import sample_log as openaudible_log
from test_kind_openaudible import status_json as openaudible_status
from test_kind_recyclarr import SERVER_FILE as RECYCLARR_SERVER_FILE
from test_kind_recyclarr import job as recyclarr_job
from test_kind_tdarr import answers as tdarr_answers
from test_kind_tdarr import (
    failed_answers,
    node,
    report,
    report_path,
)

from mcparr.kinds.base import ServiceKind
from mcparr.kinds.bazarr import BAZARR
from mcparr.kinds.calibreweb import CALIBREWEB
from mcparr.kinds.docker import DOCKER
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.kometa import KOMETA
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.maintainerr import MAINTAINERR
from mcparr.kinds.npm import NPM
from mcparr.kinds.openaudible import OPENAUDIBLE
from mcparr.kinds.plex import PLEX
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.qbitmanage import QBITMANAGE
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.readmeabook import READMEABOOK
from mcparr.kinds.recyclarr import RECYCLARR
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.tautulli import TAUTULLI
from mcparr.kinds.tdarr import TDARR

# The folder the file kinds' fixtures are written in, removed when the run ends.
_FILES = Path(tempfile.mkdtemp(prefix="mcparr-masking-apply-"))
atexit.register(shutil.rmtree, _FILES, ignore_errors=True)


def _folder(service: str) -> Path:
    folder = _FILES / service
    folder.mkdir(exist_ok=True)
    return folder


# --- the Servarr apps, Prowlarr and Bazarr ----------------------------------------------------


def _sonarr(text: str) -> Mapping[str, Answer]:
    record = {"title": text, "status": "downloading", "protocol": "torrent"}
    return {"/api/v3/queue": {"page": 1, "pageSize": 10, "totalRecords": 1, "records": [record]}}


def _radarr(text: str) -> Mapping[str, Answer]:
    return _sonarr(text)


def _lidarr(text: str) -> Mapping[str, Answer]:
    record = {"title": text, "status": "downloading", "protocol": "torrent"}
    return {"/api/v1/queue": {"page": 1, "pageSize": 10, "totalRecords": 1, "records": [record]}}


def _prowlarr(text: str) -> Mapping[str, Answer]:
    indexer = {"id": 1, "name": text, "protocol": "torrent", "enable": True, "priority": 25}
    return {"/api/v1/indexer": [indexer], "/api/v1/indexerstatus": []}


def _bazarr(text: str) -> Mapping[str, Answer]:
    return {"/api/system/health": {"data": [{"object": "Providers", "issue": text}]}}


# --- Recyclarr: a server log ----------------------------------------------------------------------


def _recyclarr_logs(text: str) -> Mapping[str, Answer]:
    logs = _folder("recyclarr") / "logs"
    (logs / "server").mkdir(parents=True, exist_ok=True)
    problem = "4k: HTTP error: Recyclarr is unauthorized to talk to the service"
    content = "\n".join(recyclarr_job()).replace(problem, f"4k: {text}")
    (logs / "server" / RECYCLARR_SERVER_FILE).write_text(content + "\n", encoding="utf-8")
    return {}


# --- Plex, Tautulli, Seerr, Maintainerr, Kometa, ReadMeABook --------------------------------------


def _plex(text: str) -> Mapping[str, Answer]:
    section = {"key": "1", "title": text, "type": "movie", "agent": "tv.plex.agents.movie"}
    return {"/library/sections": {"MediaContainer": {"size": 1, "Directory": [section]}}}


def _jellyfin(text: str) -> Mapping[str, Answer]:
    return {
        "/Library/VirtualFolders": [{"Name": text, "CollectionType": "movies", "ItemId": "b" * 32}]
    }


def _emby(text: str) -> Mapping[str, Answer]:
    folder = {"Name": text, "CollectionType": "movies", "ItemId": "101"}
    return {"/emby/Library/VirtualFolders/Query": {"Items": [folder], "TotalRecordCount": 1}}


def _tautulli(text: str) -> Mapping[str, Answer]:
    session = {"media_type": "movie", "title": text, "state": "playing", "progress_percent": "40"}
    data = {"stream_count": "1", "sessions": [session]}
    body = {"response": {"result": "success", "message": None, "data": data}}

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return {"/api/v2": answer}


def _seerr(text: str) -> Mapping[str, Answer]:
    request = {
        "id": 12,
        "status": 2,
        "type": "movie",
        "is4k": False,
        "media": {"tmdbId": 603, "status": 3},
        "seasons": [],
        "requestedBy": {"id": 3, "displayName": text},
    }
    page = {"pages": 1, "pageSize": 10, "results": 1, "page": 1}
    return {"/api/v1/request": {"pageInfo": page, "results": [request]}}


def _maintainerr(text: str) -> Mapping[str, Answer]:
    collection = {"id": 1, "title": text, "type": "movie", "isActive": True, "media": []}
    return {"/api/collections/overlay-data": [collection]}


def _kometa_logs(text: str) -> Mapping[str, Answer]:
    logs = _folder("kometa") / "logs"
    logs.mkdir(exist_ok=True)
    content = kometa_log(sections={"Error": [(3, text)]})
    (logs / "meta.log").write_text(content, encoding="utf-8")
    return {}


def _readmeabook(text: str) -> Mapping[str, Answer]:
    request = {
        "id": "0f8e6c2a-1b3d-4e5f-8a9b-0c1d2e3f4a5b",
        "type": "audiobook",
        "status": "pending",
        "progress": 0,
        "audiobook": {"title": text, "author": "Example Author"},
    }
    return {"/api/requests": {"requests": [request], "counts": {"all": 1}}}


# --- books and files: Calibre-Web, OpenAudible, qbit_manage ---------------------------------------


def _calibreweb(text: str) -> Mapping[str, Answer]:
    entry = (
        f"<entry><title>{_xml(text)}</title><id>urn:uuid:3f2a9c1e-5b7d-4c8e-9a0b-1d2e3f4a5b6c</id>"
        "<updated>2026-12-10T08:00:00+00:00</updated>"
        "<author><name>Example Author</name></author>"
        '<link rel="http://opds-spec.org/acquisition" href="/opds/download/42/epub/" '
        'type="application/epub+zip"/></entry>'
    )
    feed = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<id>urn:uuid:2853dacf-ed79-42f5-8e8a-a7bb3d1ae6a2</id>"
        f"<title>Example Library</title>{entry}</feed>"
    )
    counts = {"books": 120, "authors": 80, "categories": 40, "series": 12}
    return {"/opds/stats": counts, "/opds/new": feed.encode()}


def _xml(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _openaudible_files(text: str) -> Mapping[str, Answer]:
    folder = _folder("openaudible")
    status = folder / "status.json"
    status.write_text(json.dumps(openaudible_status(Downloading=text)))
    os.utime(status, (STATUS_TIME, STATUS_TIME))  # the result gives it: the same for each call
    (folder / "log.txt").write_text(openaudible_log(), encoding="utf-8")
    return {}


def _qbitmanage_log(text: str) -> Mapping[str, Answer]:
    lines = [
        {"timestamp": "2026-12-16 09:30:00,123", "message": "Finished Run"},
        {"timestamp": "2026-12-16 09:30:00,124", "message": f"Total {text}: 4"},
        {"timestamp": "2026-12-16 09:30:00,125", "message": "Run Time: 0:00:12"},
    ]
    entries = [
        {"level": "INFO", "logger": "qBit Manage", "source": "logs.py:199", **m} for m in lines
    ]
    content = "\n".join(json.dumps(entry) for entry in entries) + "\n"
    (_folder("qbitmanage") / "qbit_manage.log").write_text(content, encoding="utf-8")
    return {}


# --- Uptime Kuma, qBittorrent, Nginx Proxy Manager ------------------------------------------------


def _kuma(text: str) -> Mapping[str, Answer]:
    body = "\n".join(
        [
            "# TYPE app_version gauge",
            'app_version{version="2.0.2",major="2",minor="0",patch="2"} 1',
            "# TYPE monitor_status gauge",
            f'monitor_status{{monitor_id="1",monitor_name="{text}",monitor_type="http",'
            'monitor_url="https://monitor.example.net",monitor_hostname="null",'
            'monitor_port="null"} 0',
            "",
        ]
    )
    return {"/metrics": body.encode()}


def _qbittorrent(text: str) -> Mapping[str, Answer]:
    torrent = {"name": text, "state": "stalledUP", "progress": 1, "ratio": 1.5, "size": 1073741824}
    return {"/api/v2/torrents/info": [torrent], "/api/v2/torrents/count": b"1"}


def _docker(text: str) -> Mapping[str, Answer]:
    container = {"Names": ["/web"], "Image": text, "State": "running", "Status": "Up 3 hours"}
    return {"/containers/json": [container]}


def _npm(text: str) -> Mapping[str, Answer]:
    row = {
        "id": 2,
        "name": text,
        "satisfy_any": True,
        "pass_auth": False,
        "items": [],
        "clients": [],
    }

    def login(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "token": "fake-header.fake-payload.fake-signature",
                "expires": "2099-01-01T00:00:00.000Z",
            },
        )

    return {"/api/tokens": login, "/api/nginx/access-lists": [row]}


# --- Tdarr: a node's name, which keeps a path, and a job's report line, which drops folders ------


def _tdarr_nodes(text: str) -> Mapping[str, Answer]:
    return tdarr_answers(**{"/api/v2/get-nodes": {"node-1": node(_id="node-1", nodeName=text)}})


def _tdarr_job(text: str) -> Mapping[str, Answer]:
    return failed_answers(**{report_path("job-new"): report("job-new", text=text)})


def _file_case(
    kind: ServiceKind,
    tool: str,
    service: str,
    name: str,
    answers: Callable[[str], Mapping[str, Answer]],
    options: Mapping[str, Any] | None = None,
) -> Case:
    """A kind read from one file or a folder: ``name`` is what ``files`` and ``options`` name."""
    path = _folder(service) / name
    return Case(
        kind=kind,
        tool=tool,
        arguments={},
        answers=answers,
        options=options,
        files=(path,),
    )


CASES: tuple[Case, ...] = (
    Case(SONARR, "sonarr_queue", {}, _sonarr),
    Case(RADARR, "radarr_queue", {}, _radarr),
    Case(LIDARR, "lidarr_queue", {}, _lidarr),
    Case(PROWLARR, "prowlarr_indexers", {}, _prowlarr),
    Case(BAZARR, "bazarr_status", {}, _bazarr),
    _file_case(
        RECYCLARR,
        "recyclarr_last_run",
        "recyclarr",
        "logs",
        _recyclarr_logs,
        {"logs_folder": str(_folder("recyclarr") / "logs")},
    ),
    Case(PLEX, "plex_libraries", {}, _plex),
    Case(JELLYFIN, "jellyfin_libraries", {}, _jellyfin),
    Case(EMBY, "emby_libraries", {}, _emby),
    Case(TAUTULLI, "tautulli_activity", {}, _tautulli),
    Case(SEERR, "seerr_requests", {}, _seerr),
    Case(MAINTAINERR, "maintainerr_collections", {}, _maintainerr),
    _file_case(
        KOMETA,
        "kometa_last_run",
        "kometa",
        "logs/meta.log",
        _kometa_logs,
        {"logs_folder": str(_folder("kometa") / "logs")},
    ),
    Case(READMEABOOK, "readmeabook_requests", {}, _readmeabook),
    Case(CALIBREWEB, "calibreweb_recent", {}, _calibreweb),
    Case(
        OPENAUDIBLE,
        "openaudible_status",
        {},
        _openaudible_files,
        options={
            "status_file": str(_folder("openaudible") / "status.json"),
            "log_file": str(_folder("openaudible") / "log.txt"),
        },
        files=(_folder("openaudible") / "status.json", _folder("openaudible") / "log.txt"),
    ),
    _file_case(
        QBITMANAGE,
        "qbitmanage_last_run",
        "qbitmanage",
        "qbit_manage.log",
        _qbitmanage_log,
        {"log_file": str(_folder("qbitmanage") / "qbit_manage.log")},
    ),
    Case(KUMA, "kuma_status", {}, _kuma),
    Case(QBITTORRENT, "qbittorrent_torrents", {}, _qbittorrent),
    Case(NPM, "npm_access_lists", {}, _npm),
    Case(DOCKER, "docker_containers", {}, _docker),
    Case(TDARR, "tdarr_nodes", {}, _tdarr_nodes),
    # A report line has its folders dropped by Tdarr whatever the setting: no path in it to mask.
    Case(
        TDARR,
        "tdarr_job",
        {"footprint_id": "fp-show-2"},
        _tdarr_job,
        extra={"paths": False},
    ),
)
