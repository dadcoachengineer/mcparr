"""Tdarr: its request list (R1: only read modes of ``cruddb``, on one collection), its optional key,
and the projections of nodes, queues and stats (R4, R5)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds import tdarr as td
from mcparr.kinds.tdarr import REQUESTS, TDARR
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed, build_request
from mcparr.service import allowed_for
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8266"
LEAKY = "user@example.com 192.0.2.77 http://203.0.113.5/x?apikey=fake-api-key-6666"
STATUS = "/api/v2/status"
NODES = "/api/v2/get-nodes"
CRUD = "/api/v2/cruddb"
PIES = "/api/v2/stats/get-pies"


def worker(**fields: Any) -> dict[str, Any]:
    return {
        "_id": "worker-tc-01",
        "workerType": "transcodecpu",
        "isFlowWorker": False,
        "idle": False,
        "file": "/media/shows/Example Show/Season 01/Example Show S01E01.mkv",
        "originalfileSizeInGbytes": 4.5,
        "percentage": 45.75,
        "fps": 125,
        "ETA": "0:01:30",
        "status": "Transcoding",
        "statusTs": 1765000100,
        "job": {"version": "2", "start": 1765000000000, "type": "transcode", "jobId": "job-abc-1"},
        "process": {"connected": True, "pid": 54321, "cliType": "ffmpeg"},
        "lastPluginDetails": {"source": "community", "id": "Example_Plugin", "number": "3"},
        "startTime": 1765000050,
        "outputFileSizeInGbytes": 2.1,
        "estSize": 4.2,
        **fields,
    }


def node(**fields: Any) -> dict[str, Any]:
    return {
        "_id": "node-busy-1",
        "nodeName": "BusyNode",
        "nodeVersion": "2.87.01",
        "remoteAddress": "192.0.2.11",
        "config": {
            "serverIP": "192.0.2.10",
            "serverPort": "8266",
            "priority": 1,
            "processPid": 20017,
            "apiKey": "fake-api-key-7777",
            "pathTranslators": [{"server": "/media", "node": "/mnt/media"}],
        },
        "workerLimits": {"transcodecpu": 2, "transcodegpu": 1, "healthcheckcpu": 1},
        "queueLengths": {"transcodecpu": 3, "transcodegpu": 0},
        "gpuSelect": "nvidia:0",
        "nodePaused": False,
        "workers": {
            "worker-tc-01": worker(),
            "worker-tc-02": worker(_id="worker-tc-02", idle=True, file="/media/idle.mkv"),
            "worker-hc-01": worker(
                _id="worker-hc-01",
                workerType="healthcheckgpu",
                job={"type": "healthcheck", "jobId": "job-hc-1", "start": 1765000000},
                file="C:\\media\\films\\Example Film (2001).mp4",
                ETA="12:00",
                percentage=140,
            ),
        },
        "resStats": {"os": {"cpuPerc": "85.40"}},
        **fields,
    }


NODE_ANSWER = {
    "node-busy-1": node(),
    "node-idle-1": node(_id="node-idle-1", nodeName=f"Idle {LEAKY}", nodePaused=True, workers={}),
}
LIBRARIES = [
    {
        "_id": "lib-video-01",
        "name": "Shows",
        "folder": "/media/shows",
        "cache": "/cache",
        "output": "/media/out",
        "flowId": "flow-1",
        "pluginIDs": [],
    },
    {"_id": "lib-film-01", "name": f"Films {LEAKY}", "folder": "/media/films"},
]


def pie_stats(**fields: Any) -> dict[str, Any]:
    return {
        "totalFiles": 120,
        "totalTranscodeCount": 300,
        "totalHealthCheckCount": 400.0,
        "sizeDiff": 52.5,
        "status": {
            "transcode": [
                {"name": "Transcode success", "value": 70},
                {"name": "Not required", "value": 30},
                {"name": "Queued", "value": 12},
                {"name": "Transcode error", "value": 5},
                {"name": "Transcode cancelled", "value": 1},
                {"name": "Hold", "value": 2},
            ],
            "healthcheck": [
                {"name": "Success", "value": 100},
                {"name": "Queued", "value": 15.0},
                {"name": "Error", "value": 4},
                {"name": "Cancelled", "value": 1},
            ],
        },
        "video": {
            "codecs": [{"name": "hevc", "value": 80}, {"name": "h264", "value": 40}],
            "containers": [{"name": "mkv", "value": 110}, {"name": "mp4", "value": 10}],
            "resolutions": [{"name": "1080p", "value": 90}, {"name": "4kUHD", "value": 30}],
        },
        "audio": {"codecs": [{"name": "aac", "value": 3}], "containers": []},
        **fields,
    }


def pies_by_library(by_id: dict[str, object]) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        wanted = json.loads(request.content)["data"]["libraryId"]
        return httpx.Response(200, json={"pieStats": by_id[wanted]})

    return answer


def answers(**overrides: object) -> dict[str, object]:
    return {
        STATUS: {"status": "good", "version": "2.87.01", "os": "linux", "uptime": 45},
        NODES: NODE_ANSWER,
        CRUD: LIBRARIES,
        PIES: pies_by_library(
            {"lib-video-01": pie_stats(), "lib-film-01": pie_stats(totalFiles=9, status={})}
        ),
        **overrides,
    }


def fenced(field: str, value: str) -> str:
    return f"<<untrusted:tdarr.{field}>>{value}<</>>"


def post(path: str, body: object, content_type: str = "application/json") -> httpx.Request:
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return httpx.Request(
        "POST", f"{BASE}{path}", content=content, headers={"content-type": content_type}
    )


def pairs(found: list[td.Category]) -> list[tuple[str, int]]:
    return [(c.name, c.files) for c in found]


def bodies(sent: list[httpx.Request], path: str) -> list[object]:
    return [json.loads(r.content) for r in sent if r.url.path == path]


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_exactly_these_reads() -> None:
    assert {
        (
            r.method,
            r.path,
            r.body.value,
            tuple(sorted(r.fixed_body.items())),
            tuple(sorted(r.free_body)),
            tuple(r.fixed_query.items()),
            tuple(r.free_query),
        )
        for r in REQUESTS.rules
    } == {
        ("GET", "/api/v2/status", "none", (), (), (), ()),
        ("GET", "/api/v2/get-nodes", "none", (), (), (), ()),
        (
            "POST",
            "/api/v2/cruddb",
            "json",
            (("data.collection", "LibrarySettingsJSONDB"), ("data.mode", "getAll")),
            (),
            (),
            (),
        ),
        ("POST", "/api/v2/stats/get-pies", "json", (), ("data.libraryId",), (), ()),
    }


def test_the_libraries_and_pies_requests_match_as_built() -> None:
    assert (
        REQUESTS.match(
            post(CRUD, {"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll"}})
        ).name
        == "libraries"
    )
    assert REQUESTS.match(post(PIES, {"data": {"libraryId": "lib-video-01"}})).name == "pies"


@pytest.mark.parametrize(
    "mode",
    [
        "insert",
        "update",
        "incdec",
        "removeOne",
        "removeByDB",
        "removeAll",
        "getById",
        "getByIndex",
        "GETALL",
        "getall",
        "getAll ",
    ],
)
def test_every_other_cruddb_mode_is_refused(mode: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(post(CRUD, {"data": {"collection": "LibrarySettingsJSONDB", "mode": mode}}))


@pytest.mark.parametrize(
    "collection",
    [
        "ApiKeysJSONDB",
        "UsersJSONDB",
        "SettingsGlobalJSONDB",
        "VariablesJSONDB",
        "FlowsJSONDB",
        "NodeJSONDB",
        "FileJSONDB",  # every file record: enough to exhaust the server
        "JobsJSONDB",
        "StatisticsJSONDB",
        "librarysettingsjsondb",
    ],
)
def test_every_other_collection_is_refused(collection: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(post(CRUD, {"data": {"collection": collection, "mode": "getAll"}}))


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll", "docID": "x"}},
        {"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll", "obj": {"a": 1}}},
        {"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll", "filters": []}},
        {"data": {"collection": "LibrarySettingsJSONDB", "mode": ["getAll"]}},
        {"data": {"collection": "LibrarySettingsJSONDB"}},
        {"data": {"mode": "getAll"}},
        {"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll"}, "mode": "removeAll"},
        {"collection": "LibrarySettingsJSONDB", "mode": "getAll"},
        [{"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll"}}],
        b'{"data":{"collection":"LibrarySettingsJSONDB","mode":"getAll","mode":"removeAll"}}',
        b"",
    ],
)
def test_a_cruddb_body_off_its_pin_is_refused(body: object) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(post(CRUD, body))


def test_a_cruddb_body_that_is_not_json_is_refused() -> None:
    good = {"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll"}}
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(post(CRUD, good, content_type="application/x-www-form-urlencoded"))


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"libraryId": "lib-video-01", "mode": "removeAll"}},
        {"data": {"libraryId": {"$ne": ""}}},
        {"data": {"libraryId": ["lib-video-01"]}},
        {"data": {"libraryId": "lib-video-01"}, "extra": 1},
    ],
)
def test_a_pies_body_off_its_pin_is_refused(body: object) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(post(PIES, body))


def test_a_library_id_holding_json_stays_one_string() -> None:
    """R3: an argument is one JSON scalar at a fixed key, so it can add no key or change none."""
    fragment = '","mode":"removeAll","x":"'
    request = build_request(REQUESTS, "pies", BASE, body={"data.libraryId": fragment})
    assert json.loads(request.content) == {"data": {"libraryId": fragment}}
    with pytest.raises(ValueError, match="does not take"):
        build_request(REQUESTS, "pies", BASE, body={"data.mode": "removeAll"})
    with pytest.raises(ValueError, match="does not take"):
        build_request(REQUESTS, "libraries", BASE, body={"data.mode": "removeAll"})


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v2/restart-ui"),
        ("GET", "/api/v2/stop-dedupe"),
        ("GET", "/api/v2/debug"),
        ("GET", "/api/v2/rust/db-smoke"),
        ("GET", "/api/v2/get-server-log"),
        ("GET", "/api/v2/mcp-settings"),
        ("GET", "/api/v2/status?x=1"),
        ("GET", "/api/v2/get-nodes/x"),
        ("POST", "/api/v2/get-nodes"),
        ("GET", "/api/v2/cruddb"),
        ("POST", "/api/v2/client/status-tables"),
        ("POST", "/api/v2/scan-files"),
        ("POST", "/api/v2/set-all-status"),
        ("POST", "/api/v2/bulk-update-files"),
        ("POST", "/api/v2/update-node"),
        ("POST", "/api/v2/restart-node"),
        ("POST", "/api/v2/kill-worker"),
        ("POST", "/api/v2/delete-file"),
        ("POST", "/api/v2/updater/check"),
        ("POST", "/api/v2/plugin-repo-versions"),
        ("POST", "/api/v2/mcp"),
        ("POST", "/api/v2/stats/reset-job-statistics"),
        ("POST", "/api/v2/stats/get-pies/x"),
        ("POST", "/api/v2/search-db"),
    ],
)
def test_any_other_request_is_refused(method: str, path: str) -> None:
    content = b"{}" if method == "POST" else b""
    headers = {"content-type": "application/json"} if method == "POST" else {}
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, f"{BASE}{path}", content=content, headers=headers))


def test_the_kind_is_registered_with_an_optional_key() -> None:
    assert KINDS["tdarr"] is TDARR
    assert TDARR.schema.credential_parts == frozenset({"api_key"})
    assert TDARR.schema.required_parts == frozenset()
    assert [t.name for t in TDARR.tools] == ["tdarr_nodes", "tdarr_queue", "tdarr_stats"]


def test_each_tool_holds_only_its_own_requests() -> None:
    assert allowed_for(tool(TDARR, "tdarr_nodes"), KINDS) == {"tdarr": frozenset({"nodes"})}
    assert allowed_for(tool(TDARR, "tdarr_queue"), KINDS) == {
        "tdarr": frozenset({"libraries", "pies", "nodes"})
    }
    assert allowed_for(tool(TDARR, "tdarr_stats"), KINDS) == {
        "tdarr": frozenset({"libraries", "pies"})
    }


def test_the_key_goes_in_a_header_only_when_there_is_one() -> None:
    assert TDARR.headers({"api_key": FAKE_KEY}) == {"x-api-key": FAKE_KEY}
    assert TDARR.headers({}) == {}
    assert TDARR.headers({"api_key": ""}) == {}


async def test_the_key_is_sent_in_its_header_and_nowhere_else() -> None:
    _, context = await call(TDARR, "tdarr_stats", answers())
    for sent in context.sent:
        assert sent.headers["x-api-key"] == FAKE_KEY
        assert FAKE_KEY not in str(sent.url)
        assert FAKE_KEY.encode() not in sent.content


# --- the probe -----------------------------------------------------------------------------------


def make_client(handler: Any, credentials: dict[str, str] | None = None) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        TDARR.narrowed(TDARR.probe_requests),
        headers=TDARR.headers({"api_key": FAKE_KEY} if credentials is None else credentials),
        transport=httpx.MockTransport(handler),
    )


async def test_the_probe_reads_the_version_then_checks_the_key() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path == STATUS:
            return httpx.Response(200, json={"status": "good", "version": "2.87.01"})
        return httpx.Response(200, json=NODE_ANSWER)

    client = make_client(handler)
    try:
        assert TDARR.probe is not None
        found = await TDARR.probe(client)
    finally:
        await client.aclose()
    assert found.version == "2.87.01"
    assert [(r.method, r.url.path) for r in sent] == [("GET", STATUS), ("GET", NODES)]
    assert all(r.headers["x-api-key"] == FAKE_KEY for r in sent)


async def test_the_probe_without_a_key_sends_no_key_header() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"version": "2.87.01"})

    client = make_client(handler, credentials={})
    try:
        assert TDARR.probe is not None
        await TDARR.probe(client)
    finally:
        await client.aclose()
    assert all("x-api-key" not in r.headers for r in sent)


async def test_a_rejected_key_fails_the_probe() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == STATUS:
            return httpx.Response(200, json={"version": "2.87.01"})
        return httpx.Response(401, json={"error": "unauthorised"})

    client = make_client(handler)
    try:
        assert TDARR.probe is not None
        with pytest.raises(ServiceError):
            await TDARR.probe(client)
    finally:
        await client.aclose()


@pytest.mark.parametrize("status", [{"version": "not a version!"}, {"version": 3}, {}])
async def test_a_version_out_of_shape_is_unknown(status: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=status if request.url.path == STATUS else {})

    client = make_client(handler)
    try:
        assert TDARR.probe is not None
        assert (await TDARR.probe(client)).version is None
    finally:
        await client.aclose()


@pytest.mark.parametrize("path", [STATUS, NODES])
async def test_an_answer_that_is_not_an_object_fails_the_probe(path: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        good = {"version": "2.87.01"}
        return httpx.Response(200, json=[] if request.url.path == path else good)

    client = make_client(handler)
    try:
        assert TDARR.probe is not None
        with pytest.raises(ToolError, match="expected shape"):
            await TDARR.probe(client)
    finally:
        await client.aclose()


# --- tdarr_nodes ---------------------------------------------------------------------------------


async def test_nodes_are_projected_without_addresses_config_or_folders() -> None:
    output, context = await call(TDARR, "tdarr_nodes", answers())
    assert isinstance(output, td.Nodes)
    assert [(r.method, r.url.path) for r in context.sent] == [("GET", NODES)]
    assert output.total == 2
    assert not output.truncated
    busy, idle = output.nodes
    assert busy.node_id == "node-busy-1"
    assert busy.name == fenced("node.name", "BusyNode")
    assert busy.version == "2.87.01"
    assert busy.paused is False
    assert [(w.type, w.limit, w.active) for w in busy.workers] == [
        ("transcodecpu", 2, 1),
        ("transcodegpu", 1, 0),
        ("healthcheckcpu", 1, 0),
        ("healthcheckgpu", None, 1),
    ]
    transcode, health = busy.jobs
    assert transcode.model_dump() == {
        "worker_type": "transcodecpu",
        "job_type": "transcode",
        "job_id": "job-abc-1",
        "status": "Transcoding",
        "file": fenced("worker.file", "Example Show S01E01.mkv"),
        "percentage": 45.75,
        "fps": 125.0,
        "eta": "0:01:30",
        "started": "2025-12-06T05:46:40Z",
    }
    assert health.file == fenced("worker.file", "Example Film (2001).mp4")
    assert health.percentage == 100.0
    assert health.eta == "12:00"
    assert health.started == "2025-12-06T05:46:40Z"  # seconds and milliseconds agree
    assert idle.paused is True
    assert idle.jobs == []
    assert [w.active for w in idle.workers] == [0, 0, 0, 0]
    out = dumped(output)
    for secret in (
        "192.0.2.11",
        "192.0.2.10",
        "8266",
        "fake-api-key-7777",
        "fake-api-key-6666",
        "/mnt/media",
        "/media/shows",
        "54321",
        "20017",
        "user@example.com",
        "Example_Plugin",
    ):
        assert secret not in out
    assert "Idle" in out


async def test_a_worker_not_marked_idle_counts_as_busy() -> None:
    workers = {"w": worker(), "x": {k: v for k, v in worker(_id="x").items() if k != "idle"}}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**{NODES: {"n": node(workers=workers)}}))
    assert isinstance(output, td.Nodes)
    assert output.nodes[0].workers[0].active == 2


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"job": {"start": 1765000000}}, "2025-12-06T05:46:40Z"),
        ({"job": {"start": 1765000000123}}, "2025-12-06T05:46:40.123000Z"),
        ({"job": {"start": 946684799}}, None),  # before 2000
        ({"job": {"start": 4102444800}}, None),  # 2100
        ({"job": {"start": "1765000000"}}, None),
        ({"job": {"start": True}}, None),
        ({"job": "transcode"}, None),
        ({"job": None}, None),
    ],
)
async def test_start_times_in_seconds_or_milliseconds(
    fields: dict[str, Any], expected: str | None
) -> None:
    answer = {NODES: {"n": node(workers={"w": worker(**fields)})}}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**answer))
    assert isinstance(output, td.Nodes)
    assert output.nodes[0].jobs[0].started == expected


@pytest.mark.parametrize(
    ("fields", "check"),
    [
        ({"ETA": "soon"}, lambda j: j.eta is None),
        ({"ETA": "1:2"}, lambda j: j.eta is None),
        ({"ETA": "0:00:00:01"}, lambda j: j.eta is None),
        ({"percentage": -3}, lambda j: j.percentage == 0.0),
        ({"percentage": "45"}, lambda j: j.percentage is None),
        ({"percentage": float("nan")}, lambda j: j.percentage is None),
        ({"workerType": "transcodetpu"}, lambda j: j.worker_type is None),
        ({"status": "<b>Transcoding</b>"}, lambda j: j.status is None),
        ({"file": 7}, lambda j: j.file is None),
        ({"file": "/"}, lambda j: j.file is None),
        ({"job": {"jobId": "../../x", "type": "transcode"}}, lambda j: j.job_id is None),
        ({"job": {"jobId": "x" * 65}}, lambda j: j.job_id is None),
        ({"file": f"/media/{LEAKY}"}, lambda j: "example.com" not in (j.file or "")),
    ],
)
async def test_worker_values_out_of_shape_are_unknown(fields: dict[str, Any], check: Any) -> None:
    # As bytes: the answer may hold NaN, which Python's JSON reader accepts.
    answer = {NODES: json.dumps({"n": node(workers={"w": worker(**fields)})}).encode()}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**answer))
    assert isinstance(output, td.Nodes)
    assert check(output.nodes[0].jobs[0])


@pytest.mark.parametrize(
    "fields",
    [
        {"workers": []},
        {"workers": None},
        {"workers": {"w": "busy"}},
        {"workerLimits": [2, 1]},
        {"workerLimits": {"transcodecpu": -1, "transcodegpu": 1.5, "healthcheckcpu": "2"}},
        {"_id": "a/b", "nodeName": 7, "nodeVersion": "x y", "nodePaused": "no"},
    ],
)
async def test_node_values_out_of_shape_are_unknown(fields: dict[str, Any]) -> None:
    answer = {NODES: {"n": node(**fields), "x": "not a node"}}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**answer))
    assert isinstance(output, td.Nodes)
    assert output.total == 1
    [found] = output.nodes
    assert all(w.limit in (None, 1, 2) for w in found.workers)


async def test_nodes_and_jobs_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(td, "MAX_NODES", 1)
    monkeypatch.setattr(td, "MAX_JOBS", 1)
    output, _ = await call(TDARR, "tdarr_nodes", answers())
    assert isinstance(output, td.Nodes)
    assert (output.total, len(output.nodes), output.truncated) == (2, 1, True)
    [busy] = output.nodes
    assert len(busy.jobs) == 1
    assert busy.jobs_truncated
    assert [w.active for w in busy.workers] == [1, 0, 0, 1]  # counts are not truncated
    assert "2 connected nodes" in output.text()


@pytest.mark.parametrize("answer", [[], "nodes", None, 3])
async def test_nodes_out_of_shape_are_an_error(answer: object) -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(
            TDARR, "tdarr_nodes", answers(**{NODES: answer if answer is not None else b"null"})
        )


async def test_no_nodes() -> None:
    output, _ = await call(TDARR, "tdarr_nodes", answers(**{NODES: {}}))
    assert isinstance(output, td.Nodes)
    assert (output.total, output.nodes, output.truncated) == (0, [], False)


# --- tdarr_queue ---------------------------------------------------------------------------------


async def test_the_queue_of_every_library() -> None:
    output, context = await call(TDARR, "tdarr_queue", answers())
    assert isinstance(output, td.Queue)
    assert [(r.method, r.url.path) for r in context.sent] == [
        ("POST", CRUD),
        ("POST", PIES),
        ("POST", PIES),
        ("GET", NODES),
    ]
    assert bodies(context.sent, CRUD) == [
        {"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll"}}
    ]
    assert bodies(context.sent, PIES) == [
        {"data": {"libraryId": "lib-video-01"}},
        {"data": {"libraryId": "lib-film-01"}},
    ]
    shows, films = output.libraries
    assert (shows.library_id, shows.name, shows.files) == (
        "lib-video-01",
        fenced("library.name", "Shows"),
        120,
    )
    assert shows.transcode.model_dump() == {"queued": 12, "held": 2, "error": 5, "cancelled": 1}
    assert shows.health_check.model_dump() == {"queued": 15, "held": 0, "error": 4, "cancelled": 1}
    assert films.files == 9
    assert films.transcode.model_dump() == {"queued": 0, "held": 0, "error": 0, "cancelled": 0}
    assert output.processing.model_dump() == {"transcode": 1, "health_check": 1}
    assert (output.total, output.truncated) == (2, False)
    out = dumped(output)
    for secret in ("/media", "/cache", "flow-1", "user@example.com", "fake-api-key-6666"):
        assert secret not in out
    assert "1 transcoding, 1 health-checking now" in output.text()


@pytest.mark.parametrize(
    "status",
    [
        {
            "Transcode": [{"name": " queued ", "value": 3}],
            "healthCheck": [{"name": "ERROR", "value": 2}],
        },
        {
            "transcode": [{"name": "Queued", "value": 3.0}],
            "HEALTHCHECK": [{"name": "Error", "value": 2}],
        },
    ],
)
async def test_status_names_and_keys_are_matched_case_ignored(status: object) -> None:
    pies = pies_by_library({"lib-video-01": pie_stats(status=status), "lib-film-01": {}})
    output, _ = await call(TDARR, "tdarr_queue", answers(**{PIES: pies}))
    assert isinstance(output, td.Queue)
    assert output.libraries[0].transcode.queued == 3
    assert output.libraries[0].health_check.error == 2


@pytest.mark.parametrize(
    "entries",
    [
        [{"name": "Queued", "value": -1}],
        [{"name": "Queued", "value": 1.5}],
        [{"name": "Queued", "value": "3"}],
        [{"name": "Queued", "value": True}],
        [{"name": 4, "value": 3}],
        ["Queued"],
        {"Queued": 3},
    ],
)
async def test_counts_out_of_shape_are_not_counted(entries: object) -> None:
    pies = pies_by_library(
        {"lib-video-01": pie_stats(status={"transcode": entries}), "lib-film-01": {}}
    )
    output, _ = await call(TDARR, "tdarr_queue", answers(**{PIES: pies}))
    assert isinstance(output, td.Queue)
    assert output.libraries[0].transcode.queued == 0


@pytest.mark.parametrize("wanted", ["lib-film-01", "FILMS " + LEAKY.upper(), "films " + LEAKY])
async def test_the_queue_of_one_library_by_id_or_name(wanted: str) -> None:
    output, context = await call(TDARR, "tdarr_queue", answers(), {"library": wanted})
    assert isinstance(output, td.Queue)
    assert [q.library_id for q in output.libraries] == ["lib-film-01"]
    assert bodies(context.sent, PIES) == [{"data": {"libraryId": "lib-film-01"}}]
    assert (output.total, output.truncated) == (1, False)


async def test_an_unknown_library_sends_no_pie_request() -> None:
    with pytest.raises(ToolError, match="no library with that id or name"):
        await call(TDARR, "tdarr_queue", answers(), {"library": "Music"})


async def test_a_library_id_out_of_shape_is_never_sent() -> None:
    listed = [
        {"_id": '","mode":"removeAll', "name": "Bad"},
        {"_id": 7, "name": "Number"},
        {"name": "No id"},
        "lib",
        LIBRARIES[0],
    ]
    output, context = await call(TDARR, "tdarr_queue", answers(**{CRUD: listed}))
    assert isinstance(output, td.Queue)
    assert bodies(context.sent, PIES) == [{"data": {"libraryId": "lib-video-01"}}]
    with pytest.raises(ToolError, match="no library"):
        await call(TDARR, "tdarr_queue", answers(**{CRUD: listed}), {"library": "Bad"})


async def test_libraries_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(td, "MAX_LIBRARIES", 1)
    output, context = await call(TDARR, "tdarr_queue", answers())
    assert isinstance(output, td.Queue)
    assert (output.total, len(output.libraries), output.truncated) == (2, 1, True)
    assert len(bodies(context.sent, PIES)) == 1


@pytest.mark.parametrize(
    ("path", "answer"),
    [(CRUD, {"libraries": []}), (CRUD, "x"), (PIES, []), (PIES, {"pieStats": []}), (PIES, {})],
)
async def test_an_answer_out_of_shape_is_an_error(path: str, answer: object) -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(TDARR, "tdarr_queue", answers(**{path: answer}))


async def test_no_libraries() -> None:
    output, context = await call(TDARR, "tdarr_queue", answers(**{CRUD: []}))
    assert isinstance(output, td.Queue)
    assert (output.libraries, output.total, output.truncated) == ([], 0, False)
    assert bodies(context.sent, PIES) == []


@pytest.mark.parametrize("arguments", [{"library": "x" * 201}, {"library": 3}, {"limit": 5}])
async def test_queue_arguments_are_closed(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await call(TDARR, "tdarr_queue", answers(), arguments)


# --- tdarr_stats ---------------------------------------------------------------------------------


async def test_stats_of_every_library() -> None:
    output, context = await call(TDARR, "tdarr_stats", answers())
    assert isinstance(output, td.Stats)
    assert NODES not in [r.url.path for r in context.sent]
    shows, films = output.libraries
    assert (shows.files, shows.transcodes, shows.health_checks, shows.space_saved_gb) == (
        120,
        300,
        400,
        52.5,
    )
    assert pairs(shows.transcode_status) == [
        ("Transcode success", 70),
        ("Not required", 30),
        ("Queued", 12),
        ("Transcode error", 5),
        ("Hold", 2),
        ("Transcode cancelled", 1),
    ]
    assert pairs(shows.health_check_status) == [
        ("Success", 100),
        ("Queued", 15),
        ("Error", 4),
        ("Cancelled", 1),
    ]
    assert pairs(shows.video_codecs) == [("hevc", 80), ("h264", 40)]
    assert pairs(shows.video_containers) == [("mkv", 110), ("mp4", 10)]
    assert pairs(shows.video_resolutions) == [("1080p", 90), ("4kUHD", 30)]
    assert pairs(shows.audio_codecs) == [("aac", 3)]
    assert shows.audio_containers == []
    assert films.transcode_status == []
    assert films.files == 9
    assert "hevc 80" in output.text()


async def test_odd_category_names_are_counted_as_other() -> None:
    codecs = [
        {"name": "hevc", "value": 2},
        {"name": "<script>", "value": 3},
        {"name": None, "value": 4},
        {"name": "other", "value": 1},
        {"name": "av1", "value": -2},
        {"name": "vp9"},
        "hevc",
    ]
    pies = pies_by_library({"lib-video-01": pie_stats(video={"codecs": codecs}), "lib-film-01": {}})
    output, _ = await call(TDARR, "tdarr_stats", answers(**{PIES: pies}))
    assert isinstance(output, td.Stats)
    assert [(c.name, c.files) for c in output.libraries[0].video_codecs] == [
        ("other", 8),
        ("hevc", 2),
    ]
    assert output.libraries[0].video_containers == []


async def test_categories_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(td, "MAX_CATEGORIES", 2)
    codecs = [{"name": f"c{n}", "value": n} for n in range(1, 6)]
    pies = pies_by_library({"lib-video-01": pie_stats(video={"codecs": codecs}), "lib-film-01": {}})
    output, _ = await call(TDARR, "tdarr_stats", answers(**{PIES: pies}))
    assert isinstance(output, td.Stats)
    assert [(c.name, c.files) for c in output.libraries[0].video_codecs] == [
        ("other", 6),
        ("c5", 5),
        ("c4", 4),
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {
            "totalFiles": -1,
            "totalTranscodeCount": 1.5,
            "totalHealthCheckCount": 2.5,
            "sizeDiff": "52",
        },
        {
            "totalFiles": True,
            "totalTranscodeCount": None,
            "totalHealthCheckCount": "4",
            "sizeDiff": None,
        },
    ],
)
async def test_totals_out_of_shape_are_unknown(fields: dict[str, Any]) -> None:
    pies = pies_by_library({"lib-video-01": pie_stats(**fields), "lib-film-01": {}})
    output, _ = await call(TDARR, "tdarr_stats", answers(**{PIES: pies}))
    assert isinstance(output, td.Stats)
    shows = output.libraries[0]
    assert (shows.files, shows.transcodes, shows.space_saved_gb) == (None, None, None)
    assert shows.health_checks is None


async def test_stats_of_one_library() -> None:
    output, context = await call(TDARR, "tdarr_stats", answers(), {"library": "lib-video-01"})
    assert isinstance(output, td.Stats)
    assert [s.library_id for s in output.libraries] == ["lib-video-01"]
    assert bodies(context.sent, PIES) == [{"data": {"libraryId": "lib-video-01"}}]


async def test_only_a_worker_marked_idle_true_is_idle() -> None:
    workers = {
        "w": worker(idle=1),
        "x": worker(_id="x", idle="true"),
        "y": worker(_id="y", idle=True),
    }
    output, _ = await call(TDARR, "tdarr_nodes", answers(**{NODES: {"n": node(workers=workers)}}))
    assert isinstance(output, td.Nodes)
    assert output.nodes[0].workers[0].active == 2


async def test_processing_counts_every_worker_type() -> None:
    workers = {
        kind: worker(_id=kind, workerType=kind)
        for kind in ("transcodecpu", "transcodegpu", "healthcheckcpu", "healthcheckgpu")
    }
    workers["odd"] = worker(_id="odd", workerType="transcodetpu")
    answer = {NODES: {"a": node(workers=workers), "b": node(_id="b", workers=workers)}}
    output, _ = await call(TDARR, "tdarr_queue", answers(**answer))
    assert isinstance(output, td.Queue)
    assert output.processing.model_dump() == {"transcode": 4, "health_check": 4}


async def test_a_bare_cancelled_transcode_status_counts_as_cancelled() -> None:
    status = {
        "transcode": [
            {"name": "Cancelled", "value": 2},
            {"name": "Transcode cancelled", "value": 1},
        ]
    }
    pies = pies_by_library({"lib-video-01": pie_stats(status=status), "lib-film-01": {}})
    output, _ = await call(TDARR, "tdarr_queue", answers(**{PIES: pies}))
    assert isinstance(output, td.Queue)
    assert output.libraries[0].transcode.cancelled == 3


async def test_of_two_libraries_with_one_name_the_first_is_read() -> None:
    listed = [{"_id": "lib-a", "name": "Shows"}, {"_id": "lib-b", "name": "shows"}]
    pies = pies_by_library({"lib-a": pie_stats(), "lib-b": pie_stats()})
    output, context = await call(
        TDARR, "tdarr_stats", answers(**{CRUD: listed, PIES: pies}), {"library": "SHOWS"}
    )
    assert isinstance(output, td.Stats)
    assert [s.library_id for s in output.libraries] == ["lib-a"]
    assert bodies(context.sent, PIES) == [{"data": {"libraryId": "lib-a"}}]
