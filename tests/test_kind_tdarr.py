"""Tdarr: its request list (R1: only read modes of ``cruddb``, on one collection), its optional key,
and the projections of nodes, queues and stats (R4, R5)."""

from __future__ import annotations

import json
import time
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError
from time_limit import within

from mcparr.kinds import KINDS
from mcparr.kinds import tdarr as td
from mcparr.kinds.common import unfenced
from mcparr.kinds.tdarr import REQUESTS, TDARR
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed, build_request
from mcparr.safety.redact import HELD_MARK, REDACTED, HeldSecrets, holding, redact, shows_other
from mcparr.service import MAX_RESULT_BYTES, _answer_size, allowed_for
from mcparr.tools.registry import ToolError, ToolOutput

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
        "job": {
            "version": "2",
            "start": 1765000000000,
            "type": "transcode",
            "jobId": "job-abc-1",
            "footprintId": "fp-show-1",
        },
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
        "nodeEngine": "rust",
        "protocolVersion": "rust-bootstrap-0001",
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


def libraries_and_settings(libraries: object) -> Any:
    """A cruddb that lists ``libraries``, with Pause all nodes off."""

    def crud(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["data"]["collection"] == "SettingsGlobalJSONDB":
            return httpx.Response(200, json={"_id": "globalsettings", "pauseAllNodes": False})
        return httpx.Response(200, json=libraries)

    return crud


def answers(**overrides: object) -> dict[str, object]:
    given = {
        STATUS: {"status": "good", "version": "2.87.01", "os": "linux", "uptime": 45},
        NODES: NODE_ANSWER,
        CRUD: LIBRARIES,
        PIES: pies_by_library(
            {"lib-video-01": pie_stats(), "lib-film-01": pie_stats(totalFiles=9, status={})}
        ),
        **overrides,
    }
    if isinstance(given[CRUD], list):
        given[CRUD] = libraries_and_settings(given[CRUD])
    return given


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
            tuple(sorted(r.empty_arrays)),
        )
        for r in REQUESTS.rules
    } == {
        ("GET", "/api/v2/status", "none", (), (), (), (), ()),
        ("GET", "/api/v2/get-nodes", "none", (), (), (), (), ()),
        (
            "POST",
            "/api/v2/cruddb",
            "json",
            (
                ("data.collection", "SettingsGlobalJSONDB"),
                ("data.docID", "globalsettings"),
                ("data.mode", "getById"),
            ),
            (),
            (),
            (),
            (),
        ),
        (
            "POST",
            "/api/v2/cruddb",
            "json",
            (("data.collection", "LibrarySettingsJSONDB"), ("data.mode", "getAll")),
            (),
            (),
            (),
            (),
        ),
        # One file's record, by its path only (#118): no other collection or mode.
        (
            "POST",
            "/api/v2/cruddb",
            "json",
            (("data.collection", "FileJSONDB"), ("data.mode", "getById")),
            ("data.docID",),
            (),
            (),
            (),
        ),
        # A search of the stored files by the text of a path (#498): the text free, the size
        # bounds pinned.
        (
            "POST",
            "/api/v2/search-db",
            "json",
            (("data.greaterThanGB", 0), ("data.lessThanGB", 10000)),
            ("data.string",),
            (),
            (),
            (),
        ),
        ("POST", "/api/v2/stats/get-pies", "json", (), ("data.libraryId",), (), (), ()),
        *(
            (
                "POST",
                "/api/v2/client/status-tables",
                "json",
                (("data.opts.table", table), ("data.start", 0)),
                ("data.pageSize",),
                (),
                (),
                ("data.filters", "data.sorts"),
            )
            for table in ("table3", "table6")
        ),
        (
            "POST",
            "/api/v2/list-footprintId-reports",
            "json",
            (),
            ("data.footprintId",),
            (),
            (),
            (),
        ),
        ("GET", "/api/v2/job-reports/{job_id}", "none", (), (), (), (), ()),
        # The healthy table, newest health check first (#118): start and page size free, the
        # sort pinned (below).
        (
            "POST",
            "/api/v2/client/status-tables",
            "json",
            (("data.opts.table", "table5"),),
            ("data.pageSize", "data.start"),
            (),
            (),
            ("data.filters",),
        ),
    }
    assert {r.name: dict(r.fixed_arrays) for r in REQUESTS.rules if r.fixed_arrays} == {
        "healthy": {"data.sorts": ({"id": "lastHealthCheckDate", "desc": True},)}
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
    assert [t.name for t in TDARR.tools] == [
        "tdarr_nodes",
        "tdarr_queue",
        "tdarr_stats",
        "tdarr_failed",
        "tdarr_job",
        "tdarr_missing_video",
        "tdarr_file",
    ]


def test_each_tool_holds_only_its_own_requests() -> None:
    assert allowed_for(tool(TDARR, "tdarr_nodes"), KINDS) == {
        "tdarr": frozenset({"nodes", "pause_all"})
    }
    assert allowed_for(tool(TDARR, "tdarr_queue"), KINDS) == {
        "tdarr": frozenset({"libraries", "pies", "nodes", "pause_all"})
    }
    assert allowed_for(tool(TDARR, "tdarr_stats"), KINDS) == {
        "tdarr": frozenset({"libraries", "pies"})
    }
    assert allowed_for(tool(TDARR, "tdarr_failed"), KINDS) == {
        "tdarr": frozenset(
            {"libraries", "failed_transcodes", "failed_health_checks", "reports", "report"}
        )
    }
    assert allowed_for(tool(TDARR, "tdarr_job"), KINDS) == {
        "tdarr": frozenset({"reports", "report"})
    }
    assert allowed_for(tool(TDARR, "tdarr_missing_video"), KINDS) == {
        "tdarr": frozenset({"libraries", "healthy", "reports", "report", "file"})
    }
    assert allowed_for(tool(TDARR, "tdarr_file"), KINDS) == {
        "tdarr": frozenset({"libraries", "file", "search"})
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


async def test_a_status_without_a_version_key_is_not_tdarrs() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    client = make_client(handler)
    try:
        assert TDARR.probe is not None
        with pytest.raises(ToolError, match="not in the expected shape"):
            await TDARR.probe(client)
    finally:
        await client.aclose()


@pytest.mark.parametrize("status", [{"version": "not a version!"}, {"version": 3}])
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
    assert [(r.method, r.url.path) for r in context.sent] == [("GET", NODES), ("POST", CRUD)]
    assert output.total == 2
    assert not output.truncated
    busy, idle = output.nodes
    assert busy.node_id == "node-busy-1"
    assert busy.name == fenced("node.name", "BusyNode")
    assert busy.version is None  # Tdarr 3.11 sends no node version
    assert busy.engine == "rust"
    assert "rust-bootstrap" not in dumped(output)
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
        "footprint_id": "fp-show-1",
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


async def test_a_worker_limit_not_given_is_a_question_mark_in_the_text() -> None:
    found = {"node-busy-1": node(workerLimits={"transcodecpu": 2, "transcodegpu": "many"})}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**{NODES: found}))
    assert isinstance(output, td.Nodes)
    text = output.text()
    assert "transcodecpu 1/2, transcodegpu 0/?, healthcheckcpu 0/?, healthcheckgpu 1/?" in text
    assert "None" not in text


async def test_the_text_names_each_nodes_engine_and_version() -> None:
    """The text a client reads gives each node's engine, and its version or that it is unknown
    (Tdarr 3.11 sends none, and a malformed one is not reported), as the structured result does
    (#344)."""
    found = {
        "a": node(_id="a", nodeName="EngineOnly"),
        "b": node(_id="b", nodeName="VersionOnly", nodeVersion="2.17.01"),
        "c": node(_id="c", nodeName="Both", nodeVersion="2.17.01"),
        "d": node(_id="d", nodeName="Neither"),
        "e": node(_id="e", nodeName="Malformed", nodeVersion="x y"),
    }
    for bare in ("b", "d", "e"):
        found[bare].pop("nodeEngine")
    output, _ = await call(TDARR, "tdarr_nodes", answers(**{NODES: found}))
    assert isinstance(output, td.Nodes)
    text = output.text()
    for name, about in (
        ("EngineOnly", ", engine rust, version unknown: "),
        ("VersionOnly", ", version 2.17.01: "),
        ("Both", ", engine rust, version 2.17.01: "),
        ("Neither", ", version unknown: "),
        ("Malformed", ", version unknown: "),
    ):
        assert f"\n{fenced('node.name', name)}{about}transcodecpu " in text
    assert "None" not in text
    assert "x y" not in text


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


async def test_node_version_is_read_from_node_version_when_an_older_tdarr_sends_it() -> None:
    answer = {NODES: {"n": node(nodeVersion="2.87.01")}}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**answer))
    assert isinstance(output, td.Nodes)
    [found] = output.nodes
    assert found.version == "2.87.01"
    assert found.engine == "rust"


@pytest.mark.parametrize(
    "engine", ["Rust", "rust bootstrap", "a" * 33, "", "<<untrusted>>", 7, None, ["rust"]]
)
async def test_node_engine_outside_its_pattern_is_null(engine: object) -> None:
    answer = {NODES: {"n": node(nodeEngine=engine)}}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**answer))
    assert isinstance(output, td.Nodes)
    [found] = output.nodes
    assert found.engine is None


@pytest.mark.parametrize("engine", ["rust", "a", "node-2", "a" * 32])
async def test_node_engine_inside_its_pattern_is_kept(engine: str) -> None:
    answer = {NODES: {"n": node(nodeEngine=engine)}}
    output, _ = await call(TDARR, "tdarr_nodes", answers(**answer))
    assert isinstance(output, td.Nodes)
    [found] = output.nodes
    assert found.engine == engine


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
        ("POST", CRUD),
    ]
    assert bodies(context.sent, CRUD) == [
        {"data": {"collection": "LibrarySettingsJSONDB", "mode": "getAll"}},
        {
            "data": {
                "collection": "SettingsGlobalJSONDB",
                "mode": "getById",
                "docID": "globalsettings",
            }
        },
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


SHARED_NAME = [
    {"_id": "lib-a", "name": "Shows"},
    {"_id": "lib-c", "name": "Films"},
    {"_id": "lib-b", "name": "shows"},
]


@pytest.mark.parametrize("name", ["tdarr_stats", "tdarr_queue"])
async def test_a_name_two_libraries_share_is_an_error_that_lists_their_ids(name: str) -> None:
    asked: list[httpx.Request] = []

    def pies(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"pieStats": pie_stats()})

    found = answers(**{CRUD: SHARED_NAME, PIES: pies})
    with pytest.raises(ToolError, match=r"2 libraries with that name .*: lib-a, lib-b$"):
        await call(TDARR, name, found, {"library": "SHOWS"})
    assert asked == []


async def test_of_two_libraries_with_one_name_either_can_be_read_by_its_id() -> None:
    pies = pies_by_library({"lib-a": pie_stats(), "lib-b": pie_stats()})
    output, context = await call(
        TDARR, "tdarr_stats", answers(**{CRUD: SHARED_NAME, PIES: pies}), {"library": "lib-b"}
    )
    assert isinstance(output, td.Stats)
    assert [s.library_id for s in output.libraries] == ["lib-b"]
    assert bodies(context.sent, PIES) == [{"data": {"libraryId": "lib-b"}}]


async def test_a_library_id_is_matched_before_another_library_of_that_name() -> None:
    listed = [{"_id": "lib-a", "name": "lib-b"}, {"_id": "lib-b", "name": "Shows"}]
    pies = pies_by_library({"lib-a": pie_stats(), "lib-b": pie_stats()})
    output, _ = await call(
        TDARR, "tdarr_stats", answers(**{CRUD: listed, PIES: pies}), {"library": "lib-b"}
    )
    assert isinstance(output, td.Stats)
    assert [s.library_id for s in output.libraries] == ["lib-b"]


async def test_the_ids_of_a_shared_name_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(td, "MAX_LIBRARIES", 2)
    with pytest.raises(ToolError, match=r"3 libraries with that name .*: lib-a, lib-b, \.\.\.$"):
        await call(
            TDARR,
            "tdarr_stats",
            answers(**{CRUD: [*SHARED_NAME, {"_id": "lib-d", "name": "SHOWS"}]}),
            {"library": "shows"},
        )


# --- tdarr_failed and tdarr_job: the requests (R1) -----------------------------------------------

TABLES = "/api/v2/client/status-tables"
REPORTS = "/api/v2/list-footprintId-reports"


def report_path(job_id: str) -> str:
    return f"/api/v2/job-reports/{job_id}"


def table_body(table: str, **data: object) -> dict[str, object]:
    return {
        "data": {
            "start": 0,
            "pageSize": 10,
            "filters": [],
            "sorts": [],
            "opts": {"table": table},
            **data,
        }
    }


def test_the_failed_tables_match_as_built() -> None:
    for name, table in (("failed_transcodes", "table3"), ("failed_health_checks", "table6")):
        request = build_request(REQUESTS, name, BASE, body={"data.pageSize": 10})
        assert json.loads(request.content) == table_body(table)
        assert REQUESTS.match(request).name == name
        assert REQUESTS.match(post(TABLES, table_body(table))).name == name


@pytest.mark.parametrize(
    "body",
    [
        table_body("table1"),  # the queues are not on the list
        table_body("table4"),
        table_body("table0"),
        table_body("table3", start=50),
        table_body("table3", filters=[{"id": "DB", "value": "lib-video-01"}]),
        table_body("table3", sorts=[{"id": "lastTranscodeDate", "desc": True}]),
        table_body("table3", opts={"table": "table3", "dbID": "lib-video-01"}),
        table_body("table3", opts={"table": "table3", "setAll": True, "updatedObj": {"a": 1}}),
        table_body("table3", opts={"table": "table3", "applyToAllStaged": True, "verdict": "x"}),
        table_body("table3", opts={"table": "table3", "csv": True}),
        table_body("table3", opts={}),
        {"data": {"start": 0, "pageSize": 10, "filters": [], "opts": {"table": "table3"}}},
        {"data": {"start": 0, "pageSize": 10, "opts": {"table": "table3"}}},
        {"data": table_body("table3")["data"], "opts": {"setAll": True}},
    ],
)
def test_a_status_table_body_off_its_pin_is_refused(body: object) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(post(TABLES, body))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v2/client/kill-worker"),
        ("POST", "/api/v2/client/alter-worker-limit"),
        ("POST", "/api/v2/client/staged"),
        ("POST", "/api/v2/client/status-tables/x"),
        ("POST", "/api/v2/read-job-file"),
        ("POST", "/api/v2/search-job-reports"),
        ("POST", "/api/v2/delete-job-report"),
        ("POST", "/api/v2/delete-job-reports"),
        ("POST", "/api/v2/job-reports/job-1"),
        ("GET", "/api/v2/job-reports"),
        ("GET", "/api/v2/job-reports/job-1/download"),
        ("GET", "/api/v2/job-reports/a/b"),
        ("GET", "/api/v2/list-footprintId-reports"),
    ],
)
def test_other_table_and_report_requests_are_refused(method: str, path: str) -> None:
    body = table_body("table3") if method == "POST" else None
    request = post(path, body) if body is not None else httpx.Request(method, f"{BASE}{path}")
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(request)


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"footprintId": "fp-1", "jobId": "job-1"}},
        {"data": {"footprintId": {"$ne": ""}}},
        {"data": {"footprintId": []}},
        {"data": {"footprintId": "fp-1"}, "x": 1},
    ],
)
def test_a_reports_body_off_its_pin_is_refused(body: object) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(post(REPORTS, body))


def test_a_job_id_is_one_path_segment() -> None:
    request = build_request(REQUESTS, "report", BASE, path={"job_id": "job-1"})
    assert request.url.path == "/api/v2/job-reports/job-1"
    for bad in ("a/b", "..", ""):
        with pytest.raises(ValueError, match="path argument"):
            build_request(REQUESTS, "report", BASE, path={"job_id": bad})


# --- tdarr_failed --------------------------------------------------------------------------------


def row(**fields: Any) -> dict[str, Any]:
    return {
        "_id": "/media/shows/Example Show/Example Show S01E02.mkv",
        "file": "/media/shows/Example Show/Example Show S01E02.mkv",
        "DB": "lib-video-01",
        "footprintId": "fp-show-2",
        "TranscodeDecisionMaker": "Transcode error",
        "HealthCheck": "Success",
        "lastTranscodeDate": 1765000300000,
        "lastHealthCheckDate": 1765000000000,
        "file_size": 4500.0,
        "ffProbeData": {"format": {"filename": "/media/shows/x.mkv", "tags": {"title": LEAKY}}},
        "history": "x",
        **fields,
    }


TRANSCODE_ROWS = [
    row(),
    row(
        file="/media/films/Example Film (2001).mp4",
        DB="lib-film-01",
        footprintId="fp-film-1",
        TranscodeDecisionMaker="Transcode cancelled",
        lastTranscodeDate=1765000100,
    ),
]
HEALTH_ROWS = [
    row(
        file="/media/shows/Example Show/Broken.mkv",
        footprintId="fp-broken",
        TranscodeDecisionMaker="Queued",
        HealthCheck="Error",
        lastHealthCheckDate=1765000200000,
    ),
]

REPORT_TEXT = "\n".join(
    [
        "2025-12-06T05:46:40.000Z fp:Node[node-busy-1]:Worker[w]:Job start",
        'Running: ffmpeg -i "/media/shows/Example Show/Example Show S01E02.mkv" out.mkv',
        f"Plugin log: notify {LEAKY}",
        "No errors in stream 0:1",
        "[hevc @ 0x55d0] Error while decoding stream #0:0: Invalid data found",
        "Conversion failed!",
        "",
        "2025-12-06T05:47:40.000Z fp:Node[node-busy-1]:Worker[w]:Job end",
        "   ",
    ]
)


def report(job_id: str, text: object = REPORT_TEXT, **record: Any) -> dict[str, Any]:
    return {
        "jobId": job_id,
        "filename": f"/app/server/Tdarr/DB2/JobReports/fp()2()transcode()({job_id})()1.txt",
        "downloadPath": f"/api/v2/job-reports/{job_id}/download",
        "text": text,
        "isJobRunning": False,
        "jobReportExists": True,
        "sizeBytes": 812,
        "job": {"jobId": job_id, "type": "transcode", "fileId": "/media/shows/x.mkv"},
        "jobRecord": {
            "status": "Transcode error",
            "start": 1765000005000,  # the job record's start, after the report name's
            "end": 1765000060000,
            "nodeNames": ["BusyNode"],
            "job": {"fileId": "/media/shows/x.mkv"},
            **record,
        },
    }


def name(footprint: str, job_id: str, start: int, kind: str = "transcode") -> str:
    return f"{footprint}()2(){kind}(){job_id}(){start}.txt"


REPORT_NAMES = {
    "fp-show-2": [
        name("fp-show-2", "job-old", 1764000000000),
        name("fp-show-2", "job-new", 1765000000000),
        name("fp-other", "job-other", 1766000000000),  # another file's report
        # later, but not in Tdarr's form: never read, and never a path
        name("fp-show-2", "a/b", 1767000000000),
        name("fp-show-2", "..", 1767000000000),
        name("fp-show-2", "job%2F1", 1767000000000),
        name("fp-show-2", "jöb", 1767000000000),
        "fp-show-2()2()transcode()job-x()\u0661\u0667\u0666\u0667.txt",
        name("fp-show-2", "x" * 65, 1767000000000),
        "not a report name.txt",
        7,
    ],
    "fp-film-1": [],
    "fp-broken": [name("fp-broken", "job-hc", 1765000200000, kind="healthcheck")],
}


def tables_answer(transcode: object = None, health: object = None) -> Any:
    by_table = {
        "table3": {"array": TRANSCODE_ROWS, "totalCount": 7} if transcode is None else transcode,
        "table6": {"array": HEALTH_ROWS, "totalCount": 1} if health is None else health,
    }

    def answer(request: httpx.Request) -> httpx.Response:
        table = json.loads(request.content)["data"]["opts"]["table"]
        return httpx.Response(200, json=by_table[table])

    return answer


def names_answer(by_footprint: dict[str, object] = REPORT_NAMES) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        wanted = json.loads(request.content)["data"]["footprintId"]
        return httpx.Response(200, json=by_footprint.get(wanted, []))

    return answer


def reduced(line: str) -> str:
    """What the tool shows of ``line`` as a report line."""
    return "\n".join(td._lines({"text": line}))


def failed_answers(**overrides: object) -> dict[str, object]:
    return {
        CRUD: LIBRARIES,
        TABLES: tables_answer(),
        REPORTS: names_answer(),
        report_path("job-new"): report("job-new"),
        report_path("job-old"): report("job-old", text="old report: everything failed"),
        report_path("job-hc"): report("job-hc", text="Health check\nffprobe: error reading header"),
        **overrides,
    }


async def test_failed_files_newest_first_with_their_error_lines() -> None:
    output, context = await call(TDARR, "tdarr_failed", failed_answers())
    assert isinstance(output, td.Failed)
    assert bodies(context.sent, TABLES) == [table_body("table3"), table_body("table6")]
    assert bodies(context.sent, REPORTS) == [
        {"data": {"footprintId": "fp-show-2"}},
        {"data": {"footprintId": "fp-broken"}},
        {"data": {"footprintId": "fp-film-1"}},
    ]
    assert [r.url.path for r in context.sent if r.method == "GET"] == [
        report_path("job-new"),  # the latest of fp-show-2's reports, not the old one
        report_path("job-hc"),
    ]
    show, broken, film = output.files
    assert show.model_dump() == {
        "check": "transcode",
        "file": fenced("worker.file", "Example Show S01E02.mkv"),
        "library_id": "lib-video-01",
        "library": fenced("library.name", "Shows"),
        "status": "Transcode error",
        "failed_at": "2025-12-06T05:51:40Z",
        "footprint_id": "fp-show-2",
        "error": fenced("report.error", "Conversion failed!"),
    }
    assert broken.check == "health_check"
    assert broken.status == "Error"
    assert broken.failed_at == "2025-12-06T05:50:00Z"
    assert broken.error == fenced("report.error", "ffprobe: error reading header")
    assert film.status == "Transcode cancelled"
    assert film.error is None  # no report
    assert (output.total, output.returned, output.truncated) == (8, 3, True)
    assert output.reports_unavailable == 0
    out = dumped(output)
    for secret in ("/media", "user@example.com", "fake-api-key-6666", "ffProbe", "203.0.113.5"):
        assert secret not in out
    assert "8 failed files, 3 shown" in output.text()


async def test_failed_files_of_one_check_only() -> None:
    output, context = await call(TDARR, "tdarr_failed", failed_answers(), {"check": "health_check"})
    assert isinstance(output, td.Failed)
    assert bodies(context.sent, TABLES) == [table_body("table6")]
    assert [f.check for f in output.files] == ["health_check"]
    assert (output.total, output.truncated) == (1, False)


async def test_the_limit_is_the_page_size_and_the_cut() -> None:
    output, context = await call(TDARR, "tdarr_failed", failed_answers(), {"limit": 1})
    assert isinstance(output, td.Failed)
    assert [b["data"]["pageSize"] for b in bodies(context.sent, TABLES)] == [1, 1]  # type: ignore[index]
    assert [f.footprint_id for f in output.files] == ["fp-show-2"]
    assert bodies(context.sent, REPORTS) == [{"data": {"footprintId": "fp-show-2"}}]


async def test_a_file_with_no_time_is_last_and_one_without_a_footprint_has_no_report() -> None:
    rows = [row(lastTranscodeDate="soon", footprintId="a/b"), row(footprintId="fp-show-2")]
    answer = tables_answer(transcode={"array": rows, "totalCount": 2}, health={"array": []})
    output, context = await call(TDARR, "tdarr_failed", failed_answers(**{TABLES: answer}))
    assert isinstance(output, td.Failed)
    assert [(f.footprint_id, f.failed_at) for f in output.files] == [
        ("fp-show-2", "2025-12-06T05:51:40Z"),
        (None, None),
    ]
    assert bodies(context.sent, REPORTS) == [{"data": {"footprintId": "fp-show-2"}}]


@pytest.mark.parametrize(
    ("overrides", "unavailable"),
    [
        ({report_path("job-new"): None}, 1),  # 404
        ({report_path("job-new"): ["not", "an", "object"]}, 1),
        # the list of reports fails for each file
        ({REPORTS: lambda _: httpx.Response(200, json={"names": []})}, 2),
        ({REPORTS: lambda _: httpx.Response(500)}, 2),
    ],
)
async def test_a_report_that_cannot_be_read_costs_only_its_error_line(
    overrides: dict[str, object], unavailable: int
) -> None:
    output, _ = await call(
        TDARR, "tdarr_failed", failed_answers(**overrides), {"check": "transcode"}
    )
    assert isinstance(output, td.Failed)
    assert [f.error for f in output.files] == [None, None]
    assert output.reports_unavailable == unavailable


async def stall(_: httpx.Request) -> httpx.Response:
    """A Tdarr that never answers."""
    await anyio.sleep_forever()
    raise AssertionError("never answered")


def names_or_stall(stalled: str) -> Any:
    """The report names of every file but ``stalled``, whose request never gets an answer."""
    listed = names_answer()

    async def answer(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["data"]["footprintId"] == stalled:
            return await stall(request)
        response: httpx.Response = listed(request)
        return response

    return answer


@pytest.mark.parametrize(
    "overrides",
    [{report_path("job-hc"): stall}, {REPORTS: names_or_stall("fp-broken")}],
    ids=["report", "report names"],
)
async def test_reports_not_read_in_time_are_counted_and_the_files_still_returned(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object]
) -> None:
    monkeypatch.setattr(td, "REPORTS_MARGIN_SECONDS", 2.5)
    output: ToolOutput | None = None
    # The call's deadline, as the server sets one; the reports stop 2.5 seconds before it.
    with anyio.move_on_after(4.0) as deadline:
        output, context = await call(TDARR, "tdarr_failed", failed_answers(**overrides))
    assert not deadline.cancelled_caught
    assert isinstance(output, td.Failed)
    show, broken, film = output.files
    assert show.error == fenced("report.error", "Conversion failed!")
    # fp-broken's report never came, and fp-film-1's was never asked for: both have no error
    # line, and both are counted in reports_unavailable.
    assert (broken.footprint_id, broken.error) == ("fp-broken", None)
    assert (film.footprint_id, film.error) == ("fp-film-1", None)
    assert {"data": {"footprintId": "fp-film-1"}} not in bodies(context.sent, REPORTS)
    assert output.reports_unavailable == 2
    assert (output.total, output.returned, output.truncated) == (8, 3, True)
    shown = "8 failed files, 3 shown; 2 files' reports not read or unreadable, so no error line"
    assert shown in output.text()


async def test_no_report_is_read_once_the_call_is_nearly_out_of_time() -> None:
    output: ToolOutput | None = None
    # Less time left than the margin: the files are listed, and every report is counted unread.
    with anyio.move_on_after(td.REPORTS_MARGIN_SECONDS / 2) as deadline:
        output, context = await call(TDARR, "tdarr_failed", failed_answers())
    assert not deadline.cancelled_caught
    assert isinstance(output, td.Failed)
    assert [f.footprint_id for f in output.files] == ["fp-show-2", "fp-broken", "fp-film-1"]
    assert [f.error for f in output.files] == [None, None, None]
    assert bodies(context.sent, REPORTS) == []
    assert output.reports_unavailable == 3


async def test_a_file_without_a_footprint_is_not_counted_as_a_report_not_read() -> None:
    rows = [row(), row(footprintId=None, lastTranscodeDate=1765000100)]
    answer = tables_answer(transcode={"array": rows, "totalCount": 2}, health={"array": []})
    with anyio.move_on_after(td.REPORTS_MARGIN_SECONDS / 2):
        output, _ = await call(TDARR, "tdarr_failed", failed_answers(**{TABLES: answer}))
    assert isinstance(output, td.Failed)
    assert [f.footprint_id for f in output.files] == ["fp-show-2", None]
    assert output.reports_unavailable == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("all fine\nno problem here", None),
        ("an error early\nthen fine", "an error early"),
        ("Task finished with error code 1\nCleaning up", "Task finished with error code 1"),
        ("ERRORS: 2\nok", "ERRORS: 2"),
        ("terrorist.mkv done\nmirrored", None),  # a word, not an error
        (7, None),
        (None, None),
    ],
)
async def test_the_error_line_is_the_last_that_names_an_error(
    text: object, expected: str | None
) -> None:
    answers_ = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers_, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == (fenced("report.error", expected) if expected else None)


_AT = "2026-01-01T12:00:00.000Z"
_BY = f"{_AT} job-new:Node[Node1]:Worker[worker-1]:"
# The end of a report from Tdarr 3.11 whose transcode a plugin failed (#439).
PLUGIN_FAILED = "\n".join(
    [
        f"{_BY}Error Error: New file size not within limits. lowerBound is 40%",
        f"{_AT}     at Object.plugin (/app/plugins/size_check.js:66:11)",
        f"{_AT} {_BY}Worker config: {{",
        f'{_AT}   "infoLog": "File is already hevc. \\n",',
        f'{_AT}   "error": true',
        f"{_AT} }}",
        f"{_AT} Pre-processing - size_check\u2612Plugin error! Error: "
        "New file size not within limits. New file has size 0.304 MB. lowerBound is 40%",
        f"{_AT}     at Object.plugin (/app/plugins/size_check.js:66:11)",
        f"{_AT} ",
        f"{_BY}Worker config [-error-]:",
        f"{_BY}[Step W10] Worker processing end",
        f"{_BY}Successfully updated server with verdict: transcodeError",
    ]
)


async def test_the_error_of_a_job_that_a_plugin_failed_says_why() -> None:
    answers_ = failed_answers(**{report_path("job-new"): report("job-new", text=PLUGIN_FAILED)})
    output, _ = await call(TDARR, "tdarr_failed", answers_, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    error = output.files[0].error or ""
    assert "Plugin error! Error: New file size not within limits." in error
    assert "lowerBound is 40%" in error
    jobs, _ = await call(TDARR, "tdarr_job", answers_, {"footprint_id": "fp-show-2", "jobs": 1})
    assert isinstance(jobs, td.Jobs)
    assert jobs.jobs[0].error == error


@pytest.mark.parametrize(
    ("line", "says"),
    [
        (f"{_BY}Worker config [-error-]:", False),
        (f"{_BY}Worker config [-ERROR-]  ", False),
        ('"error": true', False),
        (f'{_AT}   "error": false,', False),
        (f"{_BY}Worker config [-error-]: no such encoder", True),
        ('"error": "no such encoder"', True),
        ('"error": true, no such encoder', True),
        ('{"error": true, "message": "no such encoder"}', True),
        ("Conversion failed!", True),
        ("[-error-]: x", True),
        # A message before the mark is one, whatever Tdarr writes behind it.
        ("Conversion failed! [-error-]", True),
        ("ffmpeg exited with code 1: Conversion failed! [-error-]:", True),
        ('Plugin said "error": true', True),
    ],
)
async def test_a_line_that_says_only_that_there_was_an_error_is_not_the_error(
    line: str, says: bool
) -> None:
    text = f"the first error is here\n{line}\ndone"
    answers_ = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers_, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert ("the first error" not in (output.files[0].error or "")) is says


async def test_a_hidden_line_with_a_message_before_the_mark_is_the_error() -> None:
    text = "the first error is here\nError in /data/My fake/key-0000/x could not be read [-error-]:"
    answers_ = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    with holding(HeldSecrets(["fake/key-0000"])):
        output, _ = await call(TDARR, "tdarr_failed", answers_, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", "[REDACTED]")


async def test_a_heading_with_a_hidden_name_before_it_is_not_the_error_either() -> None:
    text = "the first error is here\n/My fake/key-0000/x:Worker config [-error-]:"
    answers_ = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    with holding(HeldSecrets(["fake/key-0000"])):
        output, _ = await call(TDARR, "tdarr_failed", answers_, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", "the first error is here")


async def test_only_the_end_of_a_long_report_is_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(td, "MAX_SCANNED_LINES", 2)
    text = "the error is here\nfine\nfine"
    answers_ = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(TDARR, "tdarr_failed", answers_, {"check": "transcode", "limit": 1})
    assert isinstance(output, td.Failed)
    assert output.files[0].error is None


@pytest.mark.parametrize(
    ("transcode", "health"),
    [
        ({"rows": []}, {"array": []}),
        ({"array": "x"}, {"array": []}),
        ([], {"array": []}),
        ({"array": []}, "x"),
    ],
)
async def test_a_status_table_out_of_shape_is_an_error(transcode: object, health: object) -> None:
    answer = tables_answer(transcode=transcode, health=health)
    with pytest.raises(ToolError, match="expected shape"):
        await call(TDARR, "tdarr_failed", failed_answers(**{TABLES: answer}))


async def test_odd_rows_are_skipped_and_counts_kept() -> None:
    answer = tables_answer(
        transcode={"array": ["x", row(DB=7, TranscodeDecisionMaker="<b>")], "totalCount": -3},
        health={"array": [], "totalCount": 2.5},
    )
    output, _ = await call(TDARR, "tdarr_failed", failed_answers(**{TABLES: answer}))
    assert isinstance(output, td.Failed)
    [found] = output.files
    assert (found.library_id, found.library, found.status) == (None, None, None)
    assert (output.total, output.truncated) == (1, False)


async def test_no_failed_files() -> None:
    answer = tables_answer(transcode={"array": [], "totalCount": 0}, health={"array": []})
    output, context = await call(TDARR, "tdarr_failed", failed_answers(**{TABLES: answer}))
    assert isinstance(output, td.Failed)
    assert (output.files, output.total, output.truncated) == ([], 0, False)
    assert bodies(context.sent, REPORTS) == []


@pytest.mark.parametrize(
    "arguments", [{"limit": 26}, {"limit": 0}, {"check": "transcodes"}, {"footprint_id": "x"}]
)
async def test_failed_arguments_are_closed(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await call(TDARR, "tdarr_failed", failed_answers(), arguments)


# --- tdarr_job -----------------------------------------------------------------------------------


async def test_one_files_jobs_latest_first() -> None:
    output, context = await call(
        TDARR, "tdarr_job", failed_answers(), {"footprint_id": "fp-show-2"}
    )
    assert isinstance(output, td.Jobs)
    assert bodies(context.sent, REPORTS) == [{"data": {"footprintId": "fp-show-2"}}]
    assert [r.url.path for r in context.sent if r.method == "GET"] == [
        report_path("job-new"),
        report_path("job-old"),
    ]
    assert (output.footprint_id, output.total, output.truncated) == ("fp-show-2", 2, False)
    new, old = output.jobs
    assert new.model_dump() == {
        "job_id": "job-new",
        "kind": "transcode",
        "outcome": "Transcode error",
        "running": False,
        "started": "2025-12-06T05:46:45Z",
        "ended": "2025-12-06T05:47:40Z",
        "error": fenced("report.error", "Conversion failed!"),
        # The codec's own line above it, without its address (#362).
        "detail": fenced(
            "report.line", "[hevc] Error while decoding stream #0:0: Invalid data found"
        ),
        "frames": None,
        "decoded_seconds": None,
        "implied_fps": None,
        "lines": [
            fenced("report.line", line)
            for line in (
                "2025-12-06T05:46:40.000Z Job start",
                'Running: ffmpeg -i "Example Show S01E02.mkv" out.mkv',
                "Plugin log: notify [REDACTED-EMAIL] [REDACTED-IP] "
                "http://[REDACTED-IP]/x?apikey=[REDACTED]",
                "No errors in stream 0:1",
                "[hevc @ 0x55d0] Error while decoding stream #0:0: Invalid data found",
                "Conversion failed!",
                "2025-12-06T05:47:40.000Z Job end",
            )
        ],
        "lines_truncated": False,
    }
    assert old.error == fenced("report.error", "old report: everything failed")
    out = dumped(output)
    for secret in (
        "/app/server",
        "download",
        "BusyNode",
        "node-busy-1",
        "/media",
        "user@example.com",
        "203.0.113.5",
    ):
        assert secret not in out
    assert "2 job reports for fp-show-2" in output.text()


async def test_jobs_and_lines_are_bounded() -> None:
    arguments = {"footprint_id": "fp-show-2", "jobs": 1, "lines": 1}
    output, context = await call(TDARR, "tdarr_job", failed_answers(), arguments)
    assert isinstance(output, td.Jobs)
    assert [r.url.path for r in context.sent if r.method == "GET"] == [report_path("job-new")]
    assert (output.total, output.truncated) == (2, True)
    [new] = output.jobs
    assert new.lines == [fenced("report.line", "2025-12-06T05:47:40.000Z Job end")]
    assert new.lines_truncated
    assert new.error == fenced("report.error", "Conversion failed!")  # found beyond the lines shown


async def test_a_job_without_its_record_takes_its_start_from_its_name() -> None:
    bare = {"text": "fine", "isJobRunning": "yes", "jobRecord": "x"}
    answers_ = failed_answers(**{report_path("job-hc"): bare})
    output, _ = await call(TDARR, "tdarr_job", answers_, {"footprint_id": "fp-broken"})
    assert isinstance(output, td.Jobs)
    [job] = output.jobs
    assert (job.kind, job.outcome, job.running, job.ended) == ("healthcheck", None, None, None)
    assert job.started == "2025-12-06T05:50:00Z"
    assert (job.error, job.lines) == (None, [fenced("report.line", "fine")])


async def test_a_file_with_no_reports() -> None:
    output, context = await call(
        TDARR, "tdarr_job", failed_answers(), {"footprint_id": "fp-film-1"}
    )
    assert isinstance(output, td.Jobs)
    assert (output.jobs, output.total, output.truncated) == ([], 0, False)
    assert [r.method for r in context.sent] == ["POST"]


async def test_a_report_that_cannot_be_read_fails_the_call() -> None:
    answers_ = failed_answers(**{report_path("job-new"): None})
    with pytest.raises(ServiceError):
        await call(TDARR, "tdarr_job", answers_, {"footprint_id": "fp-show-2"})


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"footprint_id": "../x"},
        {"footprint_id": "fp 1"},
        {"footprint_id": '","x":"'},
        {"footprint_id": "x" * 65},
        {"footprint_id": ""},
        {"footprint_id": "fp-1", "jobs": 11},
        {"footprint_id": "fp-1", "lines": 501},
        {"footprint_id": "fp-1", "lines": 0},
    ],
)
async def test_job_arguments_are_closed(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await call(TDARR, "tdarr_job", failed_answers(), arguments)


async def test_at_the_largest_arguments_the_result_fits() -> None:
    """A result over the size a client takes is cut: report lines share a byte budget."""
    footprint = "fp-big"
    names = [name(footprint, f"job-{n}", 1765000000000 + n) for n in range(12)]
    worst = ["&" * 299 + "\U0001f600", "\U0001f600" * 300, "x" * 100]
    answers_: dict[str, object] = {REPORTS: names_answer({footprint: names})}
    for n in range(12):
        lines = [f"{worst[i % 3]} {i}" for i in range(600)]
        answers_[report_path(f"job-{n}")] = report(f"job-{n}", text="\n".join(lines))
    arguments = {"footprint_id": footprint, "jobs": td.MAX_REPORTS, "lines": td.MAX_LINES}
    output, _ = await call(TDARR, "tdarr_job", answers_, arguments)
    assert isinstance(output, td.Jobs)
    assert _answer_size(output, output.model_dump(mode="json"), None) <= MAX_RESULT_BYTES
    assert len(output.jobs) == td.MAX_REPORTS
    assert all(job.lines_truncated for job in output.jobs)
    latest = output.jobs[0]
    assert latest.job_id == "job-11"
    assert latest.lines[-1].endswith(" 599<</>>")  # the end of the report is kept
    assert len(latest.lines) >= len(output.jobs[-1].lines)


async def test_lines_are_kept_from_the_end_while_the_budget_lasts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    one = len(json.dumps(fenced("report.line", "line 9"))) + 2
    monkeypatch.setattr(td, "LINES_BUDGET", 3 * one)
    text = "\n".join(f"line {n}" for n in range(10))
    answers_ = failed_answers(
        **{
            report_path("job-new"): report("job-new", text=text),
            report_path("job-old"): report("job-old", text=text),
        }
    )
    output, _ = await call(TDARR, "tdarr_job", answers_, {"footprint_id": "fp-show-2", "lines": 5})
    assert isinstance(output, td.Jobs)
    new, old = output.jobs
    assert new.lines == [fenced("report.line", f"line {n}") for n in (7, 8, 9)]
    assert new.lines_truncated
    assert old.lines == []
    assert old.lines_truncated


async def test_every_line_asked_for_fits_a_short_report() -> None:
    answers_ = failed_answers(**{report_path("job-new"): report("job-new", text="a\nb")})
    output, _ = await call(
        TDARR, "tdarr_job", answers_, {"footprint_id": "fp-show-2", "jobs": 1, "lines": 2}
    )
    assert isinstance(output, td.Jobs)
    assert [len(j.lines) for j in output.jobs] == [2]
    assert not output.jobs[0].lines_truncated


async def test_the_budget_stops_at_the_first_line_that_does_not_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    short = [fenced("report.line", f"short {n}") for n in (1, 2, 3)]
    monkeypatch.setattr(td, "LINES_BUDGET", sum(len(json.dumps(s)) + 2 for s in short))
    text = "\n".join(["short 1", "L" * 200, "short 2", "short 3"])
    answers_ = failed_answers(**{report_path("job-new"): report("job-new", text=text)})
    output, _ = await call(
        TDARR, "tdarr_job", answers_, {"footprint_id": "fp-show-2", "jobs": 1, "lines": 10}
    )
    assert isinstance(output, td.Jobs)
    [job] = output.jobs
    assert job.lines == short[1:]  # contiguous from the end: short 1 is not taken after a gap
    assert job.lines_truncated  # cut by the budget, though fewer lines than asked for


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # The writer of a line: its job, node and worker.
        (
            "2025-12-06T05:46:40.000Z job-1:Node[example-node]:Worker[brave-fox]:Job start",
            "2025-12-06T05:46:40.000Z Job start",
        ),
        ("Worker[brave-fox] on Node[example-node] stopped", "Worker[] on Node[] stopped"),
        # A quoted path keeps only its last part, with spaces and on Windows too.
        (
            'Error encountered when processing "/media/TV/Example Show/Season 01/Ep 1.mkv"',
            'Error encountered when processing "Ep 1.mkv"',
        ),
        ("copy 'C:\\Media\\Films\\Film.mkv' failed", "copy 'Film.mkv' failed"),
        ('a folder "/media/shows/"', 'a folder "shows"'),
        # An unquoted path without spaces too.
        ("-i /mnt/cache/work-dir/file.mkv -o D:\\out\\x.mkv", "-i file.mkv -o x.mkv"),
        # A folder with an apostrophe, quoted or not, and an escaped quote in a quoted path.
        ('"/media/Grey\'s Anatomy/S01/ep.mkv" failed', '"ep.mkv" failed'),
        ("/media/tv/Grey's/ep.mkv failed", "ep.mkv failed"),
        ('open "/media/a\\"b/c/d.mkv"', 'open "d.mkv"'),
        # A UNC path and a long-path prefix, unquoted and quoted.
        ("read \\\\nas\\share\\tv\\ep.mkv failed", "read ep.mkv failed"),
        ("\\\\?\\C:\\media\\tv\\ep.mkv", "ep.mkv"),
        ('"\\\\nas\\share\\x.mkv"', '"x.mkv"'),
        # A network path with forward slashes, and doubled separators.
        ("read //nas/share/tv/x.mkv", "read x.mkv"),
        ("read /media//tv//x.mkv", "read x.mkv"),
        # Tdarr's file record, with its own paths and library id, is left out whole.
        (
            'Health check error fileVfileVersionLogJSONString:{"lastCliCommand":"",'
            '"sourceFile":{"_id":"/media/a/b.mkv","DB":"lib-1"}}',
            "Health check error [Tdarr's file record left out]",
        ),
        # What is not a path is kept.
        (
            "see http://example.org/a/b, 12/05/2024, a/b/c, ./rel/x and 1/2",
            "see http://example.org/a/b, 12/05/2024, a/b/c, ./rel/x and 1/2",
        ),
        (
            "[hevc @ 0x55d0] Error while decoding stream #0:0",
            "[hevc @ 0x55d0] Error while decoding stream #0:0",
        ),
    ],
)
async def test_report_lines_lose_their_writer_folders_and_file_record(
    line: str, expected: str
) -> None:
    text = f"{line}\nConversion failed!"
    answers = failed_answers()
    answers[report_path("job-new")] = report("job-new", text=text)
    output, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-show-2", "jobs": 1})
    assert isinstance(output, td.Jobs)
    assert output.jobs[0].lines == [
        fenced("report.line", expected),
        fenced("report.line", "Conversion failed!"),
    ]


async def test_a_report_line_is_redacted_as_the_one_line_the_fence_shows() -> None:
    # #167: a held value written with tabs for its spaces becomes whole once the fence turns the
    # tabs into spaces, so the line is redacted in that form.
    text = "login failed for correct\thorse\tbattery\nConversion failed!"
    answers = failed_answers()
    answers[report_path("job-new")] = report("job-new", text=text)
    with holding(HeldSecrets(["correct horse battery"])):
        output, _ = await call(
            TDARR, "tdarr_job", answers, {"footprint_id": "fp-show-2", "jobs": 1}
        )
    assert isinstance(output, td.Jobs)
    assert "horse" not in dumped(output)


def test_a_held_value_split_by_a_hidden_character_is_not_kept_in_part_of_a_path() -> None:
    # #167: the path is cut to its last part after held values are removed; a zero-width
    # character inside the value must not let the cut keep the value's last part.
    held, path = "Zq8fake/Key0000wxyz", "/media/Zq8fa\u200bke/Key0000wxyz"
    with holding(HeldSecrets([held])):
        shown = td._file_name(path)
        stored = td._stored_name(path)
        kept = td._stored_path(path)
        line = reduced(f'copy "{path}" done')
    assert shown is not None
    assert "Key0000wxyz" not in shown
    assert stored is not None
    assert "Key0000wxyz" not in stored
    assert kept is None
    assert "Key0000wxyz" not in line


def test_a_user_name_only_in_a_left_out_part_of_a_kept_name_is_not_noted() -> None:
    # #300: a name kept for a later call is noted from the part kept, not from a folder or a
    # path that is never returned.
    held = HeldSecrets(["mediafake"], watch=["mediafake"])
    with holding(held):
        assert td._stored_name("/mnt/mediafake/Movies/x.mkv") == "x.mkv"
        assert td._stored_path("/mnt/mediafake/x.mkv") is None
    assert held.seen == set()
    with holding(held):
        assert td._stored_name("/mnt/Movies/mediafake.mkv") == HELD_MARK + ".mkv"
    assert held.seen == {"mediafake"}


def test_a_user_name_in_a_folder_of_a_shown_line_is_noted_and_in_one_of_a_name_is_not() -> None:
    # Step 5 (#333): a line is masked whole before its folders are dropped, so a user name only in
    # a folder is noted, as it is in any text the masker reads. A worker's file name takes its
    # last part first, as before, and notes a name from that part alone (#300).
    held = HeldSecrets(["mediafake"], watch=["mediafake"])
    with holding(held):
        assert td._file_name("/mnt/mediafake/Movies/x.mkv") == fenced("worker.file", "x.mkv")
    assert held.seen == set()
    held.seen.clear()
    with holding(held):
        assert "mediafake" not in reduced('copy "/mnt/mediafake/Movies/x.mkv" done')
    assert held.seen == {"mediafake"}
    held.seen.clear()
    with holding(held):
        name = td._file_name("/mnt/x/mediafake-x.mkv")
    assert name is not None
    assert "mediafake" not in name
    assert held.seen == {"mediafake"}
    held.seen.clear()
    with holding(held):
        assert "mediafake" not in reduced("user mediafake signed in")
    assert held.seen == {"mediafake"}


@pytest.mark.timing
def test_a_user_name_with_a_separator_in_it_is_noted_from_the_kept_name() -> None:
    # The last separator is looked for outside held values: one inside the user name is not it.
    held = HeldSecrets(["fakedomain\\fakeuser"], watch=["fakedomain\\fakeuser"])
    with holding(held):
        name = within(3, lambda: td._stored_name("/mnt/fakedomain\\fakeuser.mkv"))
    assert name == HELD_MARK + ".mkv"
    assert held.seen == {"fakedomain\\fakeuser"}


@pytest.mark.timing
def test_a_user_name_with_a_slash_in_it_is_noted_and_not_its_folder() -> None:
    held = HeldSecrets(["fake/user", "fakeuser02"], watch=["fake/user", "fakeuser02"])
    with holding(held):
        name = within(3, lambda: td._stored_name("/srv/fakeuser02/fake/user.mkv"))
    assert name == HELD_MARK + ".mkv"
    assert held.seen == {"fake/user"}


@pytest.mark.timing
@pytest.mark.parametrize("value", ["\\fakeuser", "/fakeuser9"])
def test_a_user_name_starting_with_a_separator_is_noted_from_the_kept_name(value: str) -> None:
    # The separator the value starts with is inside it, not the last one outside it.
    held = HeldSecrets([value], watch=[value])
    with holding(held):
        within(3, lambda: td._stored_name(f"/mnt/x{value}.mkv"))
    assert held.seen == {value}


@pytest.mark.timing
def test_a_user_name_inside_a_longer_held_value_is_stepped_over_whole() -> None:
    # "bravo" is held inside the watched value: its end is not where the watched value ends.
    held = HeldSecrets(["alpha/bravo/charlie", "bravo"], watch=["alpha/bravo/charlie"])
    with holding(held):
        within(3, lambda: td._stored_name("/mnt/alpha/bravo/charlie.mkv"))
    assert held.seen == {"alpha/bravo/charlie"}


@pytest.mark.timing
def test_a_path_whose_every_separator_is_held_is_noted_whole() -> None:
    held = HeldSecrets(["fake/user"], watch=["fake/user"])
    with holding(held):
        within(3, lambda: td._stored_name("fake/user.mkv"))
    assert held.seen == {"fake/user"}


@pytest.mark.timing
def test_a_reduced_line_holding_a_user_name_with_a_separator_notes_it() -> None:
    # The reduction leaves the user name whole, so the line as written is what is noted.
    held = HeldSecrets(["fakedomain\\fakeuser"], watch=["fakedomain\\fakeuser"])
    with holding(held):
        line = within(3, lambda: reduced("file /mnt/x/fakedomain\\fakeuser.mkv done"))
    assert "fakeuser" not in line
    assert held.seen == {"fakedomain\\fakeuser"}


def test_a_user_name_past_a_line_s_cut_is_not_noted() -> None:
    held = HeldSecrets(["mediafake"], watch=["mediafake"])
    # It starts past where the line is read, which is a held value's longest form past the cut.
    line = "x" * (td.MAX_LINE_CHARS + 1000) + "mediafake signed in"
    with holding(held):
        assert "mediafake" not in reduced(line)
    assert held.seen == set()


def test_a_user_name_in_a_folder_of_a_line_cut_across_a_held_value_is_noted() -> None:
    # #331: the held value, split by a hidden character, crosses the line's cut. The line is masked
    # whole, folders too, so the name in the folder is noted (step 5, #333).
    held = HeldSecrets(["mediafake", "fake-secret-0000"], watch=["mediafake"])
    line = ("Error in /mnt/mediafake/Movies/x.mkv failed " + "a " * 1100)[: td.MAX_LINE_CHARS - 4]
    report = {"text": "ok line\n" + line + "fake-sec\u180eret-0000 tail\n"}
    with holding(held):
        error = td._report_error(report)
    assert error is not None
    assert "mediafake" not in error
    assert held.seen == {"mediafake"}


@pytest.mark.timing
def test_a_long_path_holding_a_watched_name_is_read_in_linear_time() -> None:
    held = HeldSecrets(["media", "fake-pass-0000"], watch=["media"])
    path = "/media" * (65536 // 6)
    with holding(held):
        assert within(3, lambda: td._stored_name(path)) == HELD_MARK
        assert within(3, lambda: td._file_name(path)) is not None
    assert held.seen == {"media"}


@pytest.mark.timing
@pytest.mark.parametrize(("value", "first"), [("fakedomain\\fakeuser", "/"), ("fake/user", "\\")])
def test_separators_inside_many_held_values_are_stepped_over_in_linear_time(
    value: str, first: str
) -> None:
    # Only one kind is inside a value: the other is looked for again only when a span is
    # before it. Quadratic, a megabyte took about 8 s.
    held = HeldSecrets([value], watch=[value])
    path = first + (value + "x") * ((1 << 20) // (len(value) + 1)) + ".mkv"
    with holding(held):
        within(3, lambda: td._file_name(path))
    assert held.seen == {value}


def test_a_kept_path_is_checked_without_noting_a_user_name() -> None:
    held = HeldSecrets(["fakeuser01"], watch=["fakeuser01"])
    with holding(held):
        assert td._stored_path("/mnt/fakeuser01/x.mkv") is None
        assert td._stored_path("/mnt/other/x.mkv") == "/mnt/other/x.mkv"
    assert held.seen == set()


async def test_an_error_line_is_reduced_as_report_lines_are() -> None:
    text = (
        "2025-12-06T05:46:40.000Z job-1:Node[example-node]:Worker[brave-fox]:"
        'Error encountered when processing "/media/tv/Show/Season 01/Ep.mkv" '
        'fileVfileVersionLogJSONString:{"sourceFile":{"_id":"/media/tv/Show/Ep.mkv"}}'
    )
    answers = failed_answers()
    answers[report_path("job-new")] = report("job-new", text=text)
    output, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-show-2", "jobs": 1})
    assert isinstance(output, td.Jobs)
    assert output.jobs[0].error == fenced(
        "report.error",
        '2025-12-06T05:46:40.000Z Error encountered when processing "Ep.mkv" '
        "[Tdarr's file record left out]",
    )
    out = dumped(output)
    for leak in ("/media", "example-node", "brave-fox", "sourceFile", "Season 01"):
        assert leak not in out


async def test_a_failed_file_shows_its_reduced_error_line() -> None:
    answers = failed_answers()
    answers[report_path("job-new")] = report(
        "job-new",
        text="job-1:Node[example-node]:Worker[brave-fox]:Error processing /media/tv/Show/Ep.mkv",
    )
    output, _ = await call(TDARR, "tdarr_failed", answers)
    assert isinstance(output, td.Failed)
    assert output.files[0].error == fenced("report.error", "Error processing Ep.mkv")


@pytest.mark.timing
@pytest.mark.parametrize(
    "unit",
    [
        "Node[",
        "Worker[",
        "a:Node[x]:Worker[",
        '"/a',
        '\\"/',
        "'/",
        "/a",
        "//a",
        "\\\\",
        "x" * 63 + "]",
    ],
)
async def test_a_hostile_report_is_reduced_in_linear_time(unit: str) -> None:
    # 5,000 lines (as many as are read), each longer than the cap: unbounded repeats in the
    # patterns took seconds for one such line.
    line = unit * (3_000 // len(unit))
    started = time.perf_counter()
    reduced_lines = [td._left(line[: td.MAX_LINE_CHARS]) for _ in range(td.MAX_SCANNED_LINES)]
    assert time.perf_counter() - started < 10
    assert all(len(x) <= td.MAX_LINE_CHARS for x in reduced_lines)
    # All 5,000 lines are read, and each tool masks only the lines it needs, in time that grows
    # with them: the error, the frames and the last 500 lines.
    report = {"text": "\n".join([line] * td.MAX_SCANNED_LINES)}
    started = time.perf_counter()
    assert len(td._Report(report)._raw) == td.MAX_SCANNED_LINES
    td._report_error(report)
    td._report_decoded(report)
    done = td._job_report(
        td.ReportName(name="r", kind="transcode", job_id="j", started=None), report, 500, [10**9]
    )
    assert time.perf_counter() - started < 10
    assert all(
        len(unfenced(x) or "") <= td.REPORT_LINE_LENGTH + len("…[truncated]") for x in done.lines
    )


# --- tdarr_job: decode totals (#118) -------------------------------------------------------------


def health_report(*lines: str, status: str = "Health check success") -> dict[str, Any]:
    return report("job-hc", text="\n".join(lines), status=status)


async def decoded(answer: dict[str, Any]) -> td.JobReport:
    answers_ = failed_answers(**{report_path("job-hc"): answer})
    output, _ = await call(TDARR, "tdarr_job", answers_, {"footprint_id": "fp-broken"})
    assert isinstance(output, td.Jobs)
    [job] = output.jobs
    return job


async def test_a_short_decode_is_given_as_frames_seconds_and_rate() -> None:
    # Four such episodes, which had passed their health check, decoded about a quarter of their
    # frames: 8206 over 21:46 is about 6.3 per second, where 23.976 is expected.
    job = await decoded(
        health_report(
            "frame= 4000 fps=590 q=-0.0 size=N/A time=00:10:40.00 bitrate=N/A speed=94x",
            "frame= 8206 fps=593 q=-0.0 Lsize=N/A time=00:21:46.05 bitrate=N/A speed=94.3x",
            "Health check: no errors",
        )
    )
    assert (job.frames, job.decoded_seconds, job.implied_fps) == (8206, 1306.05, 6.28)
    assert job.outcome == "Health check success"


async def test_a_whole_decode_reads_at_the_files_rate() -> None:
    job = await decoded(
        health_report("frame=31313 fps=610 q=-0.0 Lsize=N/A time=00:21:46.05 bitrate=N/A")
    )
    assert (job.frames, job.decoded_seconds, job.implied_fps) == (31313, 1306.05, 23.98)


async def test_a_report_without_a_progress_line_has_no_totals() -> None:
    job = await decoded(health_report("Health check", "ffprobe: fine"))
    assert (job.frames, job.decoded_seconds, job.implied_fps) == (None, None, None)


@pytest.mark.parametrize(
    "later",
    [
        "Plugin: thumbnail taken at frame=120 time=00:00:05.00",
        "Plugin: fps=24 thumbnail frame=120 time=00:00:05.00",
        "frame=1 fps=1 frame=2 time=00:00:01.00",
    ],
)
async def test_a_later_line_that_is_no_record_leaves_the_last_record(later: str) -> None:
    job = await decoded(health_report("frame= 8206 fps=593 time=00:21:46.05", later))
    assert (job.frames, job.decoded_seconds) == (8206, 1306.05)


async def test_a_plugin_line_naming_a_frame_is_not_a_progress_line() -> None:
    job = await decoded(
        health_report(
            "frame= 8206 fps=593 time=00:21:46.05",
            "Plugin: thumbnail taken at frame=120 time=00:00:05.00",
        )
    )
    assert (job.frames, job.decoded_seconds) == (8206, 1306.05)


async def test_an_interrupted_check_gives_what_it_decoded_with_its_outcome() -> None:
    # The numbers are what was decoded before the stop, so they read with the job's outcome.
    job = await decoded(
        health_report(
            "frame= 1200 fps=600 q=-0.0 size=N/A time=00:00:50.05 bitrate=N/A speed=25x",
            "Job cancelled",
            status="Cancelled",
        )
    )
    assert (job.frames, job.decoded_seconds, job.outcome) == (1200, 50.05, "Cancelled")


@pytest.mark.parametrize(
    "line",
    [
        "frame= 8206 fps=593 q=-0.0 Lsize=N/A time=N/A bitrate=N/A",
        "frame= 8206 fps=0.0 q=0.0 size=0kB time=-577014:32:22.77 bitrate=-0.0kbits/s",
        "frame= 8206 fps=0.0 q=0.0 size=0kB time=00:00:00.00 bitrate=-0.0kbits/s",
        "frame= 8206 fps=1 time=00:60:00.00",
        "frame= 8206 fps=1 time=00:00:60.00",
        "frame= 8206 fps=1 time=10000:00:00.00",
        "frame= 8206 fps=1 time=00:00:01.1234567",
        "frame= 8206 fps=1 xtime=00:00:01.00",
        "frame= 8206 fps=1 time=" + " " * 17 + "00:00:01.00",
        # The time of an earlier record on the same line is not this record's.
        "frame=  100 fps=0 time=00:00:04.17 frame= 8206 fps=593 time=N/A",
    ],
)
async def test_a_line_with_no_usable_time_gives_frames_alone(line: str) -> None:
    job = await decoded(health_report(line))
    assert job.frames == 8206
    assert job.implied_fps is None


async def test_the_decode_totals_are_in_the_text() -> None:
    answers_ = failed_answers(
        **{report_path("job-hc"): health_report("frame= 8206 fps=593 time=00:21:46.05")}
    )
    output, _ = await call(TDARR, "tdarr_job", answers_, {"footprint_id": "fp-broken"})
    assert "(8206 frames in 1306.05 s, 6.28 fps)" in output.text()


@pytest.mark.parametrize(
    ("line", "frames", "seconds"),
    [
        ("frame=12345678901 fps=1 time=00:00:01.00", None, None),
        ("frame=1234567890 fps=1 time=00:00:01.00", 1234567890, 1.0),
        ("xframe=5 fps=1 time=00:00:01.00", None, None),
        ("frame=" + " " * 17 + "5 fps=1 time=00:00:01.00", None, None),
        ("frame=5 time=00:00:01.00", None, None),
        # fps= must follow the record's own frame=, not come before it or in an earlier record.
        ("fps=1 frame=5 time=00:00:01.00", None, None),
        ("frame=1 fps=1 frame=2 time=00:00:01.00", None, None),
        ("frame=5 fps=1 time=9999:59:59.5", 5, 35999999.5),
        ("frame=5 fps=1 time=01:02:03.5x", 5, 3723.5),
    ],
)
def test_the_bounds_of_a_progress_record(
    line: str, frames: int | None, seconds: float | None
) -> None:
    found = td._report_decoded({"text": line})
    assert (found.frames if found else None, found.seconds if found else None) == (frames, seconds)


@pytest.mark.timing
@pytest.mark.parametrize(
    "line",
    [
        "frame=1 fps=1 time=" * (td.MAX_LINE_CHARS // 19),
        "frame=" + "0" * (td.MAX_LINE_CHARS - 6),
        "frame=" + " " * (td.MAX_LINE_CHARS - 7) + "1",
        "frame=1 fps=1 time=" + "1" * (td.MAX_LINE_CHARS - 19),
        "frame=1 fps=1 " + "time=1:" * (td.MAX_LINE_CHARS // 7),
    ],
)
def test_reading_the_totals_is_linear_in_a_hostile_report(line: str) -> None:
    report = {"text": "\n".join([line] * td.MAX_SCANNED_LINES)}
    started = time.monotonic()
    td._report_decoded(report)
    assert time.monotonic() - started < 2


async def test_a_film_over_an_hour_counts_its_hours() -> None:
    job = await decoded(health_report("frame=161321 fps=640 time=01:52:08.40 bitrate=N/A"))
    assert (job.frames, job.decoded_seconds, job.implied_fps) == (161321, 6728.4, 23.98)


async def test_two_progress_records_on_one_line_give_the_later() -> None:
    # A log that joins ffmpeg's updates without a line break holds several on one line.
    job = await decoded(
        health_report("frame=  100 fps=0 time=00:00:04.17 frame= 8206 fps=593 time=00:21:46.05")
    )
    assert (job.frames, job.decoded_seconds) == (8206, 1306.05)


@pytest.mark.parametrize("split", [3, 8])
def test_a_held_value_across_the_line_cut_leaves_no_part_of_it(split: int) -> None:
    # GHSA-g586-q6f4-wwfc: a long path before the value shrinks to its last part once reduced,
    # which brings the cut, 2,048 characters in, inside what is shown.
    said = " x-api-key "
    path = "/media/" + "d/" * td.MAX_LINE_CHARS + "Ep.mkv"
    head = path[: td.MAX_LINE_CHARS - len(said) - split] + said
    # With nothing held the cut splits the key: the front of it is what the cut leaves.
    assert FAKE_KEY[:split] in reduced(head + FAKE_KEY)
    with holding(HeldSecrets([FAKE_KEY])):
        shown = reduced(head + FAKE_KEY)
    # The cut, made after the masking, may take the marker too.
    assert shown.endswith(("x-api-key", f"x-api-key {REDACTED}"))
    assert FAKE_KEY[:3] not in shown


@pytest.mark.parametrize(
    ("value", "line"),
    [
        ("P@ss!/word/2024x", "login with P@ss!/word/2024x failed"),
        ("P@ss!/word/2024x", 'login with "P@ss!/word/2024x" failed'),
        ("fake+/Tok/en00==", "token fake+/Tok/en00== refused"),
        ("/fake/secret/pw1", "password /fake/secret/pw1 refused"),
    ],
)
def test_a_held_value_goes_before_a_path_in_it_is_shortened(value: str, line: str) -> None:
    # GHSA-g586-q6f4-wwfc: shortening a path first would leave a part of the value.
    with holding(HeldSecrets([value])):
        [reduced] = [redact(found) for found in td._lines({"text": line})]
    assert REDACTED in reduced
    for part in {value[:3], value[-3:], *[p for p in value.split("/") if len(p) >= 3]}:
        assert part not in reduced


def test_a_held_value_goes_before_a_worker_files_folders_are() -> None:
    with holding(HeldSecrets(["/fake/secret/pw1"])):
        assert (
            td._file_name("/fake/secret/pw1") == f"<<untrusted:tdarr.worker.file>>{REDACTED}<</>>"
        )


def test_a_node_name_holding_a_held_value_is_still_left_out() -> None:
    # The held value's mark is read as part of the node's name, so the writer goes whole.
    line = "job-1:Node[jdoe-nas]:Worker[tame-tiger]:Health check started"
    with holding(HeldSecrets(["jdoe"])):
        [reduced] = [redact(found) for found in td._lines({"text": line})]
    assert reduced == "Health check started"


def test_a_node_name_at_its_length_limit_holding_a_held_value_is_still_left_out() -> None:
    line = "job-1:Node[jdoe-" + "n" * 123 + "]:Worker[tame-tiger]:Health check started"
    [plain] = td._lines({"text": line})
    with holding(HeldSecrets(["jdoe"])):
        [reduced] = [redact(found) for found in td._lines({"text": line})]
    assert plain == reduced == "Health check started"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # The node and the worker a job is sent to (#130).
        (
            "job-1:Server relay sending job to Node relay: example-nas 01",
            "job-1:Server relay sending job to Node relay:",
        ),
        (
            "job-1:Node[example-nas]:Node relay sending job to worker:tame-tiger",
            "job-1:Node[]:Node relay sending job to worker:",
        ),
        # A node's configuration, left out from the "{" that opens it (#130).
        (
            'job-1:Node[example-nas]:{"nodeName":"example-nas","serverURL":"http://192.0.2.4:8266",'
            '"apiKey":"fake-api-key-0000","pathTranslators":[]}',
            f"job-1:Node[]:{td.NODE_CONFIG_LEFT_OUT}",
        ),
        ('"nodeName":"example-nas" cut short', td.NODE_CONFIG_LEFT_OUT),
        ('x "nodeName":"example-nas"', f"x {td.NODE_CONFIG_LEFT_OUT}"),
        # A "{" after the key is never where the cut starts.
        ('"nodeName":"example-nas","pathTranslators":[{"server":"/a"}]', td.NODE_CONFIG_LEFT_OUT),
        # From the line's first "{", though an object inside it comes before "nodeName".
        (
            'job-1:Node[example-nas]:{"serverURL":"http://tdarr.example:8266","pathTranslators":'
            '[{"server":"/a","node":"/b"}],"nodeName":"example-nas"}',
            f"job-1:Node[]:{td.NODE_CONFIG_LEFT_OUT}",
        ),
        # A "{" in a node's name is blanked with it, so is never where the cut starts.
        ('job-1:Node[a{b]:"nodeName" x', f"job-1:Node[]:{td.NODE_CONFIG_LEFT_OUT}"),
        (
            "job-1:Server relay sending job to node relay: example-nas",
            "job-1:Server relay sending job to node relay:",
        ),
        # A flow function's source, which is the owner's code, not the job's progress (#131).
        (
            '  "code": "// my own check\\nconst limit = 2;\\nreturn x;",',
            f'"code": {td.FLOW_CODE_LEFT_OUT}',
        ),
        (
            '  "code": "const limit = 2;\\nreturn limit;"',
            f'"code": {td.FLOW_CODE_LEFT_OUT}',
        ),
        ('  "code": "/* check */ return 1;",', f'"code": {td.FLOW_CODE_LEFT_OUT}'),
        ('  "code": "// a one-line function",', f'"code": {td.FLOW_CODE_LEFT_OUT}'),
        ('  "code" : "// x",', f'"code" : {td.FLOW_CODE_LEFT_OUT}'),
        # An escaped quote before the first line break is still inside the string.
        (
            '  "code": "const fs = require(\\"fs\\");\\nreturn 1;",',
            f'"code": {td.FLOW_CODE_LEFT_OUT}',
        ),
        # A line break in a later string is not in this one, and an escaped backslash before an
        # "n" is no line break.
        ('  "code": "ERR_X", "message": "a\\nb"', '"code": "ERR_X", "message": "a\\nb"'),
        ('  "code": "x\\\\ny",', '"code": "x\\\\ny",'),
        # A pretty-printed error object's code on its own line reads as no source: it is kept.
        ('  "code": "ECONNREFUSED",', '"code": "ECONNREFUSED",'),
        # A "code" that is not a string is kept, and so is a line that only mentions a node.
        ('{"code": 0, "message": "done"}', '{"code": 0, "message": "done"}'),
        # So is an error object's code inside a line: a failed job's error is often one.
        (
            'Error: {"errno":-111,"code":"ECONNREFUSED","syscall":"connect","port":8989}',
            'Error: {"errno":-111,"code":"ECONNREFUSED","syscall":"connect","port":8989}',
        ),
        (
            'Flow failed {"code":"ERR_BAD_REQUEST","message":"status code 401"}',
            'Flow failed {"code":"ERR_BAD_REQUEST","message":"status code 401"}',
        ),
        ("waiting for a node to send the job to", "waiting for a node to send the job to"),
    ],
)
def test_report_lines_lose_where_a_job_was_sent_a_node_config_and_flow_code(
    line: str, expected: str
) -> None:
    assert td._lines({"text": line}) == [expected]


async def test_a_job_sent_to_a_node_and_worker_names_neither_in_its_result() -> None:
    text = "\n".join(
        [
            "job-new:Server relay sending job to Node relay: example-nas",
            'job-new:Node[example-nas]:{"nodeName":"example-nas","nodeID":"n-1"}',
            "job-new:Node[example-nas]:Node relay sending job to worker:tame-tiger",
            "Conversion failed!",
        ]
    )
    answers = failed_answers()
    answers[report_path("job-new")] = report("job-new", text=text)
    output, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-show-2", "jobs": 1})
    assert isinstance(output, td.Jobs)
    out = dumped(output)
    for leak in ("example-nas", "tame-tiger", "nodeID"):
        assert leak not in out


@pytest.mark.parametrize(
    ("status", "has_error"),
    [
        ("Transcode success", False),
        ("Success", False),
        ("Health check success", False),
        ("Transcode error", True),
        ("Unsuccessful", True),
        ("Not successful", True),
        ("Not-successful", True),
        ("Not  successful", True),
        ("No success", True),
        ("Notsuccessful", True),
        ("Successfully transcoded", False),
        ("Successes", True),
        ("Casino success", False),
        ("Did not complete successfully", True),
        ("Failed to transcode successfully", True),
        ("Success with errors", True),
        ("Successful then cancelled", True),
        ("Never successful", True),
        ("Success with 2 failures", True),
        ("Success with a failure", True),
        ("Success but fails", True),
        ("Success fail", True),
        ("Success with 1 error", True),
        ("Success then canceled", True),
        # A status up to 60 characters is read.
        ("Transcode success on the second node after a retry", False),
        ("Success notified", False),
        ("Transcode successful", False),
        # Tdarr's outcome when a flow decides a file needs no transcode (#150): that whole status
        # only, in any case and with any number of spaces.
        ("Not required", False),
        ("not required", False),
        ("NOT  REQUIRED", False),
        (" Not required ", False),
        ("Not required yet", True),
        ("Notrequired", True),
        ("No required", True),
        ("Transcode not required", True),
        ("Required", True),
        ("Not", True),
        (None, True),
    ],
)
async def test_a_job_that_succeeded_has_no_error(status: str | None, has_error: bool) -> None:
    # The report names an error in passing, as a flow's code or an ffmpeg command can (#131).
    text = '[2/3] tdarr-ffmpeg -stats -v error -i "x.mkv"\nDone'
    answers = failed_answers()
    answers[report_path("job-new")] = report("job-new", text=text, status=status)
    output, _ = await call(TDARR, "tdarr_job", answers, {"footprint_id": "fp-show-2", "jobs": 1})
    assert isinstance(output, td.Jobs)
    [job] = output.jobs
    assert (job.error is not None) is has_error


async def test_a_job_is_judged_by_its_status_where_a_held_value_is_the_same_word() -> None:
    text = '[2/3] tdarr-ffmpeg -stats -v error -i "x.mkv"\nDone'
    answers = failed_answers()
    answers[report_path("job-new")] = report("job-new", text=text, status="Transcode success")
    arguments = {"footprint_id": "fp-show-2", "jobs": 1}
    with holding(HeldSecrets(["success"])):
        output, _ = await call(TDARR, "tdarr_job", answers, arguments)
        failed, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode"})
    assert isinstance(output, td.Jobs)
    assert isinstance(failed, td.Failed)
    [job] = output.jobs
    assert (job.outcome, job.error) == ("Transcode [REDACTED]", None)
    without, _ = await call(TDARR, "tdarr_failed", answers, {"check": "transcode"})
    assert isinstance(without, td.Failed)
    errors = [f.error for f in failed.files]
    assert [e is None for e in errors] == [f.error is None for f in without.files]
    assert None in errors


def test_the_error_field_says_a_successful_job_has_none() -> None:
    description = td.JobReport.model_fields["error"].description or ""
    assert "null for a job whose outcome says it succeeded or is Not required" in description


def test_code_inside_a_line_is_never_taken_for_a_flows_source() -> None:
    # Only a "code" key that starts its line is a flow's source; this one, which reads as source,
    # is inside an error object and is kept (its quoted text is shortened as a path would be).
    [line] = td._lines({"text": 'Flow failed {"code":"// x\\ny"}'})
    assert td.FLOW_CODE_LEFT_OUT not in line
    assert line.startswith('Flow failed {"code":')


@pytest.mark.parametrize(
    ("kind", "check"),
    [
        ("transcode", td.Check.TRANSCODE),
        ("TRANSCODE", td.Check.TRANSCODE),
        ("healthcheck", td.Check.HEALTH_CHECK),
        ("health-check", td.Check.HEALTH_CHECK),
        ("Health_Check", td.Check.HEALTH_CHECK),
        ("custom", None),
        ("health", None),
        ("transcodes", None),
        ("Transcode ", None),
        ("transcode2", None),
        ("transcodecpu", None),
    ],
)
def test_a_report_names_kind_is_read_as_its_check(kind: str, check: td.Check | None) -> None:
    assert td._check_of(kind) is check


async def _failed_show(names: list[object], **reports: dict[str, Any]) -> tuple[Any, list[str]]:
    """fp-show-2, a failed transcode, with these report names and reports."""
    answers = failed_answers(
        **{REPORTS: names_answer({**REPORT_NAMES, "fp-show-2": names})},
        **{report_path(job): answer for job, answer in reports.items()},
    )
    output, context = await call(TDARR, "tdarr_failed", answers)
    assert isinstance(output, td.Failed)
    [show] = [f for f in output.files if f.footprint_id == "fp-show-2"]
    read = [r.url.path for r in context.sent if r.method == "GET"]
    return show, read


async def test_a_failed_transcode_takes_its_error_from_its_latest_transcode_report() -> None:
    # A health check that ran after the failed transcode, and succeeded, is not its error (#137).
    show, read = await _failed_show(
        [
            name("fp-show-2", "job-tx", 1765000000000, kind="transcode"),
            name("fp-show-2", "job-hc2", 1766000000000, kind="healthcheck"),
        ],
        **{
            "job-tx": report("job-tx", text="Transcode\nConversion failed!"),
            "job-hc2": report(
                "job-hc2", text='[2/3] tdarr-ffmpeg -stats -v error -i "x.mkv"', status="Success"
            ),
        },
    )
    assert show.error == fenced("report.error", "Conversion failed!")
    assert report_path("job-tx") in read
    assert report_path("job-hc2") not in read


async def test_a_failed_files_latest_report_of_its_check_that_succeeded_gives_no_error() -> None:
    show, _ = await _failed_show(
        [name("fp-show-2", "job-tx", 1765000000000, kind="transcode")],
        **{"job-tx": report("job-tx", text="-v error\nDone", status="Transcode success")},
    )
    assert show.error is None


@pytest.mark.parametrize(("status", "has_error"), [("Not required", False), ("Not done", True)])
async def test_a_failed_files_latest_report_that_was_not_required_gives_no_error(
    status: str, has_error: bool
) -> None:
    # A corruption check's clean summary names errors in passing (#150).
    show, _ = await _failed_show(
        [name("fp-show-2", "job-tx", 1765000000000, kind="transcode")],
        **{
            "job-tx": report(
                "job-tx", text="Corrupt check: CLEAN: 0 decode-error lines", status=status
            )
        },
    )
    assert (show.error is not None) is has_error


async def test_a_failed_file_with_reports_only_of_another_check_has_no_error() -> None:
    show, read = await _failed_show(
        [name("fp-show-2", "job-hc2", 1766000000000, kind="healthcheck")],
        **{"job-hc2": report("job-hc2", text="ffprobe: error reading header")},
    )
    assert show.error is None
    assert report_path("job-hc2") not in read


async def test_a_failed_file_whose_report_kinds_cannot_be_read_uses_its_latest_report() -> None:
    show, read = await _failed_show(
        [
            name("fp-show-2", "job-a", 1765000000000, kind="custom"),
            name("fp-show-2", "job-b", 1766000000000, kind="other"),
        ],
        **{
            "job-a": report("job-a", text="first: failed"),
            "job-b": report("job-b", text="second: failed"),
        },
    )
    assert show.error == fenced("report.error", "second: failed")
    assert read.count(report_path("job-b")) == 1


def test_a_failed_files_error_field_says_which_report_it_comes_from() -> None:
    description = td.FailedFile.model_fields["error"].description or ""
    assert "report of the check that failed" in description
    assert "Null when that job's outcome says it succeeded" in description


async def test_a_mix_of_readable_and_unreadable_kinds_reads_only_the_failed_checks_reports() -> (
    None
):
    names: list[object] = [
        name("fp-show-2", "job-tx", 1765000000000, kind="transcode"),
        name("fp-show-2", "job-c", 1766000000000, kind="custom"),
    ]
    reports = {
        "job-tx": report("job-tx", text="Conversion failed!"),
        "job-c": report("job-c", text="custom: failed"),
    }
    show, read = await _failed_show(names, **reports)
    assert show.error == fenced("report.error", "Conversion failed!")
    assert report_path("job-c") not in read


async def test_a_failed_files_report_that_succeeded_reads_a_status_of_up_to_60_characters() -> None:
    status = "Transcode success on the second node after a retry"
    show, _ = await _failed_show(
        [name("fp-show-2", "job-tx", 1765000000000, kind="transcode")],
        **{"job-tx": report("job-tx", text="-v error\nDone", status=status)},
    )
    assert show.error is None


def test_a_suspect_says_how_it_leads_to_tdarr_job_and_tdarr_file() -> None:
    # #214: a suspect's job_id is not tdarr_job's argument, and it holds a name, not a path, for
    # tdarr_file (#498).
    spec = next(t for t in TDARR.tools if t.name == "tdarr_missing_video")
    assert "pass its footprint_id to tdarr_job" in spec.description
    assert "tdarr_file takes as file_name" in spec.description
    job_id = td.Suspect.model_json_schema()["properties"]["job_id"]["description"]
    assert "tdarr_job takes the footprint id, not this" in job_id


# --- each output bounded by 0.4.1's held forms, as returned (#134) --------------------------------

# A path past the length a text is read whole at, its file name a held value in a form added since
# 0.4.1 (JSON escapes), and values with characters 0.4.1 held fewer forms of.
PADDED = "/" + "pad" * 400 + "/HQ/Rz/Cookie:_SID=Z\u00fcrich+\\u0026\\u003c\\u003e.mkv"
AWKWARD_HELD = HeldSecrets(["Z\u00fcrich+&<>", "x+y=z&w", "t\u00f6k'en\"9"])


def shown_more(output: object, before: object) -> bool:
    return shows_other(
        unfenced(output if isinstance(output, str) else None),
        unfenced(before if isinstance(before, str) else None),
    )


async def test_the_same_long_path_in_both_checks_is_bounded_each_time() -> None:
    transcode = {"array": [row(file=PADDED, footprintId=None)], "totalCount": 1}
    health = {"array": [row(file=PADDED, footprintId=None, HealthCheck="Error")], "totalCount": 1}
    answers_ = failed_answers(**{TABLES: tables_answer(transcode=transcode, health=health)})
    with holding(AWKWARD_HELD):
        output, _ = await call(TDARR, "tdarr_failed", answers_)
    with holding(AWKWARD_HELD.as_before):
        before, _ = await call(TDARR, "tdarr_failed", answers_)
    assert isinstance(output, td.Failed)
    assert isinstance(before, td.Failed)
    assert len(output.files) == 2
    for file, kept in zip(output.files, before.files, strict=True):
        assert not shown_more(file.file, kept.file)


async def test_two_jobs_with_the_same_long_report_are_bounded_each_time() -> None:
    text = f"error: transcode of '{PADDED}' failed\nframe= 10 fps=5"
    answers_ = failed_answers(
        **{
            report_path("job-new"): report("job-new", text=text),
            report_path("job-old"): report("job-old", text=text),
        }
    )
    arguments = {"footprint_id": "fp-show-2", "lines": 5}
    with holding(AWKWARD_HELD):
        output, _ = await call(TDARR, "tdarr_job", answers_, arguments)
    with holding(AWKWARD_HELD.as_before):
        before, _ = await call(TDARR, "tdarr_job", answers_, arguments)
    assert isinstance(output, td.Jobs)
    assert isinstance(before, td.Jobs)
    assert len(output.jobs) == 2
    for job, kept in zip(output.jobs, before.jobs, strict=True):
        assert not shown_more(job.error, kept.error)
        assert not shown_more("\n".join(job.lines), "\n".join(kept.lines))
