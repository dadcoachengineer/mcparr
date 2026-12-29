"""Docker (PRD sections 4 and 5): containers and allowed logs, through a filtering socket proxy.

MCParr never mounts the Docker socket. The instance's URL is a socket proxy that passes GET
requests to the Docker Engine API and refuses the rest, but for the one POST of a restart where
the owner runs such a proxy (``docs/restart-proxy.md``). MCParr's own request list (R1) pins four
reads, from the Engine API's specification (moby ``api/swagger.yaml``, read 2026-12-16 at v27.5.1,
API 1.47, and v28.0.0, API 1.48; Apache-2.0), unversioned so the daemon answers at its own version:

- ``GET /version``: the probe (``Version``).
- ``GET /containers/json?all=true``: every container, running or not (``docker_containers``).
- ``GET /containers/{name}/json``: one container's inspection (``docker_container``, and the
  check before ``docker_logs``).
- ``GET /containers/{name}/logs?stdout=true&stderr=true&timestamps=true&tail=N[&since=T]``: the
  last lines of a container's log, for a container the administrator named in the instance's
  ``log_containers`` option (``docker_logs``). ``since`` (a whole number of seconds, Docker's
  Unix time) is sent only when a call asks for it, and ``tail`` a second time at most, to make up
  for the blank lines the first answer held (see :func:`logs`). ``follow`` is never sent, so the
  answer ends. A restart is not on this list: it is
  :mod:`mcparr.writes.actions.docker`, and needs a proxy that passes it (``docs/restart-proxy.md``).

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

import contextlib
import heapq
import ipaddress
import math
import re
import struct
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, Self, overload

import anyio
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from mcparr import seen_names
from mcparr.config import KindSchema
from mcparr.kinds.base import (
    Choice,
    ChoiceList,
    Listed,
    Probe,
    ServiceKind,
    ToolNeed,
    clean_version,
)
from mcparr.kinds.common import (
    MESSAGE_LENGTH,
    InstanceInput,
    Paged,
    as_app_dict,
    as_dict,
    as_list,
    check_cancelled,
    choose_instance,
    flag,
    get_json,
    masking,
    message,
    read_rows,
    redacted,
    searchable,
    text,
    text_keeping,
    unfenced,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import OffsetInput
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ResponseTooLarge, ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.fence import FENCE_CLOSE, TRUNCATION_MARKER
from mcparr.safety.masker import Edge
from mcparr.safety.redact import REDACTED, held_values
from mcparr.tools.registry import (
    FREE_TEXT,
    BadArguments,
    NotFound,
    ToolContext,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)

KIND: Final = "docker"
# A container name as Docker accepts it (``[a-zA-Z0-9][a-zA-Z0-9_.-]+``), or a hexadecimal id.
NAME_PATTERN: Final = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$"
_NAME: Final = re.compile(NAME_PATTERN)
# Docker finds a container by its full id, its name, or the start of an id that only one has
# (``GetContainer``, moby ``daemon/container.go``; ``docker ps`` shows 12 digits).
_ID: Final = re.compile(r"[0-9a-f]{64}")
SHORT_ID: Final = 12
MAX_LOG_CONTAINERS: Final = 200
MAX_LINES: Final = 500
POOL: Final = anyio.CapacityLimiter(2)  # the threads that mask a log (#352)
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


def container_choices(listed: object) -> list[Choice]:
    """The containers a container list gives, each by the name Docker reports for it without its
    slash, that a ``log_containers`` entry can be (an entry has to fit :data:`NAME_PATTERN`), in
    order, once each. With each, its image and Compose service, which only help to group it (the
    page never shows them), and whether it runs. Not masked: the page that offers them is the
    administrator's, and a name is stored as it is. (#503)"""
    found: dict[str, Choice] = {}
    for item in _items(listed):
        if not isinstance(item, dict):
            continue
        name = _primary(_items(item.get("Names")))
        if not isinstance(name, str) or not re.fullmatch(NAME_PATTERN, name.removeprefix("/")):
            continue
        name = name.removeprefix("/")
        labels = item.get("Labels")
        service = labels.get(COMPOSE_SERVICE) if isinstance(labels, dict) else None
        image = item.get("Image")
        found.setdefault(
            name,
            Choice(
                name,
                image if isinstance(image, str) else None,
                service if isinstance(service, str) else None,
                not isinstance(item.get("State"), str) or item.get("State") == "running",
            ),
        )
    return sorted(found.values(), key=lambda c: (c.name.casefold(), c.name))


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
            free_query=frozenset({"tail", "since"}),
        ),
    ),
)


async def probe(client: ServiceClient) -> Probe:
    answer = as_app_dict(
        await get_json(client, "version"), KIND, client.instance, "Version", "ApiVersion"
    )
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
    scope: Literal["all", "specific", "loopback"] | None = Field(
        description="Who can reach the published port: all (every address of the host), loopback "
        "(this machine only) or specific (an address of one network); the widest where it is "
        "published in more than one way. Null if the port is not published. The address itself "
        "is never returned"
    )


type Health = Literal["none", "starting", "healthy", "unhealthy"]
_HEALTHS: Final = ("none", "starting", "healthy", "unhealthy")
# What Docker writes in a container's status text when it has a health check (moby
# container/state.go, State.String and Health.String, the same in v27.5.1 and docker-v29.10.2): a
# running container that is neither paused nor restarting reads "Up <duration> (healthy)",
# "(unhealthy)" or "(health: starting)", and with no health check just "Up <duration>".
_UP: Final = re.compile(r"Up [^()]+?(?: \((healthy|unhealthy|health: starting)\))?")


def _health_of(item: Mapping[str, Any], state: State | None) -> Health | None:
    """A container's health, from the summary's own ``Health.Status`` (API 1.52 and later, which
    gives ``none`` for a container with no check or not running), else from its status text, as
    far as the text tells it: ``none`` for a running container whose text names no check and for
    one that is not running (as 1.52 does), and unknown (None) for one that is paused or
    restarting, whose text leaves its check out, and for any text that is not Docker's."""
    own = item.get("Health")
    if isinstance(own, dict):
        status = own.get("Status")
        return next((h for h in _HEALTHS if h == status), None)
    if state in (State.created, State.exited, State.dead, State.removing):
        return "none"
    status_text = item.get("Status")
    if state is not State.running or not isinstance(status_text, str):
        return None
    found = _UP.fullmatch(status_text)
    if found is None:
        return None
    check = found.group(1)
    if check is None:
        return "none"
    return "healthy" if check == "healthy" else "unhealthy" if check == "unhealthy" else "starting"


class Container(ToolItem):
    name: str | None
    image: str | None
    image_digest: str | None = Field(
        description="The image's digest, sha256:..., when the container names its image by one"
    )
    state: State | None
    status: str | None = Field(description="Docker's own summary, such as 'Up 3 hours'")
    health: Health | None = Field(
        description="none, starting, healthy or unhealthy, read from Docker's summary; null where "
        "it can't be told (a paused or restarting container). The restart count needs a request "
        "for each container: docker_container has it"
    )
    created: str | None
    compose_project: str | None
    compose_service: str | None
    ports: list[Port]
    # Never in an answer (see ``ref`` and ``handle``).
    _id: str = PrivateAttr(default="")
    _name_as_is: bool = PrivateAttr(default=False)

    @property
    def handle(self) -> str | None:
        """What an answer may name to ``docker_container`` for this container: its name where the
        answer shows it as Docker has it, else its short id, which says nothing of the name."""
        if self._name_as_is and self.name is not None:
            return unfenced(self.name)
        return self._id[:SHORT_ID] or None

    @property
    def ref(self) -> str | None:
        """What MCParr asks Docker for this container's details by: the id, which masking does
        not take away. For MCParr's own requests, not for an answer."""
        return self._id or self.handle


class Containers(Paged):
    counts_offset_rows = True
    items_field = "containers"

    counts: dict[str, int] = Field(description="Every container, by state")
    containers: list[Container] = Field(description="By name")
    # Never in an answer (see ``listed``).
    _listed: tuple[tuple[str | None, str | None], ...] = PrivateAttr(default=())
    _whole: bool = PrivateAttr(default=False)

    @property
    def listed(self) -> tuple[tuple[tuple[str | None, str | None], ...], bool]:
        """Each row's own name and id, unmasked, for MCParr's own comparing, and whether that is
        every row of Docker's list with both."""
        return self._listed, self._whole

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


class ContainersInput(OffsetInput):
    narrows = ("state",)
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


_SCOPES: Final = ("all", "specific", "loopback")


def _scope(value: object) -> Literal["all", "specific", "loopback"]:
    """How far a host address reaches, and never which: ``0.0.0.0`` and ``::`` reach all, a
    loopback address this machine only, and any other, or one that is not read, one network."""
    try:
        address = ipaddress.ip_address(value.strip()) if isinstance(value, str) else None
    except ValueError:
        address = None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address is not None and address.is_unspecified:
        return "all"
    return "loopback" if address is not None and address.is_loopback else "specific"


def _ports(value: object) -> list[Port]:
    """A container's ports, by container port, protocol and published port, each once: Docker lists
    a port published on every address twice, for IPv4 and for IPv6, and on this machine twice, as
    ``127.0.0.1`` and ``::1``. A port published in more than one way is one entry with the widest
    ``scope`` and no address. Docker doesn't keep the order of its list from one call to the next,
    so the ports are sorted before the first ``MAX_PORTS`` are taken, and the same ones are shown
    each time."""
    scopes: dict[tuple[int, str, int], int] = {}
    for item in _items(value):
        key = _port_key(item)
        if key is not None:
            wide = _SCOPES.index(_scope(item.get("IP"))) if key[2] else len(_SCOPES)
            scopes[key] = min(scopes.get(key, wide), wide)
    return [
        Port(
            private=private,
            public=public or None,
            protocol=protocol or None,
            scope=_SCOPES[scopes[(private, protocol, public)]] if public else None,
        )
        for private, protocol, public in heapq.nsmallest(MAX_PORTS, scopes)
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
    state = _state(item.get("State"))
    names = _items(item.get("Names"))
    project, service = _compose(item.get("Labels"))
    image, digest = _image(item.get("Image"))
    reported = _primary(names)
    found = Container(
        name=_name(reported),
        image=image,
        image_digest=digest,
        state=state,
        status=text(KIND, "container.status", item.get("Status"), max_length=100),
        health=_health_of(item, state),
        created=_created(item.get("Created")),
        compose_project=project,
        compose_service=service,
        ports=_ports(item.get("Ports")),
    )
    found._id = _full_id(item.get("Id"))
    found._name_as_is = (
        isinstance(reported, str)
        and found.name is not None
        and unfenced(found.name) == reported.removeprefix("/")
        and _NAME.fullmatch(unfenced(found.name)) is not None
    )
    return found


def _full_id(value: object) -> str:
    """A container's id as Docker makes them (64 hex digits), or "" for anything else."""
    return value if isinstance(value, str) and _ID.fullmatch(value) else ""


# Every container the engine lists has these (``GET /containers/json``, ``ContainerSummary``).
_ROW_KEYS: Final = ("Id", "Names", "Image", "State")


# While Compose makes a container anew, one of the two is named <12 hex digits of the old id>_name
# (``recreateContainer``, docker/compose ``pkg/compose/convergence.go``): the same container's name.
_BEING_REPLACED: Final = re.compile(r"[0-9a-f]{12}_(?=.)")


def _own_name(item: Mapping[str, Any]) -> str | None:
    """A row's name as it is held in memory and coded in a snapshot, unmasked."""
    reported = _primary(_items(item.get("Names")))
    if not isinstance(reported, str):
        return None
    return _BEING_REPLACED.sub("", reported.removeprefix("/"), count=1) or None


def _raw_ident(item: Mapping[str, Any]) -> str | None:
    """A row's id as Docker gave it, which a snapshot codes."""
    ident = item.get("Id")
    return ident if isinstance(ident, str) and ident else None


def shown_name(name: str) -> str | None:
    """A name held in memory, as ``docker_containers`` would show it now."""
    return _name(name)


async def roster(client: ServiceClient) -> list[Listed] | None:
    """Every container, for a snapshot; None unless each row of the whole list was read."""
    answer = await get_json(client, "containers")
    if not isinstance(answer, list):
        return None
    found: list[Listed] = []
    for item in answer:
        if not isinstance(item, dict):
            return None
        name, ident = _own_name(item), item.get("Id")
        if name is None or not isinstance(ident, str) or not ident:
            return None
        found.append(Listed(name, ident))
    seen_names.remember(client.instance, (c.name for c in found))
    return found


async def containers(context: ToolContext, arguments: ContainersInput) -> Containers:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        answer = await get_json(client, "containers")
        listed = read_rows(answer, KIND, instance, *_ROW_KEYS)
    finally:
        await client.aclose()
    rows = tuple((_own_name(item), _raw_ident(item)) for item in listed)
    seen_names.remember(instance, (name for name, _ in rows if name))
    every = [_summary(item) for item in listed]
    counts: dict[str, int] = {}
    for c in every:
        key = c.state.value if c.state is not None else "unknown"
        counts[key] = counts.get(key, 0) + 1
    wanted = [c for c in every if arguments.state is None or c.state == arguments.state]
    # Docker keeps names unique, so the rest only orders containers that have none.
    wanted.sort(key=lambda c: (c.name or "", c.image or c.image_digest or "", c.created or ""))
    shown = wanted[arguments.offset : arguments.offset + arguments.limit]
    result = Containers(
        instance=instance,
        total=len(wanted),
        returned=len(shown),
        truncated=arguments.offset + len(shown) < len(wanted),
        counts=counts,
        containers=shown,
    )
    result._listed = rows
    result._whole = len(listed) == len(as_list(answer, KIND, instance)) and all(
        name and ident for name, ident in rows
    )
    return result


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
    return as_app_dict(
        await get_json(client, "inspect", path={"name": name}), KIND, client.instance, "Id", "State"
    )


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


@contextlib.asynccontextmanager
async def inspecting(
    context: ToolContext, instance: str
) -> AsyncIterator[Callable[[str], Awaitable[Detail]]]:
    """One client for many containers' details, closed at the end also when the caller is cut or
    cancelled. A client of its own for each costs about 10 ms of SSL setup on the event loop."""
    chosen = choose_instance(context, KIND, instance)
    client = context.client(chosen)

    async def one(container: str) -> Detail:
        name = ContainerInput(instance=chosen, container=container).container
        return _detail(chosen, await _inspect(client, name))

    try:
        yield one
    finally:
        with anyio.CancelScope(shield=True):
            await client.aclose()


async def container(context: ToolContext, arguments: ContainerInput) -> Detail:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        found = await _inspect(client, arguments.container)
    finally:
        await client.aclose()
    return _detail(instance, found)


# The most lines one answer is asked for, to make up for blank lines (see :func:`logs`).
TAIL_LIMIT: Final = 2000
# The longest time ``since`` may reach back, and the units a duration is written in.
MAX_SINCE_SECONDS: Final = 366 * 86400
_UNITS: Final = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_DURATION_PATTERN: Final = r"(?:[0-9]{1,6}[smhdw]){1,6}"
_TIME_PATTERN: Final = (
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?"
    r"(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"
)
_DURATION: Final = re.compile(_DURATION_PATTERN)
_TIME: Final = re.compile(_TIME_PATTERN)


def since_seconds(value: str, now: datetime) -> int:
    """``value``, a duration (``90s``, ``30m``, ``2h``, ``1d``, ``1w``, or several, ``1h30m``) back
    from ``now`` or an RFC 3339 time with its zone (``2026-12-24T06:00:00Z``), as the whole seconds
    of Unix time Docker's ``since`` takes. :class:`BadArguments` for anything else, a time that
    is not past or not after 1970, and a duration of nothing or of more than 366 days. Checked
    here, before it goes into a request."""
    if _DURATION.fullmatch(value):
        seconds = sum(int(n) * _UNITS[u] for n, u in re.findall(r"([0-9]+)([smhdw])", value))
        if not 0 < seconds <= MAX_SINCE_SECONDS:
            raise BadArguments("since: a duration is from 1 second to 366 days")
        return math.floor(now.timestamp()) - seconds
    if _TIME.fullmatch(value):
        try:
            moment = datetime.fromisoformat(value.replace("z", "Z").replace("t", "T"))
            moved = moment.astimezone(UTC)
        except (ValueError, OverflowError) as error:
            raise BadArguments("since: not a time of the day") from error
        seconds = math.floor(moved.timestamp())
        if seconds <= 0 or seconds > math.floor(now.timestamp()):
            raise BadArguments("since: a time after 1970-01-01 and not in the future")
        return seconds
    raise BadArguments(
        "since: a duration such as 90s, 30m, 2h, 1d or 1h30m, or a time with its zone such as "
        "2026-12-24T06:00:00Z"
    )


class LogsInput(InstanceInput):
    narrows = ("contains", "exclude")
    pages_by = "offset"
    container: str = Field(
        pattern=NAME_PATTERN,
        max_length=128,
        description="The container's name, as listed in the instance's log_containers",
    )
    lines: int = Field(
        default=100,
        ge=1,
        le=MAX_LINES,
        description="How many of the last lines, not counting blank ones and those exclude "
        "leaves out. "
        "With since, the last lines Docker holds, of which only those since that time are read",
    )
    offset: int = Field(
        default=0,
        ge=0,
        le=TAIL_LIMIT - 1,
        description="Newest lines to skip, blank ones not counted, to read older lines: the "
        "next_offset of an answer. Docker is asked for its last "
        f"{TAIL_LIMIT} lines at most, so a log can be read back only that far. The log grows "
        "between two calls, so a newer line shifts the rest and one may come twice",
    )
    since: str | None = Field(
        default=None,
        max_length=40,
        pattern=f"^(?:{_DURATION_PATTERN}|{_TIME_PATTERN})$",
        description="Only lines from this time on: a duration back from now (90s, 30m, 2h, 1d, "
        "1h30m; at most 366 days) or a time with its zone (2026-12-24T06:00:00Z)",
    )
    contains: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        json_schema_extra={FREE_TEXT: True},
        description="Only the lines of those read whose text, as it is shown here, holds this "
        "text, in any letter case. A plain text, no pattern. A value that is hidden can't be "
        "found by it: [REDACTED] can. lines_searched says how many lines were searched",
    )
    exclude: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        json_schema_extra={FREE_TEXT: True},
        description="Leaves out the lines of those read whose text, as it is shown here, holds "
        "this text, in any letter case, such as a progress line's words. A plain text, no "
        "pattern, compared as contains is. The call reads further back until `lines` other lines "
        f"are left, or Docker's last {TAIL_LIMIT} lines are read; contains then searches those. "
        "lines_excluded says how many were left out",
    )


class LogLine(ToolItem):
    time: str | None
    stream: Literal["stdout", "stderr"] | None = Field(
        description="Unknown for a container with a TTY, whose output is one stream"
    )
    text: str | None


class Logs(ToolOutput):
    cut_field = "lines"
    newest_last = True

    instance: str
    container: str
    lines: list[LogLine] = Field(description="Oldest first")
    truncated: bool = Field(description="True if older lines are not shown, to fit the result")
    offset: int = Field(
        default=0,
        exclude_if=lambda value: value == 0,
        description="The newest lines that were skipped (not blank ones): the `offset` asked for",
    )
    lines_wanted: int = Field(description="The `lines` asked for")
    next_offset: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The `offset` to ask with to read on, to the lines older than these; absent "
        "when there are none Docker can be asked for",
    )
    blank_lines_left_out: int = Field(
        description="Blank lines (nothing but spaces, or nothing that shows) among the lines "
        "read, back to the oldest one returned or looked at by contains or exclude, which are not "
        "returned"
    )
    lines_read: int = Field(description="How many lines Docker's last answer held, blank included")
    count_reached: bool = Field(
        description="True if as many lines as asked for were read, blank ones not counted; "
        "false if the log, or its part since the time asked for, has fewer, or if more than "
        f"{TAIL_LIMIT} lines had to be read to find them"
    )
    older_lines_unread: bool = Field(
        description="True if Docker may hold older lines that were not read: it gave every "
        "message it was asked for (a line it split, over 16 KiB, counts as several)"
    )
    lines_asked: int = Field(description="How many lines the last request asked Docker for")
    since: str | None = Field(description="The time since was read as, in UTC, to the second")
    lines_searched: int | None = Field(
        description="With contains, how many lines were searched: the lines read, blank ones "
        "not counted. Null without it"
    )
    lines_looked_at: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With exclude, how many lines that are not blank this call looked at, from "
        "the newest after `offset` back to the oldest one it needed: lines_excluded is counted "
        "among these. Absent without exclude",
    )
    lines_excluded: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With exclude, how many of the lines_looked_at this call left out because "
        "they hold that text. "
        "After a page cut to fit, the next page reads the older of them again. Absent without "
        "exclude",
    )
    read_back_too_large: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=f"With exclude: Docker's last {TAIL_LIMIT} lines are more than MCParr reads "
        "at once, so this call read only as many as it does without exclude. next_offset leads "
        "on",
    )
    older_lines_cut: int = Field(
        description="Lines that were read, not blank, and older than the newest `lines`: with "
        "since or exclude, Docker is asked for up to "
        f"{TAIL_LIMIT} lines at once, and they are cut to `lines` afterwards. Not returned, "
        "not searched. With exclude they are not looked at, so blank ones are counted too"
    )
    looked_back_to: str | None = Field(
        description="The time of the oldest line returned, or looked at by contains or exclude"
    )
    reach_limited: bool = Field(
        description="True if since or contains was asked for, and older lines were not read or "
        "were cut: the answer does not reach back to the time asked for, or does not search "
        "them. With exclude alone, true if fewer lines than asked for were left and Docker may "
        "hold older ones"
    )

    lines_held: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Set when `offset` is past the newest lines read and none is left to show: "
        "how many lines, not blank, were read (with `since`, those since that time), all of "
        "them skipped",
    )
    blank_lines_read: int = Field(
        default=0,
        exclude_if=lambda value: value == 0,
        description="With `lines_held`, how many blank lines were read besides, not counted",
    )

    places: list[int] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Internal, and never in an answer: with contains or exclude, how far from the "
        "newest line read (0) each line returned stood, so that a cut leads on from the right one",
    )
    # Dropped from the answer last, so the size check still counts it: it is a few numbers a line
    # and only with ``contains`` or ``exclude``, so the cut may be a line short, never too long.
    hidden_fields = ("places",)

    def first(self, count: int) -> Self:
        """The newest ``count`` lines: ``next_offset`` leads on from the oldest of them, so that
        every line cut is read again, none skipped."""
        shorter = super().first(count)
        # Without the places (a result made by hand), the lines follow one another.
        every = self.places
        if every is None or len(every) != len(self.lines):
            every = list(range(len(self.lines) - 1, -1, -1))
        ranks = every[-count:] if count > 0 else []
        return shorter.model_copy(
            update={
                "next_offset": self.offset + ranks[0] + 1 if ranks else None,
                "places": ranks if self.places is not None else None,
            }
        )

    def _filtered(self) -> bool:
        """Whether ``contains`` or ``exclude`` chose among the lines read."""
        return self.lines_searched is not None or self.lines_excluded is not None

    def read_on_unsure(self) -> bool:
        # Docker gave the lines asked for and no more is known: the log may end right there. With
        # contains or exclude, older lines may exist and none of them be returned.
        if self.next_offset is None:
            return False
        return self.older_lines_cut == 0 or self._filtered()

    def past_end_note(self, arguments: ToolInput) -> str | None:
        if self.lines_held is None:
            return None
        held = self.lines_held
        since = " since that time" if self.since is not None else ""
        blank = f", not counting {self.blank_lines_read} blank" if self.blank_lines_read else ""
        if self.older_lines_unread:
            # Docker gave every line it was asked for: older ones may exist, unread.
            return (
                f"The {held} lines read{since}{blank} are all newer than offset={self.offset}: "
                "older ones may exist."
            )
        return (
            f"No line is that far back: the log has {held} lines{since}{blank}, "
            f"and offset={self.offset} skips them all."
        )

    def unsure_words(self) -> str:
        if self.lines_searched is not None:
            return "the next page may hold no match"
        if self.lines_excluded is not None:
            return "the next page may show no line"
        # Said so that an empty page is read for what it is: the end, not a fault. It is not
        # said to be likely, since Docker's answer does not say. With ``since``, the end of the
        # part since that time, which is not the log's.
        if self.since is not None:
            return "an empty page means no more lines since that time"
        return "an empty page means the log ended"

    def text(self) -> str:
        if not self._filtered() and self.since is None:
            head = f"{KIND} {self.instance}: the last {len(self.lines)} lines of {self.container}"
        else:
            what = "matching " if self.lines_searched is not None else ""
            head = f"{KIND} {self.instance}: {len(self.lines)} {what}lines of {self.container}"
            if self.lines_searched is not None:
                head += f", of {self.lines_searched} searched"
            if self.offset:
                head += f", after the newest {self.offset}"
            if self.since:
                head += f", since {self.since}"
        if self.offset and not self._filtered() and self.since is None:
            head += f", after the newest {self.offset}"
        if self.truncated:
            head += " (older lines not shown)"
        body = [f"{ln.time or '?'} {ln.stream or '-'}: {ln.text or ''}" for ln in self.lines]
        return "\n".join([head, *self.own_notes(), *body])

    def own_notes(self) -> list[str]:
        said = [f"({self._reach()})"] if self.reach_limited else []
        notes = []
        if self.blank_lines_left_out:
            notes.append(f"{self.blank_lines_left_out} blank lines left out")
        if self.read_back_too_large:
            notes.append(
                f"the last {TAIL_LIMIT} lines are more than MCParr reads at once, so it read "
                "only as many as without `exclude`"
            )
        if self.lines_excluded is not None:
            held = "line that holds" if self.lines_excluded == 1 else "lines that hold"
            looked = "line" if self.lines_looked_at == 1 else "lines"
            notes.append(
                f"{self.lines_excluded} {held} the `exclude` text left out, of the "
                f"{self.lines_looked_at} {looked} looked at"
            )
        if not self.count_reached and (
            self.blank_lines_left_out or self.since or self.lines_excluded is not None
        ):
            notes.append(
                "fewer lines than asked for: "
                + ("older ones were not read" if self.older_lines_unread else "the log has no more")
            )
        if self.next_offset is None and self.lines_asked >= TAIL_LIMIT and self.older_lines_unread:
            notes.append(
                f"MCParr reads at most the last {TAIL_LIMIT} lines, and older ones may exist"
            )
        return [*said, *([f"({'; '.join(notes)})"] if notes else [])]

    def _reach(self) -> str:
        """How far back the answer looked, for a call with since, contains or exclude that did
        not read or look all the way."""
        back = self.looked_back_to or ""
        said = (
            f"looked back to {back[:10]} {back[11:16]} only" if back else "looked back no further"
        )
        if self.older_lines_cut:
            said += f", {self.older_lines_cut} older lines cut"
        elif self.lines_asked >= TAIL_LIMIT:
            return f"{said}, Docker's last {TAIL_LIMIT} lines were read"
        if self.truncated:
            return said  # the sentence of the cut says how to read on
        if self.next_offset is not None:
            return said  # the sentence that says how to read on follows
        if self.lines_wanted < MAX_LINES:
            return f"{said}, raise lines (max {MAX_LINES}) for more"
        return said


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


def _line(
    stream: Stream | None,
    raw: bytes,
    *,
    first: bool = False,
    prepare: Callable[[str], str] | None = None,
) -> LogLine:
    """A line of ``<RFC 3339 time> <text>``, as Docker writes it with timestamps. The first line
    of each stream may go on from a line split before it, and a line cut at ``MAX_LINE_BYTES``
    ends where it was cut: the part of a held value at that edge is masked too, and with values
    held a word the cut is in is not shown, which a form the masker does not read (a Base64
    run, half a character) could still be. A first line that is also cut has both edges, which the
    masker takes one at a time: with values held, it is not shown. ``prepare``, given by the log
    check, is the last step on the text before the masker gets it."""
    cut = len(raw) > MAX_LINE_BYTES
    held = cut and bool(held_values())
    decoded = _decoded(raw)
    if held and not first:
        decoded = _whole_words(decoded, raw[MAX_LINE_BYTES : MAX_LINE_BYTES + 1])
    stamp, _, rest = decoded.partition(" ")
    moment = when(stamp)
    shown = rest if moment is not None else decoded
    if prepare is not None:
        shown = prepare(shown)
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
    """The last ``count`` lines of a log answer, oldest first, each masked (:func:`_line`)."""
    lines: list[LogLine] = []
    for stream, raw, first in raw_lines(content, tty, count):
        check_cancelled()  # a cancelled call frees its thread at the next line
        lines.append(_line(stream, raw, first=first))
    return lines


def raw_lines(content: bytes, tty: bool, count: int) -> list[tuple[Stream | None, bytes, bool]]:
    """The last ``count`` lines of a log answer as they were written, oldest first: the stream
    (None with a TTY), the line's bytes with its time, and whether it is the first of its stream.
    Nothing is masked here, and the work is bounded by the size of ``content``.

    Docker splits a line longer than its 16 KiB buffer (moby daemon/logger/copier.go) into partial
    messages, and writes each on its own, with the line's time and no ``\n``
    (api/server/httputils/write_log_stream.go). In frames, such a frame is joined to the next of
    its stream, less its time, so a value is never cut by Docker where MCParr shows it; the line
    keeps the place of its first part. With a TTY, the rest follows on the same line, past what is
    read of it."""
    if tty:
        raws, firsts = _pieces(content, count)
        return [(None, raw, f) for raw, f in zip(raws, firsts, strict=True)]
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
        (stream, b"".join(line.parts) if isinstance(line, _Partial) else line, f)
        for stream, line, f in kept
    ]


def _shown(line: LogLine) -> str:
    """What a line's text shows: inside its fence, with the fence's escapes undone."""
    return (
        unfenced(line.text).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        if line.text is not None
        else ""
    )


def _blank(line: LogLine) -> bool:
    """Whether a line shows nothing: no text, or only spaces after the fence has removed its
    control and invisible characters. A line that was hidden is ``[REDACTED]``, which is not
    blank; a line of control characters alone is, since it shows nothing either."""
    return _shown(line).strip() == ""


def _searchable(line: LogLine) -> str:
    """The text of ``line`` as an assistant reads it, for a search (see :func:`searchable`)."""
    return searchable(line.text)


def _wanted(read: int, kept: int, lines: int) -> int:
    """How many lines to ask for the second time, when ``kept`` of the ``read`` lines of the first
    answer were not blank and ``lines`` are wanted: as many as the share of blank lines says, a
    quarter more, within :data:`TAIL_LIMIT`."""
    ratio = read / max(kept, 1)
    return min(TAIL_LIMIT, math.ceil(lines * ratio * 1.25))


# What Docker writes as one message at most (moby daemon/logger/copier.go, ``bufSize``): a longer
# line is several, and Docker's ``tail`` counts each.
PARTIAL_BYTES: Final = 16 * 1024


def _messages(content: bytes, tty: bool) -> int:
    """How many log messages an answer holds, which is what Docker's ``tail`` counts: a frame
    each in the multiplexed form; with a TTY, the lines, or as many 16 KiB parts as the answer
    can hold if that is more."""
    if not tty:
        return sum(1 for _ in frames(content))
    lines = content.count(b"\n") + (0 if not content or content.endswith(b"\n") else 1)
    return max(lines, -(-len(content) // PARTIAL_BYTES))


class _MaskedWhenRead(Sequence[LogLine]):
    """The lines of a log answer, each masked the first time it is read and only then: a call with
    ``exclude`` asks Docker for far more lines than it may look at, and masking is its cost."""

    def __init__(self, raws: list[tuple[Stream | None, bytes, bool]]) -> None:
        self._raws = raws
        self._masked: dict[int, LogLine] = {}

    def __len__(self) -> int:
        return len(self._raws)

    @overload
    def __getitem__(self, at: int) -> LogLine: ...
    @overload
    def __getitem__(self, at: slice) -> list[LogLine]: ...
    def __getitem__(self, at: int | slice) -> LogLine | list[LogLine]:
        if isinstance(at, slice):
            return [self[i] for i in range(*at.indices(len(self)))]
        line = self._masked.get(at)
        if line is None:
            check_cancelled()  # a cancelled call frees its thread at the next line
            stream, raw, first = self._raws[at]
            line = self._masked[at] = _line(stream, raw, first=first)
        return line


def _parsed(content: bytes, tty: bool, tail: int, lazy: bool) -> tuple[Sequence[LogLine], int]:
    lines: Sequence[LogLine] = (
        _MaskedWhenRead(raw_lines(content, tty, tail)) if lazy else parse_logs(content, tty, tail)
    )
    return lines, _messages(content, tty)


async def _read_lines(
    client: ServiceClient, name: str, tty: bool, tail: int, since: int | None, lazy: bool
) -> tuple[Sequence[LogLine], int]:
    """The last ``tail`` lines of the log (those since ``since``, if given) and how many messages
    Docker gave for them."""
    query: dict[str, int] = {"tail": tail}
    if since is not None:
        query["since"] = since
    response = await client.send("logs", path={"name": name}, query=query)
    return await masking(POOL, _parsed, response.content, tty, tail, lazy)


def _kept(parsed: Sequence[LogLine]) -> int:
    """How many lines are not blank. Runs in a worker thread: with ``exclude`` the lines are masked
    as they are read."""
    return sum(not _blank(line) for line in parsed)


@dataclass
class _Window:
    """What a call looks at of the lines Docker gave."""

    lines: list[LogLine]  # oldest first
    # Each line's place among the lines looked at that are not blank, from the newest (0): where
    # a cut reads on from.
    ranks: list[int]
    skipped: int  # not blank, newer than the window: the offset
    looked: int  # not blank, from there back to the oldest one looked at
    excluded: int
    blanks: int
    # Older than the window, where it is full: the lines not blank, or with ``exclude`` every line,
    # since they are not read; 0 if none of them is not blank.
    older_cut: int
    looked_back: str | None
    blank_read: int  # all blank lines, where none was left to look at after an offset


def _window(parsed: Sequence[LogLine], offset: int, wanted: int, unwanted: str | None) -> _Window:
    """The newest ``offset`` lines that are not blank are skipped, then the newest ``wanted`` that
    are not blank, and do not hold ``unwanted``, are the window; the blank ones and the excluded
    ones among them, and between them and the oldest, are counted and left out. Runs in a worker
    thread: with ``unwanted`` the lines are masked as they are read."""
    end, skipped = len(parsed), 0
    while skipped < offset and end > 0:
        end -= 1
        skipped += not _blank(parsed[end])
    lines: list[LogLine] = []
    ranks: list[int] = []
    start, looked, excluded, blanks = end, 0, 0, 0
    looked_back: str | None = None
    for at in range(end - 1, -1, -1):
        if len(lines) == wanted:
            break
        start = at
        line = parsed[at]
        if _blank(line):
            blanks += 1
            continue
        looked += 1
        looked_back = line.time
        if unwanted is not None and unwanted in _searchable(line):
            excluded += 1
            continue
        lines.append(line)
        ranks.append(looked - 1)
    lines.reverse()
    ranks.reverse()
    older_cut = 0
    if len(lines) == wanted:
        if unwanted is None:
            older_cut = sum(not _blank(line) for line in parsed[:start])
        elif any(not _blank(parsed[at]) for at in range(start - 1, -1, -1)):
            older_cut = start
    blank_read = sum(_blank(line) for line in parsed) if looked == 0 and offset > 0 else 0
    return _Window(
        lines, ranks, skipped, looked, excluded, blanks, older_cut, looked_back, blank_read
    )


async def logs(context: ToolContext, arguments: LogsInput) -> Logs:
    """The last ``lines`` lines of a container's log that are not blank. Docker's ``tail`` counts
    blank lines, so when the answer to ``tail=lines`` holds some and Docker gave every line asked
    for, one more request asks for as many as the share of blank lines says, within
    :data:`TAIL_LIMIT`: never a third. What is searched for (``contains``) changes nothing that is
    asked.

    With ``exclude``, one request asks for :data:`TAIL_LIMIT` lines, and the lines that hold its
    text are passed over, as blank ones are, until ``lines`` others are left. Both texts are
    looked for in the lines as they are shown, masked and cut. No request depends on either text,
    and which lines come back, and the count of those left out, follow from the shown texts alone,
    so neither can tell what a hidden value is."""
    instance = choose_instance(context, KIND, arguments.instance)
    options = context.options(instance)
    if not isinstance(options, Options) or arguments.container not in options.log_containers:
        raise BadArguments(
            f"{KIND} instance {instance!r}: the logs of {arguments.container!r} may not be read; "
            "its administrator can add it to the instance's log_containers"
        )
    since = None if arguments.since is None else since_seconds(arguments.since, datetime.now(UTC))
    wanted = arguments.lines
    # What is read: the newest ``offset`` lines are skipped and the ``wanted`` before them kept,
    # so Docker is asked for both. Its ``tail`` is the only way back (``since`` and ``until``
    # are applied after it), so no more than TAIL_LIMIT lines are asked for.
    need = arguments.offset + wanted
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
        # With a time, Docker is asked for as many lines as it may be at once, and they are cut to
        # ``lines`` afterwards: its ``tail`` comes before its ``since``, so a short ``tail`` would
        # stop short of the time, and the cut is counted. With ``exclude`` too: how many lines it
        # passes over is not known before they are read.
        excluding = arguments.exclude is not None
        deep = excluding or since is not None
        asked = TAIL_LIMIT if deep else min(need, TAIL_LIMIT)
        too_large = False
        try:
            parsed, messages = await _read_lines(
                client, arguments.container, tty, asked, since, excluding
            )
        except ResponseTooLarge:
            # Long lines: what can be read without ``exclude`` is read with it too.
            if not excluding or since is not None or need >= TAIL_LIMIT:
                raise
            asked, too_large = need, True
            parsed, messages = await _read_lines(
                client, arguments.container, tty, asked, since, excluding
            )
        # Where the most was asked for, there is no second request, and no line need be read for it.
        if asked < TAIL_LIMIT and messages >= asked:
            kept = await masking(POOL, _kept, parsed)
            again = _wanted(len(parsed), kept, need)
            if kept < need and again > asked:
                asked = again
                parsed, messages = await _read_lines(
                    client, arguments.container, tty, asked, since, excluding
                )
    finally:
        await client.aclose()
    unwanted = None if arguments.exclude is None else arguments.exclude.casefold()
    window = await masking(POOL, _window, parsed, arguments.offset, wanted, unwanted)
    shown_lines, ranks = window.lines, window.ranks
    read, looked, older_cut = len(shown_lines), window.looked, window.older_cut
    excluded, looked_back = window.excluded, window.looked_back
    searching = arguments.contains is not None
    filtering = searching or excluding
    if arguments.contains is not None:
        needle = arguments.contains.casefold()
        matching = [
            (r, ln) for r, ln in zip(ranks, shown_lines, strict=True) if needle in _searchable(ln)
        ]
        ranks, shown_lines = [r for r, _ in matching], [ln for _, ln in matching]
    unread = messages >= asked
    # Older lines that Docker can be asked for: some are in the answer before the window, or the
    # answer ran out at what was asked for, which is under what may be.
    # With ``exclude`` a window that is not full still leads on from what was looked at.
    more = (read >= wanted or (excluding and looked > 0)) and (
        older_cut > 0 or (unread and asked < TAIL_LIMIT)
    )
    result = Logs(
        instance=instance,
        container=arguments.container,
        lines=shown_lines,
        truncated=False,
        offset=arguments.offset,
        lines_wanted=wanted,
        next_offset=arguments.offset + looked if more else None,
        places=ranks if filtering else None,
        lines_held=window.skipped if looked == 0 and arguments.offset > 0 else None,
        blank_lines_read=window.blank_read,
        blank_lines_left_out=window.blanks,
        lines_read=len(parsed),
        count_reached=read >= wanted,
        older_lines_unread=unread,
        lines_asked=asked,
        since=None
        if since is None
        else datetime.fromtimestamp(since, tz=UTC).isoformat().replace("+00:00", "Z"),
        lines_searched=read if searching else None,
        lines_looked_at=looked if excluding else None,
        lines_excluded=excluded if excluding else None,
        read_back_too_large=too_large,
        older_lines_cut=older_cut,
        looked_back_to=looked_back,
        reach_limited=((since is not None or searching) and (unread or older_cut > 0))
        or (excluding and read < wanted and unread),
    )
    return result


TOOLS: Final = (
    ToolSpec(
        name="docker_containers",
        title="Docker containers",
        description="Every container, running or not, through a filtering socket proxy: each "
        "one's name, image, state, Docker's status summary, health, creation time, Compose project "
        "and service, and ports. The restart count needs a request for each container: "
        "docker_container has it. Never its environment, command or other labels.",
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
        "Blank lines are left out and counted, and older lines take their place. since (a "
        "duration or a time) keeps lines from then on; contains searches the lines read, as "
        "they are shown, so a hidden value can't be found, and exclude leaves out the lines that "
        "hold a text, compared the same way, reads further back in their place and counts them. "
        "Only for a container its "
        "administrator listed in the instance's log_containers.",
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
    roster=roster,
    roster_requests=("containers",),
    roster_tool="docker_containers",
    probe_requests=("version",),
    tools=TOOLS,
    needs=(ToolNeed("docker_logs", "log_containers", _has_log_containers),),
    choices={"log_containers": ChoiceList("docker_containers", "containers", container_choices)},
)
