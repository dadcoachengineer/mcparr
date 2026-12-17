"""Tdarr (PRD sections 4 and 5): its nodes and their workers, and each library's queue and stats.

Tdarr's server is closed source. This module is grounded in Tdarr's own OpenAPI document for
``3.12.00`` (what the server serves at ``GET /api/v2/public/api-docs/json``, kept in
``OrellBuehler/tdarr-mcp``, MIT), Tdarr's documentation (docs.tdarr.io: API, authentication), and
two public clients read for facts only: Homarr's Tdarr integration (Apache-2.0) and
``homeylab/tdarr-exporter`` (MIT). Most of Tdarr's answers have no documented shape, so every
field is read leniently, and a field that is missing or of the wrong type is reported as unknown.

The API key goes in the ``x-api-key`` header. It is optional: authentication is on by default for
installs from ``3.00.00``, and can be turned off, when no key is needed. A key is not scoped: it
can call every endpoint, so only the request list keeps MCParr to reads (R1, R2).

- ``GET /api/v2/status``: the server's version. It needs no key, so the probe then sends
  ``GET /api/v2/get-nodes``, which does, to check the key.
- ``GET /api/v2/get-nodes``: the connected nodes, keyed by node id, each with its worker limits
  and its workers. Tdarr lists only connected nodes: a node that is not listed is offline.
  Node addresses, the node's ``config`` and process ids are never read into a result, and of a
  worker's file only its name is kept.
- ``POST /api/v2/cruddb`` with ``data.collection`` pinned to ``LibrarySettingsJSONDB`` and
  ``data.mode`` to ``getAll``: the libraries, of which only the id and the name are kept. No other
  collection or mode can be sent: ``cruddb`` also inserts, updates and removes, and other
  collections hold users, API keys and settings.
- ``POST /api/v2/stats/get-pies`` with ``data.libraryId`` (since ``2.24.01``): one library's file
  counts by transcode and health-check status, codec, container and resolution. Tdarr lists only
  the categories that hold at least one file.

A file being transcoded or health-checked keeps its ``Queued`` status, and no answer says which
library a worker's file is in, so the queue reports processing per instance, from the workers.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    number,
    text,
    word,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.tools.registry import (
    FREE_TEXT,
    MAX_STRING_LENGTH,
    ToolContext,
    ToolError,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "tdarr"

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"api_key"}),
    required_parts=frozenset(),
    options=NoOptions,
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("status", "GET", "/api/v2/status"),
        RequestRule("nodes", "GET", "/api/v2/get-nodes"),
        RequestRule(
            "libraries",
            "POST",
            "/api/v2/cruddb",
            body=BodyKind.JSON,
            fixed_body={"data.collection": "LibrarySettingsJSONDB", "data.mode": "getAll"},
        ),
        RequestRule(
            "pies",
            "POST",
            "/api/v2/stats/get-pies",
            body=BodyKind.JSON,
            free_body=frozenset({"data.libraryId"}),
        ),
    ),
)

MAX_NODES: Final = 50
MAX_JOBS: Final = 64
MAX_LIBRARIES: Final = 50
MAX_CATEGORIES: Final = 50

WORKER_TYPES: Final = ("transcodecpu", "transcodegpu", "healthcheckcpu", "healthcheckgpu")

_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ETA: Final = re.compile(r"[0-9]{1,4}(?::[0-9]{2}){1,2}")
# Epoch times later than this are taken as milliseconds: in seconds it is the year 5138.
_MILLISECONDS: Final = 10**11
_EARLIEST: Final = datetime(2000, 1, 1, tzinfo=UTC).timestamp()
_LATEST: Final = datetime(2100, 1, 1, tzinfo=UTC).timestamp()


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    key = credentials.get("api_key")
    return {"x-api-key": key} if key else {}


async def probe(client: ServiceClient) -> Probe:
    status = as_dict(await get_json(client, "status"), KIND, client.instance)
    as_dict(await get_json(client, "nodes"), KIND, client.instance)
    return Probe(version=clean_version(status.get("version")))


# --- projecting Tdarr's values


def _id(value: object) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _count(value: object) -> int | None:
    """A count, which some installs send as a float such as ``847.0``."""
    found = number(value)
    if found is None or found < 0 or found != math.floor(found) or found >= 2**53:
        return None
    return int(found)


def _epoch(value: object) -> str | None:
    """An epoch time in seconds or milliseconds (Tdarr's unit is not documented), as ISO 8601."""
    found = number(value)
    if found is None:
        return None
    seconds = found / 1000 if found >= _MILLISECONDS else found
    if not _EARLIEST <= seconds < _LATEST:
        return None
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def _percent(value: object) -> float | None:
    found = number(value)
    return None if found is None else round(min(max(found, 0.0), 100.0), 2)


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _file_name(value: object) -> str | None:
    """The last part of a worker's file path: its folders are never reported."""
    if not isinstance(value, str):
        return None
    return text(KIND, "worker.file", re.split(r"[/\\]", value)[-1])


# --- nodes


class WorkerCount(ToolItem):
    type: str = Field(description="transcodecpu, transcodegpu, healthcheckcpu or healthcheckgpu")
    limit: int | None = Field(description="How many workers of this type the node may run")
    active: int = Field(description="How many workers of this type are working now")


class Job(ToolItem):
    worker_type: str | None
    job_type: str | None = Field(description="transcode or healthcheck, as Tdarr reports it")
    job_id: str | None
    status: str | None = Field(description="The worker's status, such as Transcoding")
    file: str | None = Field(description="The name of the file being worked on, without folders")
    percentage: float | None
    fps: float | None
    eta: str | None = Field(description="Time left, as Tdarr reports it (h:mm:ss)")
    started: str | None


class Node(ToolItem):
    node_id: str | None
    name: str | None
    version: str | None
    paused: bool | None
    workers: list[WorkerCount]
    jobs: list[Job]
    jobs_truncated: bool


class Nodes(ToolOutput):
    """Tdarr lists only connected nodes, so every node here is online."""

    instance: str
    nodes: list[Node]
    total: int
    truncated: bool

    def text(self) -> str:
        lines = [f"{self.instance}: {self.total} connected nodes"]
        for node in self.nodes:
            busy = ", ".join(f"{w.type} {w.active}/{w.limit}" for w in node.workers)
            state = " (paused)" if node.paused else ""
            lines.append(f"{node.name or node.node_id or 'node'}{state}: {busy}")
            lines.extend(
                f"  {j.job_type or 'job'} {j.percentage}% {j.file or ''}" for j in node.jobs
            )
        return "\n".join(lines)


def _busy_workers(node: dict[str, Any]) -> list[dict[str, Any]]:
    """A node's workers that are working now: Tdarr lists idle ones too, marked ``idle``."""
    return [
        worker
        for worker in _obj(node.get("workers")).values()
        if isinstance(worker, dict) and worker.get("idle") is not True
    ]


def _job(worker: dict[str, Any]) -> Job:
    job = _obj(worker.get("job"))
    worker_type = worker.get("workerType")
    eta = worker.get("ETA")
    return Job(
        worker_type=worker_type if worker_type in WORKER_TYPES else None,
        job_type=word(job.get("type")),
        job_id=_id(job.get("jobId")),
        status=word(worker.get("status"), max_length=60),
        file=_file_name(worker.get("file")),
        percentage=_percent(worker.get("percentage")),
        fps=number(worker.get("fps")),
        eta=eta if isinstance(eta, str) and _ETA.fullmatch(eta) else None,
        started=_epoch(job.get("start")),
    )


def _node(node: dict[str, Any]) -> Node:
    busy = _busy_workers(node)
    limits = _obj(node.get("workerLimits"))
    return Node(
        node_id=_id(node.get("_id")),
        name=text(KIND, "node.name", node.get("nodeName"), max_length=100),
        version=clean_version(node.get("nodeVersion")),
        paused=flag(node.get("nodePaused")),
        workers=[
            WorkerCount(
                type=kind,
                limit=_count(limits.get(kind)),
                active=sum(1 for w in busy if w.get("workerType") == kind),
            )
            for kind in WORKER_TYPES
        ],
        jobs=[_job(w) for w in busy[:MAX_JOBS]],
        jobs_truncated=len(busy) > MAX_JOBS,
    )


async def _read_nodes(client: ServiceClient) -> list[dict[str, Any]]:
    answer = as_dict(await get_json(client, "nodes"), KIND, client.instance)
    return [node for node in answer.values() if isinstance(node, dict)]


async def nodes(context: ToolContext, arguments: InstanceInput) -> Nodes:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        found = await _read_nodes(client)
    finally:
        await client.aclose()
    return Nodes(
        instance=instance,
        nodes=[_node(node) for node in found[:MAX_NODES]],
        total=len(found),
        truncated=len(found) > MAX_NODES,
    )


# --- libraries and their pie stats


class LibraryInput(InstanceInput):
    library: str | None = Field(
        default=None,
        max_length=MAX_STRING_LENGTH,
        description="One library to read, by its id or its name (case ignored), matched against "
        "Tdarr's stored libraries; every library when left out",
        json_schema_extra={FREE_TEXT: True},
    )


class Library(ToolItem):
    library_id: str
    name: str | None


async def _libraries(client: ServiceClient, wanted: str | None) -> list[Library]:
    """The libraries to read: the one asked for, or all of them."""
    answer = as_list(await get_json(client, "libraries"), KIND, client.instance)
    found: list[tuple[Library, object]] = []
    for entry in answer:
        if isinstance(entry, dict) and (library_id := _id(entry.get("_id"))) is not None:
            raw = entry.get("name")
            library = Library(library_id=library_id, name=text(KIND, "library.name", raw))
            found.append((library, raw))
    if wanted is None:
        return [library for library, _ in found]
    chosen = [
        library
        for library, raw in found
        if library.library_id == wanted
        or (isinstance(raw, str) and raw.casefold() == wanted.casefold())
    ]
    if not chosen:
        raise ToolError(f"{KIND} instance {client.instance!r} has no library with that id or name")
    return chosen[:1]


async def _pies(client: ServiceClient, library: Library) -> dict[str, Any]:
    answer = as_dict(
        await get_json(client, "pies", body={"data.libraryId": library.library_id}),
        KIND,
        client.instance,
    )
    return as_dict(answer.get("pieStats"), KIND, client.instance)


def _section(value: object, key: str) -> object:
    """A key of an object, its case ignored: clients disagree on ``healthcheck``'s spelling."""
    if not isinstance(value, dict):
        return None
    return next((item for name, item in value.items() if name.casefold() == key), None)


class Category(ToolItem):
    name: str = Field(description="A value as Tdarr reports it; other for one it does not name")
    files: int


def _categories(value: object) -> list[Category]:
    """Tdarr's ``[{name, value}]`` counts, largest first; a missing category means none."""
    counts: dict[str, int] = {}
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict) or (files := _count(entry.get("value"))) is None:
            continue
        name = word(entry.get("name"), max_length=60) or "other"
        counts[name] = counts.get(name, 0) + files
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    kept, rest = ranked[:MAX_CATEGORIES], ranked[MAX_CATEGORIES:]
    if rest:
        merged = dict(kept)
        merged["other"] = merged.get("other", 0) + sum(files for _, files in rest)
        kept = sorted(merged.items(), key=lambda item: (-item[1], item[0]))
    return [Category(name=name, files=files) for name, files in kept]


class Read:
    """What one call read: each chosen library with its pie stats, and the connected nodes."""

    def __init__(self, instance: str) -> None:
        self.instance = instance
        self.chosen = 0
        self.stats: list[tuple[Library, dict[str, Any]]] = []
        self.nodes: list[dict[str, Any]] = []


async def _read(context: ToolContext, arguments: LibraryInput, *, with_nodes: bool) -> Read:
    found = Read(choose_instance(context, KIND, arguments.instance))
    client = context.client(found.instance)
    try:
        chosen = await _libraries(client, arguments.library)
        found.chosen = len(chosen)
        for library in chosen[:MAX_LIBRARIES]:
            found.stats.append((library, await _pies(client, library)))
        if with_nodes:
            found.nodes = await _read_nodes(client)
    finally:
        await client.aclose()
    return found


# --- the queue


class Statuses(ToolItem):
    queued: int = Field(description="Files waiting, including those being worked on now")
    held: int
    error: int
    cancelled: int


class LibraryQueue(ToolItem):
    library_id: str
    name: str | None
    files: int | None
    transcode: Statuses
    health_check: Statuses


class Processing(ToolItem):
    transcode: int
    health_check: int


class Queue(ToolOutput):
    instance: str
    libraries: list[LibraryQueue]
    processing: Processing = Field(
        description="Files being worked on now, on all connected nodes: Tdarr does not say "
        "which library a worker's file is in"
    )
    total: int
    truncated: bool

    def text(self) -> str:
        lines = [
            f"{self.instance}: {self.processing.transcode} transcoding, "
            f"{self.processing.health_check} health-checking now"
        ]
        lines.extend(
            f"{q.name or q.library_id}: transcode {q.transcode.queued} queued, "
            f"{q.transcode.error} failed; health check {q.health_check.queued} queued, "
            f"{q.health_check.error} failed"
            for q in self.libraries
        )
        return "\n".join(lines)


_TRANSCODE_NAMES: Final = {
    "queued": "queued",
    "hold": "held",
    "transcode error": "error",
    "transcode cancelled": "cancelled",
    "cancelled": "cancelled",
}
_HEALTH_NAMES: Final = {
    "queued": "queued",
    "hold": "held",
    "error": "error",
    "cancelled": "cancelled",
}


def _statuses(value: object, names: Mapping[str, str]) -> Statuses:
    counts = {"queued": 0, "held": 0, "error": 0, "cancelled": 0}
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        field = names.get(entry["name"].strip().casefold())
        files = _count(entry.get("value"))
        if field is not None and files is not None:
            counts[field] += files
    return Statuses(**counts)


def _processing(found: list[dict[str, Any]]) -> Processing:
    busy = [worker.get("workerType") for node in found for worker in _busy_workers(node)]
    return Processing(
        transcode=sum(1 for t in busy if t in ("transcodecpu", "transcodegpu")),
        health_check=sum(1 for t in busy if t in ("healthcheckcpu", "healthcheckgpu")),
    )


async def queue(context: ToolContext, arguments: LibraryInput) -> Queue:
    found = await _read(context, arguments, with_nodes=True)
    return Queue(
        instance=found.instance,
        libraries=[
            LibraryQueue(
                library_id=library.library_id,
                name=library.name,
                files=_count(pies.get("totalFiles")),
                transcode=_statuses(_section(pies.get("status"), "transcode"), _TRANSCODE_NAMES),
                health_check=_statuses(_section(pies.get("status"), "healthcheck"), _HEALTH_NAMES),
            )
            for library, pies in found.stats
        ],
        processing=_processing(found.nodes),
        total=found.chosen,
        truncated=found.chosen > len(found.stats),
    )


# --- the stats


class LibraryStats(ToolItem):
    library_id: str
    name: str | None
    files: int | None
    transcodes: int | None = Field(description="Transcodes Tdarr has counted, deleted files too")
    health_checks: int | None = Field(description="Health checks Tdarr has counted")
    space_saved_gb: float | None = Field(description="Space transcoding has saved, in GB")
    transcode_status: list[Category] = Field(
        description="Files by their transcode decision, such as Transcode success or Not required"
    )
    health_check_status: list[Category]
    video_codecs: list[Category]
    video_containers: list[Category]
    video_resolutions: list[Category]
    audio_codecs: list[Category]
    audio_containers: list[Category]


class Stats(ToolOutput):
    instance: str
    libraries: list[LibraryStats]
    total: int
    truncated: bool

    def text(self) -> str:
        lines = [f"{self.instance}: {len(self.libraries)} of {self.total} libraries"]
        for s in self.libraries:
            codecs = ", ".join(f"{c.name} {c.files}" for c in s.video_codecs[:5])
            lines.append(f"{s.name or s.library_id}: {s.files} files; {codecs}")
        return "\n".join(lines)


def _library_stats(library: Library, pies: dict[str, Any]) -> LibraryStats:
    status, video, audio = pies.get("status"), pies.get("video"), pies.get("audio")
    return LibraryStats(
        library_id=library.library_id,
        name=library.name,
        files=_count(pies.get("totalFiles")),
        transcodes=_count(pies.get("totalTranscodeCount")),
        health_checks=_count(pies.get("totalHealthCheckCount")),
        space_saved_gb=number(pies.get("sizeDiff")),
        transcode_status=_categories(_section(status, "transcode")),
        health_check_status=_categories(_section(status, "healthcheck")),
        video_codecs=_categories(_section(video, "codecs")),
        video_containers=_categories(_section(video, "containers")),
        video_resolutions=_categories(_section(video, "resolutions")),
        audio_codecs=_categories(_section(audio, "codecs")),
        audio_containers=_categories(_section(audio, "containers")),
    )


async def stats(context: ToolContext, arguments: LibraryInput) -> Stats:
    found = await _read(context, arguments, with_nodes=False)
    return Stats(
        instance=found.instance,
        libraries=[_library_stats(library, pies) for library, pies in found.stats],
        total=found.chosen,
        truncated=found.chosen > len(found.stats),
    )


TOOLS: Final = (
    ToolSpec(
        name="tdarr_nodes",
        title="Tdarr nodes",
        description="Tdarr's connected nodes (a node not listed is offline): each one's name, "
        "version, whether it is paused, its workers by type (limit and active), and the jobs "
        "running now, with the file's name, progress and time left.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Nodes,
        run=nodes,
        requests=("nodes",),
    ),
    ToolSpec(
        name="tdarr_queue",
        title="Tdarr queue",
        description="Per Tdarr library, the files queued, held, failed and cancelled, for "
        "transcode and for health check; and how many files the connected nodes are working on "
        "now.",
        service=KIND,
        input_model=LibraryInput,
        output_model=Queue,
        run=queue,
        requests=("libraries", "pies", "nodes"),
    ),
    ToolSpec(
        name="tdarr_stats",
        title="Tdarr stats",
        description="Per Tdarr library, file counts by transcode decision, health-check status, "
        "video and audio codec, container and resolution, and the space transcoding has saved.",
        service=KIND,
        input_model=LibraryInput,
        output_model=Stats,
        run=stats,
        requests=("libraries", "pies"),
    ),
)

TDARR: Final = ServiceKind(
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("status", "nodes"),
    headers=headers,
    tools=TOOLS,
)
