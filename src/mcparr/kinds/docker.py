"""Docker (PRD sections 4 and 5): containers and allowed logs, through a read-only socket proxy.

MCParr never mounts the Docker socket. The instance's URL is a socket proxy that passes GET
requests to the Docker Engine API and refuses the rest. MCParr's own request list (R1) pins four
reads, from the Engine API's specification (moby ``api/swagger.yaml``, read 2026-12-16 at v27.5.1,
API 1.47, and v28.0.0, API 1.48; Apache-2.0), unversioned so the daemon answers at its own version:

- ``GET /version``: the probe (``Version``).
- ``GET /containers/json?all=true``: every container, running or not (``docker_containers``).
- ``GET /containers/{name}/json``: one container's inspection (``docker_container``, and the
  check before ``docker_logs``).
- ``GET /containers/{name}/logs?stdout=true&stderr=true&timestamps=true&tail=N``: the last lines
  of a container's log, for a container the administrator named in the instance's
  ``log_containers`` option (``docker_logs``). ``follow`` is never sent, so the answer ends.

Never returned: a container's environment, command, entrypoint and arguments, labels other than
Compose's project and service, mounts' host paths, and published ports' host addresses; any of
them can hold a secret. A container with a TTY writes its log as one raw stream; any other is
multiplexed in frames of an 8-byte header (stream type, three zero bytes, a big-endian size) and
its payload. MCParr tells them apart by the inspection's ``Config.Tty``, not by the answer's
``Content-Type``. A log is split into lines at ``\n`` only, and only the last lines asked for are
built, each cut to ``MAX_LINE_BYTES`` before it is read, so a body of other separators (a progress
bar's ``\r``) or one huge line costs no more than its size. Docker splits a line longer than 16 KiB
into partial messages, each written on its own, with a time and no ``\n``: in frames, one is joined
to the next frame of its stream again. The parsing runs in a worker thread.
The specification says logs work with the ``json-file`` and ``journald`` logging drivers.
Every log line is redacted and fenced.
"""

from __future__ import annotations

import heapq
import json
import re
import struct
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

import anyio
from pydantic import BaseModel, ConfigDict, Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, ToolNeed, clean_version
from mcparr.kinds.common import (
    MESSAGE_LENGTH,
    InstanceInput,
    Paged,
    PagedInput,
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    message,
    redacted,
    text,
    text_keeping,
    unfenced,
    when,
    whole,
    word,
)
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.fence import FENCE_CLOSE, TRUNCATION_MARKER
from mcparr.safety.masker import Edge
from mcparr.safety.redact import REDACTED, held_values
from mcparr.tools.registry import (
    BadArguments,
    NotFound,
    ToolContext,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)

KIND: Final = "docker"
# A container name as Docker accepts it (``[a-zA-Z0-9][a-zA-Z0-9_.-]+``), or a hexadecimal id.
NAME_PATTERN: Final = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$"
MAX_LOG_CONTAINERS: Final = 200
MAX_LINES: Final = 500
# What one page of log lines may take of the result (the rest is left out, and said to be).
LOG_BUDGET: Final = 192 * 1024
# What of one log line is read; a line is shown to 500 characters.
MAX_LINE_BYTES: Final = 8 * 1024
MAX_HEALTH_LOG: Final = 3
# Docker keeps this much of a health check's output, then adds "..." (moby daemon/health.go,
# maxOutputLen).
MAX_HEALTH_OUTPUT_BYTES: Final = 4096
# The first line of each stream may go on from a line Docker split before the answer began: a part
# of a held value this long or longer at its start is removed. Shorter would mask ordinary words.
UNSURE_EDGE: Final = 3
# A line cut at MAX_LINE_BYTES may end in the first part of a held value, even one character of it.
CUT_EDGE: Final = 1
COMPOSE_PROJECT: Final = "com.docker.compose.project"
COMPOSE_SERVICE: Final = "com.docker.compose.service"

type ContainerName = Annotated[str, Field(pattern=NAME_PATTERN)]


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    log_containers: Annotated[
        list[ContainerName],
        Field(
            max_length=MAX_LOG_CONTAINERS,
            title="Containers whose logs may be read",
            description=(
                "The names of the containers docker_logs may read, as a list such as "
                '["sonarr", "radarr"]. Empty, it allows none'
            ),
        ),
    ] = []


def _has_log_containers(options: BaseModel) -> bool:
    return isinstance(options, Options) and bool(options.log_containers)


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset(),
    required_parts=frozenset(),
    options=Options,
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("version", "GET", "/version"),
        RequestRule("containers", "GET", "/containers/json", fixed_query={"all": "true"}),
        RequestRule("inspect", "GET", "/containers/{name}/json"),
        RequestRule(
            "logs",
            "GET",
            "/containers/{name}/logs",
            fixed_query={"stdout": "true", "stderr": "true", "timestamps": "true"},
            free_query=frozenset({"tail"}),
        ),
    ),
)


async def probe(client: ServiceClient) -> Probe:
    answer = as_dict(await get_json(client, "version"), KIND, client.instance)
    return Probe(version=clean_version(answer.get("Version")))


class State(StrEnum):
    created = "created"
    running = "running"
    paused = "paused"
    restarting = "restarting"
    removing = "removing"
    exited = "exited"
    dead = "dead"


def _items(value: object) -> list[Any]:
    """A nested list a container may lack: empty if it is not one."""
    return value if isinstance(value, list) else []


def _state(value: object) -> State | None:
    return State(value) if isinstance(value, str) and value in State.__members__ else None


def _name(value: object) -> str | None:
    """A container name as Docker reports it, without its leading slash."""
    if not isinstance(value, str):
        return None
    return text(KIND, "container.name", value.removeprefix("/"), max_length=128)


def _primary(names: list[Any]) -> object:
    """The container's own name among the names Docker lists for it. A link adds names of the form
    ``/parent/alias``, and the order of the list isn't promised, so a name with no second slash
    is preferred and the smallest one is taken."""
    strings = [n for n in names if isinstance(n, str)]
    own = [n for n in strings if "/" not in n.removeprefix("/")]
    return min(own or strings, default=None)


def _compose(labels: object) -> tuple[str | None, str | None]:
    found = labels if isinstance(labels, dict) else {}
    return (
        text(KIND, "compose.project", found.get(COMPOSE_PROJECT), max_length=128),
        text(KIND, "compose.service", found.get(COMPOSE_SERVICE), max_length=128),
    )


class Port(ToolItem):
    private: int
    public: int | None = Field(description="The port published on the host, if any")
    protocol: str | None


class Container(ToolItem):
    name: str | None
    image: str | None
    image_digest: str | None = Field(
        description="The image's digest, sha256:..., when the container names its image by one"
    )
    state: State | None
    status: str | None = Field(description="Docker's own summary, such as 'Up 3 hours'")
    created: str | None
    compose_project: str | None
    compose_service: str | None
    ports: list[Port]


class Containers(Paged):
    items_field = "containers"

    counts: dict[str, int] = Field(description="Every container, by state")
    containers: list[Container] = Field(description="By name")

    def text(self) -> str:
        tally = ", ".join(f"{n} {s}" for s, n in sorted(self.counts.items()))
        lines = [f"{KIND} {self.instance}: {self.total} containers ({tally or 'none'})"]
        lines.extend(
            f"{c.name or '?'}: {c.state or '?'}, {c.status or '?'} "
            f"({c.image or c.image_digest or '?'})"
            for c in self.containers
        )
        if self.truncated:
            lines.append(f"(showing {self.returned} of {self.total})")
        return "\n".join(lines)


class ContainersInput(PagedInput):
    state: State | None = Field(default=None, description="Only containers in this state")


MAX_PORTS: Final = 50
MAX_MOUNTS: Final = 50


def _port_key(item: object) -> tuple[int, str, int] | None:
    """What orders a port, or None for one that is not shown: its container port, protocol and
    published port (none first). Two ports that are alike in these are alike in the answer."""
    if not isinstance(item, dict):
        return None
    private = whole(item.get("PrivatePort"))
    if private is None or not 0 < private < 65536:
        return None
    public = whole(item.get("PublicPort"))
    shown = public if public is not None and 0 < public < 65536 else 0
    return (private, word(item.get("Type")) or "", shown)


def _ports(value: object) -> list[Port]:
    """A container's ports, by container port, protocol and published port. Docker doesn't keep
    the order of its list from one call to the next, so the ports are sorted before the first
    ``MAX_PORTS`` are taken, and the same ones are shown each time."""
    keys = (key for key in map(_port_key, _items(value)) if key is not None)
    return [
        Port(private=private, public=public or None, protocol=protocol or None)
        for private, protocol, public in heapq.nsmallest(MAX_PORTS, keys)
    ]


def _created(value: object) -> str | None:
    seconds = whole(value)
    if seconds is None:
        return None
    try:
        moment = datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat().replace("+00:00", "Z")


# An image digest, or an image id, in the one form Docker writes it: public, not a secret, and the
# one value that says exactly what runs, so it is returned whole rather than redacted as hex.
_DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")


# A tag as Docker reads one: after the last ``:`` of the reference, and after its last ``/``. Its
# runs of four numbers (``4.10.3.0``) are a version, and not an address, so the shape passes do not
# read them. The registry in front of it is masked as any text is, so an address there stays
# hidden, with a port or without one, and so is a value the call holds, in a tag or out of it.
_TAG: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_FOUR_NUMBERS: Final = re.compile(r"(?<![0-9.])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?![0-9.])")


def _tag_versions(reference: str) -> list[tuple[int, int]]:
    """Where the tag of ``reference`` holds four numbers joined by dots; none where it has no tag,
    or where the reference is not one a registry could hold."""
    colon = reference.rfind(":")
    slash = reference.rfind("/")
    if colon <= slash or not _TAG.fullmatch(reference[colon + 1 :]):
        return []
    # A reference has a name before its tag, and one path part holds no other ``:``: the rest is
    # not a reference (``x/:192.0.2.10``, ``a/1:2:3:4:5:6:192.0.2.10``, ``2001:db8::1``).
    if reference[colon - 1 : colon] in ("/", ":", "") or ":" in reference[slash + 1 : colon]:
        return []
    return [
        (colon + 1 + m.start(), colon + 1 + m.end())
        for m in _FOUR_NUMBERS.finditer(reference[colon + 1 :])
    ]


def _reference(name: str) -> str | None:
    return text_keeping(KIND, "container.image", name, _tag_versions(name), max_length=200)


def _image(value: object) -> tuple[str | None, str | None]:
    """An image reference, redacted and fenced, and apart from it its digest, if it has one: a
    reference pinned by digest (``name:tag@sha256:...``), or an image id (``sha256:...``)."""
    if not isinstance(value, str):
        return None, None
    name, at, digest = value.rpartition("@")
    if at and _DIGEST.fullmatch(digest):
        return _reference(name), digest
    if _DIGEST.fullmatch(value):
        return None, value
    return _reference(value), None


def _summary(item: Mapping[str, Any]) -> Container:
    names = _items(item.get("Names"))
    project, service = _compose(item.get("Labels"))
    image, digest = _image(item.get("Image"))
    return Container(
        name=_name(_primary(names)),
        image=image,
        image_digest=digest,
        state=_state(item.get("State")),
        status=text(KIND, "container.status", item.get("Status"), max_length=100),
        created=_created(item.get("Created")),
        compose_project=project,
        compose_service=service,
        ports=_ports(item.get("Ports")),
    )


async def containers(context: ToolContext, arguments: ContainersInput) -> Containers:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        listed = as_list(await get_json(client, "containers"), KIND, instance)
    finally:
        await client.aclose()
    every = [_summary(item) for item in listed if isinstance(item, dict)]
    counts: dict[str, int] = {}
    for c in every:
        key = c.state.value if c.state is not None else "unknown"
        counts[key] = counts.get(key, 0) + 1
    wanted = [c for c in every if arguments.state is None or c.state == arguments.state]
    # Docker keeps names unique, so the rest only orders containers that have none.
    wanted.sort(key=lambda c: (c.name or "", c.image or c.image_digest or "", c.created or ""))
    shown = wanted[: arguments.limit]
    return Containers(
        instance=instance,
        total=len(wanted),
        returned=len(shown),
        truncated=len(shown) < len(wanted),
        counts=counts,
        containers=shown,
    )


class ContainerInput(InstanceInput):
    container: str = Field(
        pattern=NAME_PATTERN, max_length=128, description="The container's name or id"
    )


class HealthCheck(ToolItem):
    end: str | None
    exit_code: int | None
    output: str | None = Field(description="The check's output, redacted")


class Mount(ToolItem):
    destination: str | None = Field(description="Where it is mounted in the container")
    type: str | None
    read_write: bool | None


class Detail(ToolOutput):
    instance: str
    name: str | None
    image: str | None
    image_digest: str | None = Field(
        description="The image's digest, sha256:..., when the container names its image by one"
    )
    state: State | None
    exit_code: int | None
    error: str | None = Field(description="Docker's error for the container, if any")
    oom_killed: bool | None
    started: str | None
    finished: str | None
    restart_count: int | None
    restart_policy: str | None
    health: str | None = Field(description="none, starting, healthy or unhealthy")
    failing_streak: int | None
    health_checks: list[HealthCheck] = Field(description="The last few health checks")
    compose_project: str | None
    compose_service: str | None
    networks: list[str]
    mounts: list[Mount]

    def text(self) -> str:
        head = f"{KIND} {self.instance}: {self.name or '?'} is {self.state or '?'}"
        if self.health:
            head += f", health {self.health}"
        pinned = f" @{self.image_digest}" if self.image_digest else ""
        lines = [head, f"image {self.image or '?'}{pinned}, restarts {self.restart_count}"]
        if self.error:
            lines.append(f"error: {self.error}")
        lines.extend(f"check {c.end or '?'}: exit {c.exit_code}" for c in self.health_checks)
        return "\n".join(lines)


def _when(value: object) -> str | None:
    # Docker writes 0001-01-01T00:00:00Z for a time that has not happened.
    found = when(value)
    return None if found is None or found.startswith("0001-") else found


def _health_message(value: object) -> str | None:
    """A check's output as returned. Where Docker cut it, at its 4,096 bytes and with "...", the
    start of a value that ends the output, even one character of it, is masked too (#133)."""
    field = "health.output"
    if not (
        isinstance(value, str)
        and value.endswith("...")
        and len(value.encode("utf-8", "replace")) - 3 >= MAX_HEALTH_OUTPUT_BYTES
    ):
        return message(KIND, field, value)
    # The dots are Docker's, not part of the text read for a value: they go back where they were,
    # inside the fence, when the cut to length left room for them and the text is not one marker.
    shown = text(
        KIND,
        field,
        value[:-3],
        max_length=MESSAGE_LENGTH - 3,
        edge="end",
        edge_least=CUT_EDGE,
    )
    if (
        shown is None
        or shown.endswith(TRUNCATION_MARKER + FENCE_CLOSE)
        or unfenced(shown) == REDACTED
    ):
        return shown
    return shown.removesuffix(FENCE_CLOSE) + "..." + FENCE_CLOSE


def _health(value: object) -> tuple[str | None, int | None, list[HealthCheck]]:
    if not isinstance(value, dict):
        return None, None, []
    checks = [
        HealthCheck(
            end=_when(entry.get("End")),
            exit_code=whole(entry.get("ExitCode")),
            output=_health_message(entry.get("Output")),
        )
        for entry in _items(value.get("Log"))[-MAX_HEALTH_LOG:]
        if isinstance(entry, dict)
    ]
    status = value.get("Status")
    known = status if status in ("none", "starting", "healthy", "unhealthy") else None
    return known, whole(value.get("FailingStreak")), checks


def _mount_key(item: dict[str, Any]) -> tuple[str, str, int]:
    """What orders a mount: where it is mounted, its type, and whether it is writable, as the
    answer has it (no answer, read-only, writable)."""
    where, kind = item.get("Destination"), item.get("Type")
    writable = flag(item.get("RW"))
    return (
        where if isinstance(where, str) else "",
        kind if isinstance(kind, str) else "",
        -1 if writable is None else int(writable),
    )


def _mounts(value: object) -> list[Mount]:
    """A container's mounts, by destination, then type. Docker builds the list from a map, so its
    order changes between calls. The first ``MAX_MOUNTS`` are taken after the sort."""
    found = [item for item in _items(value) if isinstance(item, dict)]
    return [
        Mount(
            destination=text(KIND, "mount.destination", item.get("Destination"), max_length=200),
            type=word(item.get("Type")),
            read_write=flag(item.get("RW")),
        )
        for item in heapq.nsmallest(MAX_MOUNTS, found, key=_mount_key)
    ]


async def _inspect(client: ServiceClient, name: str) -> dict[str, Any]:
    return as_dict(await get_json(client, "inspect", path={"name": name}), KIND, client.instance)


def _detail(instance: str, found: Mapping[str, Any]) -> Detail:
    state = as_dict(found.get("State"), KIND, instance) if "State" in found else {}
    config = found.get("Config") if isinstance(found.get("Config"), dict) else {}
    host = found.get("HostConfig") if isinstance(found.get("HostConfig"), dict) else {}
    network = found.get("NetworkSettings")
    networks = network.get("Networks") if isinstance(network, dict) else None
    policy = host.get("RestartPolicy") if isinstance(host, dict) else None
    project, service = _compose(config.get("Labels") if isinstance(config, dict) else None)
    health, streak, checks = _health(state.get("Health"))
    image, digest = _image(config.get("Image") if isinstance(config, dict) else None)
    return Detail(
        instance=instance,
        name=_name(found.get("Name")),
        image=image,
        image_digest=digest,
        state=_state(state.get("Status")),
        exit_code=whole(state.get("ExitCode")),
        error=message(KIND, "container.error", state.get("Error")),
        oom_killed=flag(state.get("OOMKilled")),
        started=_when(state.get("StartedAt")),
        finished=_when(state.get("FinishedAt")),
        restart_count=whole(found.get("RestartCount")),
        restart_policy=word(policy.get("Name")) if isinstance(policy, dict) else None,
        health=health,
        failing_streak=streak,
        health_checks=checks,
        compose_project=project,
        compose_service=service,
        networks=sorted(
            n
            for n in (
                text(KIND, "network.name", key, max_length=128)
                for key in (networks if isinstance(networks, dict) else {})
            )
            if n is not None
        )[:20],
        mounts=_mounts(found.get("Mounts")),
    )


async def container(context: ToolContext, arguments: ContainerInput) -> Detail:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        found = await _inspect(client, arguments.container)
    finally:
        await client.aclose()
    return _detail(instance, found)


class LogsInput(InstanceInput):
    container: str = Field(
        pattern=NAME_PATTERN,
        max_length=128,
        description="The container's name, as listed in the instance's log_containers",
    )
    lines: int = Field(default=100, ge=1, le=MAX_LINES, description="How many of the last lines")


class LogLine(ToolItem):
    time: str | None
    stream: Literal["stdout", "stderr"] | None = Field(
        description="Unknown for a container with a TTY, whose output is one stream"
    )
    text: str | None


class Logs(ToolOutput):
    instance: str
    container: str
    lines: list[LogLine] = Field(description="Oldest first")
    truncated: bool = Field(description="True if older lines were left out to fit the result")

    def text(self) -> str:
        head = f"{KIND} {self.instance}: the last {len(self.lines)} lines of {self.container}"
        if self.truncated:
            head += " (older lines left out)"
        body = [f"{ln.time or '?'} {ln.stream or '-'}: {ln.text or ''}" for ln in self.lines]
        return "\n".join([head, *body])


_STREAMS: Final[Mapping[int, Literal["stdout", "stderr"]]] = {0: "stdout", 1: "stdout", 2: "stderr"}


type Stream = Literal["stdout", "stderr"]


def frames(content: bytes) -> Iterator[tuple[Stream, bytes]]:
    """The payloads of a multiplexed stream, one at a time; ToolError if it is not one."""
    at = 0
    while at < len(content):
        header = content[at : at + 8]
        if len(header) < 8 or header[0] not in _STREAMS or header[1:4] != b"\0\0\0":
            raise UnexpectedAnswer("the answer is not a Docker log stream")
        (size,) = struct.unpack(">I", header[4:8])
        payload = content[at + 8 : at + 8 + size]
        if len(payload) < size:
            raise UnexpectedAnswer("the answer is not a Docker log stream")
        yield _STREAMS[header[0]], payload
        at += 8 + size


def last_lines(payload: bytes, count: int) -> list[bytes]:
    """The last ``count`` lines of ``payload``, split at ``\n``, leaving the rest unsplit."""
    pieces = payload.rsplit(b"\n", count + 1)
    if pieces[-1] == b"":
        pieces.pop()
    return pieces[-count:] if pieces else []


def _decoded(raw: bytes) -> str:
    """``raw`` cut to ``MAX_LINE_BYTES`` and decoded."""
    return raw[:MAX_LINE_BYTES].removesuffix(b"\r").decode("utf-8", "replace")


# How much of a word a cut line gives up at most: more than any value held is long.
WORD_LIMIT: Final = 256


def _whole_words(decoded: str, next_byte: bytes) -> str:
    """``decoded``, a line cut where ``next_byte`` was its next, without the word the cut is in,
    or without its last ``WORD_LIMIT`` characters where the word is longer."""
    if next_byte.isspace():
        return decoded
    end, floor = len(decoded), max(len(decoded) - WORD_LIMIT, 0)
    while end > floor and not decoded[end - 1].isspace():
        end -= 1
    return decoded[:end]


def _line(stream: Stream | None, raw: bytes, *, first: bool = False) -> LogLine:
    """A line of ``<RFC 3339 time> <text>``, as Docker writes it with timestamps. The first line
    of each stream may go on from a line split before it, and a line cut at ``MAX_LINE_BYTES``
    ends where it was cut: the part of a held value at that edge is masked too, and with values
    held a word the cut is in is not shown, which a form the masker does not read (a Base64
    run, half a character) could still be. A first line that is also cut has both edges, which the
    masker takes one at a time: with values held, it is not shown."""
    cut = len(raw) > MAX_LINE_BYTES
    held = cut and bool(held_values())
    decoded = _decoded(raw)
    if held and not first:
        decoded = _whole_words(decoded, raw[MAX_LINE_BYTES : MAX_LINE_BYTES + 1])
    stamp, _, rest = decoded.partition(" ")
    moment = when(stamp)
    shown = rest if moment is not None else decoded
    if held and first:
        return LogLine(time=moment, stream=stream, text=redacted(KIND, "log.line", shown))
    edge: Edge | None = "start" if first else "end" if cut else None
    least = UNSURE_EDGE if first else CUT_EDGE
    line = text(KIND, "log.line", shown, max_length=MESSAGE_LENGTH, edge=edge, edge_least=least)
    return LogLine(time=moment, stream=stream, text=line)


def _pieces(payload: bytes, count: int) -> tuple[list[bytes], list[bool]]:
    """:func:`last_lines`, and for each whether it is the payload's first line."""
    pieces = last_lines(payload, count)
    whole = len(pieces) == payload.count(b"\n") + (not payload.endswith(b"\n"))
    return pieces, [whole and i == 0 for i in range(len(pieces))]


def _unstamped(payload: bytes) -> bytes:
    """A frame's payload without the time Docker writes before each message."""
    stamp, space, _ = payload[:64].partition(b" ")
    if space and when(stamp.decode("utf-8", "replace")) is not None:
        return payload[len(stamp) + 1 :]
    return payload


@dataclass
class _Partial:
    """A line Docker split into partial messages, as far as its frames have come."""

    parts: list[bytes]
    size: int


def parse_logs(content: bytes, tty: bool, count: int) -> list[LogLine]:
    """The last ``count`` lines of a log answer, oldest first.

    Docker splits a line longer than its 16 KiB buffer (moby daemon/logger/copier.go) into partial
    messages, and writes each on its own, with the line's time and no ``\n``
    (api/server/httputils/write_log_stream.go). In frames, such a frame is joined to the next of
    its stream, less its time, so a value is never cut by Docker where MCParr shows it; the line
    keeps the place of its first part. With a TTY, the rest follows on the same line, past what is
    read of it."""
    if tty:
        raws, firsts = _pieces(content, count)
        return [_line(None, raw, first=f) for raw, f in zip(raws, firsts, strict=True)]
    kept: deque[tuple[Stream, bytes | _Partial, bool]] = deque(maxlen=count)
    split: dict[Stream, _Partial] = {}
    seen: set[Stream] = set()
    for stream, payload in frames(content):
        first = stream not in seen
        seen.add(stream)
        partial = split.pop(stream, None)
        if partial is not None:
            head, newline, payload = _unstamped(payload).partition(b"\n")
            if partial.size <= MAX_LINE_BYTES:
                partial.parts.append(head)
                partial.size += len(head)
            if not newline:
                split[stream] = partial
                continue
        raws, firsts = _pieces(payload, count)
        flags = [first and f for f in firsts]
        lines: list[bytes | _Partial] = list(raws)
        if raws and not payload.endswith(b"\n"):
            split[stream] = _Partial([raws[-1]], len(raws[-1]))
            lines[-1] = split[stream]
        kept.extend((stream, line, f) for line, f in zip(lines, flags, strict=True))
    return [
        _line(stream, b"".join(line.parts) if isinstance(line, _Partial) else line, first=f)
        for stream, line, f in kept
    ]


def _fit(lines: list[LogLine]) -> tuple[list[LogLine], bool]:
    """The newest lines that fit the budget, oldest first."""
    kept: list[LogLine] = []
    budget = LOG_BUDGET
    for line in reversed(lines):
        cost = len(json.dumps(line.model_dump())) + 2
        if cost > budget:
            break
        budget -= cost
        kept.append(line)
    kept.reverse()
    return kept, len(kept) < len(lines)


async def logs(context: ToolContext, arguments: LogsInput) -> Logs:
    instance = choose_instance(context, KIND, arguments.instance)
    options = context.options(instance)
    if not isinstance(options, Options) or arguments.container not in options.log_containers:
        raise BadArguments(
            f"{KIND} instance {instance!r}: the logs of {arguments.container!r} may not be read; "
            "its administrator can add it to the instance's log_containers"
        )
    client = context.client(instance)
    try:
        found = await _inspect(client, arguments.container)
        # The allowlist names a container; an id that resolves to it is not the same request.
        if found.get("Name") != f"/{arguments.container}":
            raise NotFound(f"{KIND} instance {instance!r}: no container named it")
        config = found.get("Config")
        tty = flag(config.get("Tty")) if isinstance(config, dict) else None
        if tty is None:
            raise UnexpectedAnswer(
                f"{KIND} instance {instance!r}: the inspection has no TTY setting"
            )
        response = await client.send(
            "logs", path={"name": arguments.container}, query={"tail": arguments.lines}
        )
    finally:
        await client.aclose()
    parsed = await anyio.to_thread.run_sync(parse_logs, response.content, tty, arguments.lines)
    shown, cut = _fit(parsed)
    return Logs(instance=instance, container=arguments.container, lines=shown, truncated=cut)


TOOLS: Final = (
    ToolSpec(
        name="docker_containers",
        title="Docker containers",
        description="Every container, running or not, through a read-only socket proxy: each "
        "one's name, image, state, Docker's status summary, creation time, Compose project and "
        "service, and ports. Never its environment, command or other labels.",
        service=KIND,
        input_model=ContainersInput,
        output_model=Containers,
        run=containers,
        requests=("containers",),
    ),
    ToolSpec(
        name="docker_container",
        title="Docker container",
        description="One container in detail: its state, exit code and error, start and finish "
        "times, restarts, health and its last checks, Compose project and service, networks and "
        "where volumes are mounted inside it. Never its environment, command or host paths.",
        service=KIND,
        input_model=ContainerInput,
        output_model=Detail,
        run=container,
        requests=("inspect",),
    ),
    ToolSpec(
        name="docker_logs",
        title="Docker logs",
        description="The last lines of a container's log, with times and streams, redacted. "
        "Only for a container its administrator listed in the instance's log_containers.",
        service=KIND,
        input_model=LogsInput,
        output_model=Logs,
        run=logs,
        requests=("inspect", "logs"),
    ),
)

DOCKER: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.FILE_PATH,
        }
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("version",),
    tools=TOOLS,
    needs=(ToolNeed("docker_logs", "log_containers", _has_log_containers),),
)
