"""``docker_restart_container``: restart one container the owner listed.

The change is ``POST /containers/{name}/restart`` with no query and no body, and nothing else.
Confirmed in the Engine's source (https://github.com/moby/moby, tag ``docker-v29.10.2``,
Apache-2.0, under ``daemon/``):

- ``server/router/container/container_routes.go``, ``postContainersRestart``: it reads ``t`` and
  ``signal`` from the query only where they are there, so without them the container's own stop
  timeout and stop signal hold. It answers 204 after the container was stopped and started again.
- ``container.go``, ``GetContainer``: a full id, then an exact name, then the start of an id that
  only one container has. So a name is checked against the name the inspection gives.
- ``restart.go``: the stop and the start go on if the caller goes away, and each call restarts
  again, so a request is never sent twice.
- ``start.go`` and ``errors.go``: a start that fails, after the container was stopped, answers
  400 or 500, and removes a container that has ``AutoRemove`` with its anonymous volumes. So an
  auto-remove container is refused, and after an error the answer says what was read back.
- ``start.go``: a manual start sets ``RestartCount`` to 0, so ``State.StartedAt`` of the same
  ``Id``, not the count, shows that it was restarted.
- ``oci_linux.go``: a container with ``network_mode: container:x`` joins the network of ``x`` at
  its own start. The daemon restarts no other container with it.

What MCParr refuses is in :func:`plan`. The database check reads the image's name alone, since
the Engine has no field that says what a container is. It is a guess, not a proof.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from enum import Enum
from functools import partial
from typing import Annotated, Any, Final

import anyio
from pydantic import Field

from mcparr.config import proxy_hosts
from mcparr.kinds import emby, jellyfin, mediabrowser, plex
from mcparr.kinds.common import InstanceName, get_json
from mcparr.kinds.docker import NAME_PATTERN
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import BodyKind
from mcparr.tools.registry import ToolError, ToolInput
from mcparr.writes.classes import ActionClass, Confirmer, PersonReason
from mcparr.writes.own_container import OwnContainer, read_own_container
from mcparr.writes.spec import (
    PLAYING_BEGINS,
    ActionSpec,
    ApplyContext,
    ApplyResult,
    Change,
    ExpectedRequest,
    MediaServer,
    Outcome,
    OwnerSetting,
    Plan,
    PlanContext,
    PlanRefused,
    Target,
)
from mcparr.writes.wclient import WriteRefused, WriteUnknown
from mcparr.writes.wrules import WriteRule

KIND: Final = "docker"

RESTART: Final = WriteRule(
    name="docker_restart_container",
    method="POST",
    path="/containers/{name:container}/restart",
    body=BodyKind.NONE,
)

# The wait for the answer: the container's stop timeout and a margin for the kill and the start,
# never longer than the cap. Where the container sets no timeout the Engine's own holds (10 s on
# Linux unless the daemon is set otherwise), and 30 s is assumed.
ASSUMED_STOP_SECONDS: Final = 30
MARGIN_SECONDS: Final = 30
MAX_WAIT_SECONDS: Final = 180
# The looks at the container after an answer that did not say the restart was done.
LOOKS: Final = 5
LOOK_SECONDS: Final = 3.0
# The wait for the media server a container is tied to.
MEDIA_SECONDS: Final = 10.0
_COUNTS: Final[Mapping[str, Callable[[ServiceClient], Awaitable[int]]]] = {
    "plex": plex.playing_count,
    "jellyfin": partial(mediabrowser.playing_count, jellyfin.DIALECT),
    "emby": partial(mediabrowser.playing_count, emby.DIALECT),
}
_STARTS_LATER: Final = (
    "Nothing was playing on its media server when MCParr looked. A stream that starts before "
    "the restart is cut off."
)

_ID: Final = re.compile(r"[0-9a-f]{64}")
# Docker reads these as an id before it would look for a name that another container has.
_ID_SHAPED: Final = re.compile(r"[0-9A-Fa-f]{12}|[0-9A-Fa-f]{64}")
# The last part of an image's name, split at - _ and . : a part that starts with one of these.
_DATABASES: Final = (
    "elasticsearch",
    "influxdb",
    "mariadb",
    "mongo",
    "mysql",
    "percona",
    "pgvecto",
    "pgvector",
    "postgis",
    "postgres",
    "redis",
    "timescaledb",
    "valkey",
)
# Folders that hold a Docker socket in the usual installations.
_SOCKET_FOLDERS: Final = re.compile(
    r"/|/var|(/var)?/run(/(docker|podman|containerd|user(/[0-9]+(/(docker|podman))?)?))?"
    r"|.*/\.docker(/(run|desktop))?"
)
_SOCKET_NAMES: Final = re.compile(r"(docker|podman|containerd)[^/]*\.sock[^/]*")
# The named pipe of a Windows engine, with either slash.
_SOCKET_PIPE: Final = re.compile(r"//[.?]/pipe/(docker|podman|containerd)[^/]*", re.IGNORECASE)


class RestartInput(ToolInput):
    instance: InstanceName | None = Field(
        default=None,
        description="The Docker instance to use; may be left out when there is one",
    )
    container: Annotated[str, Field(pattern=NAME_PATTERN, max_length=128)] = Field(
        description="The container's name, as docker_containers gives it. An id is not taken"
    )
    dry_run: bool = Field(default=False, description="true to preview alone, without a code")
    confirm_token: Annotated[
        str | None,
        Field(
            pattern=r"^[A-Za-z0-9_-]{1,128}$",
            max_length=128,
            description="The code from the preview of this same change. Leave it out to preview",
        ),
    ] = None


def _instance(context: PlanContext, wanted: str | None) -> str:
    names = context.instances(KIND)
    if wanted is None and len(names) == 1:
        return names[0]
    if wanted is not None and wanted in names:
        return wanted
    raise PlanRefused(
        "no_instance",
        "There is no enabled Docker instance of that name, or there is more than one and none "
        "was named.",
    )


def _unexpected() -> PlanRefused:
    return PlanRefused("unexpected_answer", "Docker's answer was not what MCParr expects.")


def _mapping(value: object) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise _unexpected()
    return value


def _moment(value: object) -> datetime | None:
    """A time Docker gives, with its zone; None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    return found if found.tzinfo is not None else None


def _is_database(image: str) -> bool:
    repository = image.partition("@")[0]
    last = repository.rsplit("/", 1)[-1].partition(":")[0].casefold()
    return any(part.startswith(_DATABASES) for part in re.split(r"[-_.]", last))


def _holds_socket(mounts: object) -> bool:
    if mounts is None:
        return False
    if not isinstance(mounts, list):
        raise _unexpected()
    for mount in mounts:
        found = _mapping(mount)
        for key in ("Source", "Destination"):
            path = found.get(key)
            if not isinstance(path, str) or not path:
                continue
            if _SOCKET_PIPE.fullmatch(path.replace("\\", "/")):
                return True
            path = "/" + posixpath.normpath(path).lstrip("/")
            if _SOCKET_FOLDERS.fullmatch(path) or _SOCKET_NAMES.fullmatch(posixpath.basename(path)):
                return True
    return False


def _publishes(found: Mapping[str, Any], port: int) -> bool:
    """Whether the container publishes ``port`` on its host."""
    settings = found.get("NetworkSettings")
    ports = settings.get("Ports") if isinstance(settings, dict) else None
    if ports is None:
        return False
    for bindings in _mapping(ports).values():
        if bindings is None:
            continue
        if not isinstance(bindings, list):
            raise _unexpected()
        if any(_mapping(one).get("HostPort") == str(port) for one in bindings):
            return True
    return False


def _names_of(name: str, found: Mapping[str, Any]) -> set[str]:
    """Every name and address the container answers to on its networks, casefolded."""
    names: list[object] = [name]
    config = _mapping(found.get("Config"))
    names.append(config.get("Hostname"))
    labels = config.get("Labels")
    if isinstance(labels, dict):
        names.append(labels.get("com.docker.compose.service"))
    settings = found.get("NetworkSettings")
    networks = settings.get("Networks") if isinstance(settings, dict) else None
    for network in networks.values() if isinstance(networks, dict) else ():
        entry = _mapping(network)
        for key in ("Aliases", "DNSNames"):
            listed = entry.get(key)
            names.extend(listed if isinstance(listed, list) else ())
        names.extend(entry.get(key) for key in ("IPAddress", "GlobalIPv6Address"))
    return {value.casefold() for value in names if isinstance(value, str) and value}


class _Row:
    """One container of the list: its id, names, state and network mode."""

    def __init__(self, item: object) -> None:
        found = _mapping(item)
        ident, names, state = found.get("Id"), found.get("Names"), found.get("State")
        if not isinstance(ident, str) or not isinstance(names, list) or not isinstance(state, str):
            raise _unexpected()
        mode = _mapping(found.get("HostConfig")).get("NetworkMode", "")
        if not isinstance(mode, str):
            raise _unexpected()
        self.ident = ident
        self.names = {n.removeprefix("/") for n in names if isinstance(n, str)}
        self.state = state
        self.mode = mode


def _network_owner(mode: str) -> str | None:
    """What ``mode`` names where it is another container's network."""
    kind, colon, named = mode.partition(":")
    return named if colon and kind == "container" else None


def _refers(named: str, ident: str, names: set[str]) -> bool:
    return named in names or (len(named) >= 12 and ident.startswith(named))


def _check_networks(ident: str, name: str, mode: str, rows: list[_Row], own: OwnContainer) -> None:
    for row in rows:
        owner = _network_owner(row.mode)
        if row.ident != ident and owner is not None and _refers(owner, ident, {name}):
            raise PlanRefused(
                "network_used",
                "Other containers use this container's network. Docker would not restart them, "
                "and they would lose their network.",
            )
    # Follow the shared networks to the container that has one of its own. A chain longer than
    # the list goes in a circle.
    owner = _network_owner(mode)
    for _ in range(len(rows) + 1):
        if owner is None:
            return
        # MCParr may share this network itself, and then this container may be MCParr's own.
        if any(_refers(owner, mine, set()) for mine in own.ids):
            raise _shares_own_network()
        found = next(
            (
                row
                for row in rows
                if _refers(owner, row.ident, row.names) and row.state == "running"
            ),
            None,
        )
        if found is None:
            break
        if own.may_be(found.ident):
            raise _shares_own_network()
        owner = _network_owner(found.mode)
    raise PlanRefused(
        "network_owner",
        "This container uses another container's network, and MCParr cannot follow it to a "
        "running one: it may stop and not start again.",
    )


def _shares_own_network() -> PlanRefused:
    return PlanRefused("own_container", "This container may be the one MCParr itself runs in.")


def _check_links(links: object, rows: list[_Row]) -> None:
    """A legacy link to a container that is not running makes the start fail, after the stop."""
    if links is None:
        return
    if not isinstance(links, list):
        raise _unexpected()
    for link in links:
        if not isinstance(link, str):
            raise _unexpected()
        source = link.partition(":")[0].removeprefix("/")
        if not any(source in row.names and row.state == "running" for row in rows):
            raise PlanRefused(
                "link_stopped",
                "This container links to one that is not running: it would stop and not start "
                "again.",
            )


async def _inspect(client: ServiceClient, name: str) -> Mapping[str, Any]:
    return _mapping(await get_json(client, "inspect", path={"name": name}))


def _cannot_tell() -> PlanRefused:
    return PlanRefused(
        "media_unknown",
        "MCParr can't tell whether anything is playing on the media server tied to this "
        "container, so it does not restart it. Check that instance in MCParr.",
    )


def _playing(count: int) -> PlanRefused:
    streams, them = ("stream", "it") if count == 1 else ("streams", "them")
    return PlanRefused(
        "media_playing",
        f"{PLAYING_BEGINS}{count} {streams} (paused ones count). Restarting would cut {them} "
        "off. Try again when nothing is playing.",
        passing=True,
    )


async def _check_idle(context: PlanContext, name: str) -> None:
    """Refuse unless the media server the tied container ``name`` belongs to says for certain
    that nothing plays."""
    count = None
    server = MediaServer()
    try:
        server = context.media_server(name)
        if server.kind is not None and server.client is not None:
            with anyio.move_on_after(MEDIA_SECONDS):
                count = await _COUNTS[server.kind](server.client)
    except Exception:  # noqa: BLE001 - whatever went wrong, MCParr cannot tell
        raise _cannot_tell() from None
    if server.kind is None:
        raise PlanRefused(
            "media_missing",
            "This container is tied to a media server instance that MCParr does not have. "
            "Change the tie under Settings, Changes.",
        )
    if server.client is None:
        raise PlanRefused(
            "media_disabled",
            "This container is tied to a media server instance that is disabled, so MCParr "
            "can't tell whether anything is playing. Enable the instance, or change the tie "
            "under Settings, Changes.",
        )
    if count is None:
        raise _cannot_tell()
    if count:
        raise _playing(count)


async def plan(context: PlanContext, arguments: RestartInput) -> Plan:
    """What a restart would do, or why MCParr will not. In order: the owner's lists and MCParr's
    own id, before anything is read; then the container as Docker shows it; then, for a
    container tied to a media server, what that server plays."""
    instance = _instance(context, arguments.instance)
    name = arguments.container
    restarts = context.restarts(instance)
    if restarts.faults:
        # Nothing was read, so MCParr cannot say what the owner lists.
        place, bad = restarts.faults[0]
        raise PlanRefused(
            "restarts_unread",
            f"MCParr cannot read {place}, so it restarts nothing there. Its owner can see why "
            "under Settings, Changes, or in config.yaml.",
            names=() if bad is None else (bad,),
        )
    if name.casefold() in {one.casefold() for one in restarts.essential}:
        raise PlanRefused(
            "essential",
            "The owner lists this container under Never restart "
            "(Settings, Changes, or writes.docker in config.yaml).",
        )
    if name not in restarts.restartable:
        raise PlanRefused(
            "not_restartable",
            "The owner has not listed this container as one that may be restarted "
            "(Settings, Changes, or writes.docker in config.yaml).",
            # The owner's own list, so that the assistant can name one of them.
            names=tuple(
                sorted(
                    one
                    for one in restarts.restartable
                    if one.casefold() not in {other.casefold() for other in restarts.essential}
                )
            ),
        )
    if _ID_SHAPED.fullmatch(name) or name.casefold() == "all":
        raise PlanRefused(
            "id_shaped",
            "MCParr does not restart by this name: Docker could read it as an id or as more "
            "than one container.",
        )
    own = read_own_container()
    if own.unknown:
        raise PlanRefused(
            "own_container_unknown",
            "MCParr runs in a container and cannot tell which one, so it restarts none.",
        )
    client = context.client(instance)
    try:
        try:
            found = await _inspect(client, name)
        except ServiceError as error:
            if error.status != 404:
                raise
            raise PlanRefused("not_found", "Docker has no container of this name.") from None
        listed = await get_json(client, "containers")
        address = f"[{client.host}]" if ":" in client.host else client.host
        url_hosts = proxy_hosts(f"http://{address}")
        url_port = client.port
    finally:
        await client.aclose()
    if not isinstance(listed, list):
        raise _unexpected()
    rows = [_Row(item) for item in listed]

    ident, state = found.get("Id"), _mapping(found.get("State"))
    host, config = _mapping(found.get("HostConfig")), _mapping(found.get("Config"))
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise _unexpected()
    if found.get("Name") != f"/{name}":
        raise PlanRefused(
            "name_mismatch",
            "Docker answered with a container of another name: it read this name as the start "
            "of an id.",
        )
    auto_remove = host.get("AutoRemove")
    if type(auto_remove) is not bool:
        raise _unexpected()
    if auto_remove:
        raise PlanRefused(
            "auto_remove",
            "Docker removes this container and its anonymous volumes if it fails to start.",
        )
    if own.may_be(ident):
        raise PlanRefused("own_container", "This is the container MCParr itself runs in.")
    if _holds_socket(found.get("Mounts")):
        raise PlanRefused(
            "docker_socket",
            "This container mounts the Docker socket or a folder that holds it, as a socket "
            "proxy does.",
        )
    if url_hosts & _names_of(name, found):
        raise PlanRefused(
            "own_proxy",
            "This container answers to the host of this instance's own address: it is the "
            "proxy MCParr talks to.",
        )
    if _publishes(found, url_port):
        raise PlanRefused(
            "own_proxy",
            "This container publishes the port of this instance's own address: it may be the "
            "proxy MCParr talks to.",
        )
    image = config.get("Image")
    if (
        not isinstance(image, str)
        or not image
        or image.startswith("sha256:")
        or _ID_SHAPED.fullmatch(image)
    ):
        raise PlanRefused(
            "image_unknown",
            "Docker names no image for this container, so MCParr cannot tell whether it is a "
            "database.",
        )
    if _is_database(image):
        raise PlanRefused("database", "This container's image is a known database.")
    mode = host.get("NetworkMode", "")
    if not isinstance(mode, str):
        raise _unexpected()
    _check_networks(ident, name, mode, rows, own)
    _check_links(host.get("Links"), rows)
    running, paused, restarting = (state.get(k) for k in ("Running", "Paused", "Restarting"))
    if type(running) is not bool or type(paused) is not bool or type(restarting) is not bool:
        raise _unexpected()
    if paused or restarting:
        raise PlanRefused("busy", "This container is paused or restarting now.")
    if not running or state.get("Status") != "running":
        raise PlanRefused("not_running", "This container is not running now.")
    started = state.get("StartedAt")
    if _moment(started) is None:
        raise _unexpected()
    stop = config.get("StopTimeout")
    if stop is not None and type(stop) is not int:
        raise _unexpected()
    tied = name in restarts.media
    if tied:
        await _check_idle(context, name)
    return Plan(
        target=Target(identity=f"container:{name}", title=name),
        changes=(Change("restarted", False, True),),
        facts={"name": name, "id": ident, "started": started, "stop": stop},
        person_reasons=(
            frozenset()
            if name in restarts.safe_to_bounce
            else frozenset({PersonReason.NOT_SAFE_TO_RESTART})
        ),
        before_send=(_STARTS_LATER,) if tied else (),
    )


def _planned(plan: Plan) -> tuple[str, str, datetime, int | None]:
    """The name, id, start and stop timeout a plan holds."""
    name, ident = plan.facts.get("name"), plan.facts.get("id")
    started, stop = _moment(plan.facts.get("started")), plan.facts.get("stop")
    if (
        not isinstance(name, str)
        or not isinstance(ident, str)
        or started is None
        or (stop is not None and type(stop) is not int)
        or plan.changes != (Change("restarted", False, True),)
        or plan.target.identity != f"container:{name}"
    ):
        raise ValueError("this plan holds no restart to send")
    return name, ident, started, stop


def _wait(stop: int | None) -> float:
    """Seconds to wait for Docker's answer. A negative stop timeout waits for ever."""
    if stop is None:
        stop = ASSUMED_STOP_SECONDS
    if stop < 0:
        return MAX_WAIT_SECONDS
    return min(stop + MARGIN_SECONDS, MAX_WAIT_SECONDS)


def expected_request(plan: Plan) -> ExpectedRequest:
    """The one request ``plan`` may send."""
    name, _, _, stop = _planned(plan)
    return ExpectedRequest(rule=RESTART.name, path={"name": name}, wait=_wait(stop))


def meaning(plan: Plan) -> str:
    said = (
        "The container is stopped and started again. Work running in the app is lost, and at "
        "startup the app may contact trackers or indexers or scan its library."
    )
    _, _, _, stop = _planned(plan)
    if stop is not None and (stop < 0 or stop + MARGIN_SECONDS > MAX_WAIT_SECONDS):
        said += " It may take longer to stop than MCParr waits, and MCParr then cannot tell."
    return said


def phrase(plan: Plan) -> str:
    return "Restart"


_UNREAD: Final = "MCParr could not read the container back."
_GONE: Final = "There is no container of this name now. Look in Docker."
_ANOTHER: Final = "The container of this name is now another one than the one previewed."
_STOPPED: Final = "The container is not running now. Look in Docker and start it there if needed."
_LOOPING: Final = "The container is restarting over and over now: it looks like a crash loop."
_SAME_START: Final = "Read back: the container still runs from the same start as before."
_AGAIN: Final = "It has been started again by its restart policy since, so it may have crashed."
_NO_COUNT: Final = (
    "Docker gives no restart count, so MCParr cannot tell whether its restart policy started it."
)
_UNHEALTHY: Final = "Its health check says unhealthy now. MCParr does not judge that."
_STARTING: Final = "Its health check says it is still starting. MCParr does not judge that."
# A start that fails answers 400 or 409 after the container was stopped.
UNKNOWN_STATUSES: Final = frozenset({400, 409})
_PROXY_RULES: Final = "A socket proxy answers so when its rules do not pass the restart: see "
_PROXY_NOTE: Final = _PROXY_RULES + "docs/restart-proxy.md."


class _Answer(Enum):
    """How the send of the restart ended."""

    DONE = "done"
    # No answer, or one that says nothing of the daemon: the request may not have arrived.
    LOST = "lost"
    # An error with which Docker may say that the stop or the start failed.
    ERROR = "error"


def _judged(
    found: Mapping[str, Any], ident: str, started: datetime, answer: _Answer
) -> ApplyResult:
    """What an inspection says of the restart of the container ``ident`` that had started at
    ``started``. After a lost answer a newer start shows that the restart was made only with a
    restart count of 0: a restart asked of Docker sets it to 0, and above 0 the restart policy
    started the container, whether or not the request arrived. After an error it never does."""
    if found.get("Id") != ident:
        return ApplyResult(Outcome.UNKNOWN, notes=(_ANOTHER,))
    state = found.get("State")
    state = state if isinstance(state, dict) else {}
    now = _moment(state.get("StartedAt"))
    running, restarting = state.get("Running"), state.get("Restarting")
    if now is None or type(running) is not bool:
        return ApplyResult(Outcome.UNKNOWN, notes=(_UNREAD,))
    up = running and restarting is not True and state.get("Status") == "running"
    newer = now > started
    notes: list[str] = []
    if restarting is True:
        notes.append(_LOOPING)
    elif not up:
        notes.append(_STOPPED)
    if not newer:
        if up:
            notes.append(_SAME_START)
        not_yet = (Change("restarted", True, False),)
        return ApplyResult(Outcome.UNKNOWN, not_yet, notes=tuple(notes))
    count = found.get("RestartCount")
    seen = (Change("restarted", True, True),)
    down = () if up else (Change("running", True, False),)
    zero = type(count) is int and count == 0
    if answer is _Answer.ERROR or (answer is _Answer.LOST and not zero):
        if type(count) is int and count > 0:
            notes.append(_AGAIN)
        elif answer is _Answer.LOST:
            notes.append(_NO_COUNT)
        return ApplyResult(Outcome.UNKNOWN, seen + down, notes=tuple(notes))
    if not up:
        return ApplyResult(Outcome.DRIFT, down, proven=True, notes=tuple(notes))
    if type(count) is int and count > 0:
        notes.append(_AGAIN)
    health = state.get("Health")
    status = health.get("Status") if isinstance(health, dict) else None
    if status == "unhealthy":
        notes.append(_UNHEALTHY)
    elif status == "starting":
        notes.append(_STARTING)
    return ApplyResult(Outcome.APPLIED, seen, proven=True, notes=tuple(notes))


async def _look(
    client: ServiceClient, name: str, ident: str, started: datetime, answer: _Answer
) -> ApplyResult:
    try:
        return _judged(await _inspect(client, name), ident, started, answer)
    except ServiceError as error:
        note = _GONE if error.status == 404 else _UNREAD
    except (ToolError, PlanRefused):
        note = _UNREAD
    return ApplyResult(Outcome.UNKNOWN, notes=(note,))


async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
    """Send the request of :func:`expected_request` once, then read the container.

    After a lost answer the container is read up to :data:`LOOKS` times, :data:`LOOK_SECONDS`
    apart, until it shows a newer start with a restart count of 0: a restart takes a while, and
    these are reads of the one container, bounded in number. After an error that does not say what
    Docker did (``unknown_statuses``), or a 500, with which Docker says that the stop or the start
    failed and which a proxy's 500 can't be told from, it is read once, and nothing it shows
    proves that this call did it. Any other refusal passes through."""
    name, ident, started, _ = _planned(plan)
    request = expected_request(plan)
    # One instance: the one that was previewed.
    (instance,) = context.instances(KIND)
    answer = _Answer.DONE
    try:
        await context.writer(instance).send(request.rule, path=request.path)
    except WriteRefused as error:
        if error.status not in UNKNOWN_STATUSES:
            raise
        answer = _Answer.ERROR
    except WriteUnknown as error:
        answer = _Answer.ERROR if error.status == 500 else _Answer.LOST
    client = context.client(instance)
    try:
        result = await _look(client, name, ident, started, answer)
        for _ in range(LOOKS - 1 if answer is _Answer.LOST else 0):
            if result.proven:
                break
            await anyio.sleep(LOOK_SECONDS)
            result = await _look(client, name, ident, started, answer)
    finally:
        await client.aclose()
    unread = result.outcome is Outcome.UNKNOWN and result.notes == (_UNREAD,)
    if answer is _Answer.DONE and unread:
        return ApplyResult(Outcome.APPLIED_UNVERIFIED)
    return result


RESTART_CONTAINER: Final = ActionSpec(
    name="docker_restart_container",
    title="Restart a container",
    description=(
        "Restarts one running container that the owner listed as restartable. Work running in "
        "the app is lost, and at startup it may contact trackers or indexers or scan its "
        "library. MCParr refuses some containers, such as itself, its proxy and known "
        "databases, and says why. It also refuses while the media server the owner tied to the "
        "container plays something, or cannot be read."
    ),
    service=KIND,
    cls=ActionClass.LOCAL,
    effects=frozenset(),
    input_model=RestartInput,
    plan=plan,
    apply=apply,
    expected=expected_request,
    meaning=meaning,
    phrase=phrase,
    own_words=True,
    plan_reads=("inspect", "containers"),
    media_reads={"plex": ("sessions",), "jellyfin": ("sessions",), "emby": ("sessions",)},
    owner_settings=frozenset({OwnerSetting.RESTARTS}),
    write_rules=(RESTART,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=False,
    unknown_statuses=UNKNOWN_STATUSES,
    refusal_notes={403: _PROXY_NOTE, 405: _PROXY_NOTE},
    plan_reasons=frozenset({PersonReason.NOT_SAFE_TO_RESTART}),
)
