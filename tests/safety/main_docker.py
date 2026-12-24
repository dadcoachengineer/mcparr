"""Docker's masking as main had it at 940a812, before the move to the shared masker (#333, step 6):
the kind's functions that read text from Docker, with its redactor path and its bound (#134), kept
as the yardstick of what the kind showed. Only what the oracle calls is kept: names, images,
health output, and log lines from bytes. ``text()`` and ``message()`` here are ``common``'s as they
were for a kind not on the masker, because the kind's own now take the masker's path.
"""

from __future__ import annotations

import re
import struct
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

from pydantic import Field

from mcparr.kinds.common import (
    MESSAGE_LENGTH,
    as_dict,
    bounded_text,
    flag,
    unfenced,
    when,
    whole,
    word,
)
from mcparr.safety.fence import fence, one_line
from mcparr.safety.redact import (
    REDACTED,
    cut_held,
    held_bounded,
    held_margin,
    redact,
    shows_other,
    trim_held,
)
from mcparr.tools.registry import ToolError, ToolItem, ToolOutput

KIND: Final = "docker"


def text(service: str, field: str, value: object, *, max_length: int = 300) -> str | None:
    """:func:`mcparr.kinds.common.text` on the redactor's path, as it was for Docker."""
    if not isinstance(value, str) or value == "":
        return None
    return bounded_text(
        service,
        field,
        lambda: fence(service, field, redact(one_line(value)), max_length=max_length),
        max_length,
    )


def message(service: str, field: str, value: object) -> str | None:
    return text(service, field, value, max_length=MESSAGE_LENGTH)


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
COMPOSE_PROJECT: Final = "com.docker.compose.project"
COMPOSE_SERVICE: Final = "com.docker.compose.service"

type ContainerName = Annotated[str, Field(pattern=NAME_PATTERN)]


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


def _ports(value: object) -> list[Port]:
    found: list[Port] = []
    for item in _items(value)[:50]:
        if not isinstance(item, dict):
            continue
        private = whole(item.get("PrivatePort"))
        if private is None or not 0 < private < 65536:
            continue
        public = whole(item.get("PublicPort"))
        found.append(
            Port(
                private=private,
                public=public if public is not None and 0 < public < 65536 else None,
                protocol=word(item.get("Type")),
            )
        )
    return found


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


def _image(value: object) -> tuple[str | None, str | None]:
    """An image reference, redacted and fenced, and apart from it its digest, if it has one: a
    reference pinned by digest (``name:tag@sha256:...``), or an image id (``sha256:...``)."""
    if not isinstance(value, str):
        return None, None
    name, at, digest = value.rpartition("@")
    if at and _DIGEST.fullmatch(digest):
        return text(KIND, "container.image", name, max_length=200), digest
    if _DIGEST.fullmatch(value):
        return None, value
    return text(KIND, "container.image", value, max_length=200), None


def _summary(item: Mapping[str, Any]) -> Container:
    names = _items(item.get("Names"))
    project, service = _compose(item.get("Labels"))
    image, digest = _image(item.get("Image"))
    return Container(
        name=_name(names[0]) if names else None,
        image=image,
        image_digest=digest,
        state=_state(item.get("State")),
        status=text(KIND, "container.status", item.get("Status"), max_length=100),
        created=_created(item.get("Created")),
        compose_project=project,
        compose_service=service,
        ports=_ports(item.get("Ports")),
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
    """A check's output as returned, bounded from Docker's text to the message, the trim at
    Docker's cut included (#134)."""
    field = "health.output"
    return bounded_text(
        KIND, field, lambda: message(KIND, field, _health_output(value)), MESSAGE_LENGTH
    )


def _health_output(value: object) -> object:
    """A check's output; if Docker cut it, without a held value's first part at the cut."""
    if not isinstance(value, str) or not value.endswith("..."):
        return value
    if len(value.encode("utf-8", "replace")) - 3 < MAX_HEALTH_OUTPUT_BYTES:
        return value
    return trim_held(value[:-3], end=True) + "..."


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


def _mounts(value: object) -> list[Mount]:
    return [
        Mount(
            destination=text(KIND, "mount.destination", item.get("Destination"), max_length=200),
            type=word(item.get("Type")),
            read_write=flag(item.get("RW")),
        )
        for item in _items(value)[:50]
        if isinstance(item, dict)
    ]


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


class LogLine(ToolItem):
    time: str | None
    stream: Literal["stdout", "stderr"] | None = Field(
        description="Unknown for a container with a TTY, whose output is one stream"
    )
    text: str | None


_STREAMS: Final[Mapping[int, Literal["stdout", "stderr"]]] = {0: "stdout", 1: "stdout", 2: "stderr"}


type Stream = Literal["stdout", "stderr"]


def frames(content: bytes) -> Iterator[tuple[Stream, bytes]]:
    """The payloads of a multiplexed stream, one at a time; ToolError if it is not one."""
    at = 0
    while at < len(content):
        header = content[at : at + 8]
        if len(header) < 8 or header[0] not in _STREAMS or header[1:4] != b"\0\0\0":
            raise ToolError("the answer is not a Docker log stream")
        (size,) = struct.unpack(">I", header[4:8])
        payload = content[at + 8 : at + 8 + size]
        if len(payload) < size:
            raise ToolError("the answer is not a Docker log stream")
        yield _STREAMS[header[0]], payload
        at += 8 + size


def last_lines(payload: bytes, count: int) -> list[bytes]:
    """The last ``count`` lines of ``payload``, split at ``\n``, leaving the rest unsplit."""
    pieces = payload.rsplit(b"\n", count + 1)
    if pieces[-1] == b"":
        pieces.pop()
    return pieces[-count:] if pieces else []


def _decoded(raw: bytes) -> str:
    """``raw`` cut to ``MAX_LINE_BYTES`` and decoded; a held credential the cut would split is
    removed whole, so no first part of it is left (GHSA-g586-q6f4-wwfc)."""
    head = raw[:MAX_LINE_BYTES].removesuffix(b"\r").decode("utf-8", "replace")
    margin = held_margin()
    if len(raw) <= MAX_LINE_BYTES or not margin:
        return head
    # A character of a held value is at most 4 bytes of UTF-8.
    return cut_held(raw[: MAX_LINE_BYTES + 4 * margin].decode("utf-8", "replace"), len(head))


def _line(stream: Stream | None, raw: bytes, *, first: bool = False) -> LogLine:
    """A line of ``<RFC 3339 time> <text>``, as Docker writes it with timestamps. The first line
    of each stream may go on from a line split before it: a held value's end is removed from it.
    Bounded from the bytes to the line given, the cut and the split at the time included (#134)."""
    masked = LogLine(time=None, stream=stream, text=fence(KIND, "log.line", REDACTED))
    return held_bounded(
        lambda: _line_read(stream, raw, first=first),
        masked,
        shows=lambda line, before: shows_other(
            f"{line.time} {unfenced(line.text)}", f"{before.time} {unfenced(before.text)}"
        ),
    )


def _line_read(stream: Stream | None, raw: bytes, *, first: bool) -> LogLine:
    decoded = _decoded(raw)
    stamp, _, rest = decoded.partition(" ")
    moment = when(stamp)
    shown = rest if moment is not None else decoded
    if first:
        shown = trim_held(shown, start=True, least=UNSURE_EDGE)
    return LogLine(time=moment, stream=stream, text=message(KIND, "log.line", shown))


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
    keep = MAX_LINE_BYTES + 4 * held_margin()
    kept: deque[tuple[Stream, bytes | _Partial, bool]] = deque(maxlen=count)
    split: dict[Stream, _Partial] = {}
    seen: set[Stream] = set()
    for stream, payload in frames(content):
        first = stream not in seen
        seen.add(stream)
        partial = split.pop(stream, None)
        if partial is not None:
            head, newline, payload = _unstamped(payload).partition(b"\n")
            if partial.size < keep:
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
