"""``stack_timeline``: what happened in the stack since a time, from the apps that date it.

It answers "what has changed since yesterday?" for the parts of the stack that already keep a date,
and says plainly which parts it did not read. It stores nothing: what needs an earlier state to
compare against (a version that changed, a warning that is new or gone, an instance that stopped
answering) is not here, and ``not_compared`` says so.

What it reads, each through the kind's own reader and its own R1 rules, one request a page:

- Docker: the list of containers (one request) and, for the few whose "Up 3 hours" or "Exited ...
  ago" says they started or stopped inside the window, the container's own detail (at most
  :data:`MAX_INSPECTED`, four at once), which gives the exact times. A container whose detail was
  not read keeps the approximate time of Docker's text, marked as such. Docker's wording is
  ``units.HumanDuration`` of go-units (``duration.go``) and ``State.String`` of moby
  (``daemon/container/state.go``), read 2026-12-25.
- Sonarr, Radarr and Lidarr: their history from newest back to the start of the window, at most
  :data:`MAX_PAGES` pages of :data:`PAGE`.
- SABnzbd: its newest :data:`PAGE` finished jobs.

Left out on purpose (see ``NOT_ASKED``): Bazarr and Prowlarr, whose history cannot be cut at a
time; NZBGet, whose history is read whole; Tdarr, whose failed list reads job reports; Kometa,
Recyclarr and qbit_manage, whose last run is searched in up to 32 MiB of logs; Uptime Kuma and
Nginx Proxy Manager, which give no date; and every list that is long or has no filter by time.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, Literal, Self

import anyio
from pydantic import Field

from mcparr.config import Tools
from mcparr.kinds import docker, lidarr, radarr, sabnzbd, sonarr
from mcparr.kinds.common import InstanceName, unfenced
from mcparr.kinds.servarr import moment
from mcparr.outbound.client import ServiceError
from mcparr.safety.masker import mask_text
from mcparr.safety.redact import REDACTED
from mcparr.safety.shown import reading_as
from mcparr.tools.registry import (
    BadArguments,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnknownInstance,
)
from mcparr.tools.stack import StackSources
from mcparr.words import counted

_log = logging.getLogger("mcparr.tools.timeline")

# One source may take this long, and Docker's detail requests the last part of it.
SOURCE_SECONDS: Final = 6.0
INSPECT_SECONDS: Final = 3.0
INSPECT_AT_ONCE: Final = 4
MAX_INSPECTED: Final = 10
# A history is read at most this many pages of this many events, then said to hold at least that.
PAGE: Final = 100
MAX_PAGES: Final = 2
MAX_CONTAINERS: Final = 500
MAX_MEMBERS: Final = 10
MAX_REASONS: Final = 3
TEXT_REASONS: Final = 2
MAX_CODES: Final = 3
MAX_NOW: Final = 10
MAX_DAYS: Final = 14
DEFAULT_LIMIT: Final = 25
MAX_LIMIT: Final = 100

NOT_COMPARED: Final = (
    "App versions, new or cleared warnings and instances that stopped answering are not compared: "
    "MCParr keeps nothing between calls yet."
)
APPROXIMATE_NOTE: Final = (
    "A time marked about comes from Docker's rounded text ('Up 3 hours'), not from the container's "
    "own start or stop time."
)

READS: Final = (
    ("docker", ("containers", "inspect")),
    ("sonarr", ("history",)),
    ("radarr", ("history",)),
    ("lidarr", ("history",)),
    ("sabnzbd", ("history",)),
)
ASKED_KINDS: Final = tuple(kind for kind, _ in READS)

# The tools whose reads this one makes, so that a tool switched off in the settings is not read here
# either: the tool that gives the list, and for Docker the one that gives the exact times.
LIST_TOOL: Final = {
    "docker": "docker_containers",
    "sonarr": "sonarr_history",
    "radarr": "radarr_history",
    "lidarr": "lidarr_history",
    "sabnzbd": "sabnzbd_history",
}

type Why = Literal[
    "no_date",
    "no_since_filter",
    "reads_too_much",
    "not_read",
]
NOT_ASKED: Final[Mapping[str, Why]] = {
    "kuma": "no_date",
    "npm": "no_date",
    "bazarr": "no_since_filter",
    "prowlarr": "no_since_filter",
    "tautulli": "no_since_filter",
    "nzbget": "reads_too_much",
    "tdarr": "reads_too_much",
    "kometa": "reads_too_much",
    "recyclarr": "reads_too_much",
    "qbitmanage": "reads_too_much",
    "qbittorrent": "reads_too_much",
}

type What = Literal[
    "download_failed",
    "download_ignored",
    "import_incomplete",
    "container_stopped",
    "container_restarting",
    "container_created",
    "container_restarted",
    "file_deleted",
    "grabbed",
    "imported",
    "downloaded",
    "file_renamed",
    "retagged",
    "other",
]
type Tier = Literal["trouble", "changed", "routine"]

TIERS: Final[Mapping[str, Tier]] = {
    "download_failed": "trouble",
    "download_ignored": "trouble",
    "import_incomplete": "trouble",
    "container_stopped": "trouble",
    "container_restarting": "trouble",
    "container_created": "changed",
    "container_restarted": "changed",
    "file_deleted": "changed",
    "grabbed": "routine",
    "imported": "routine",
    "downloaded": "routine",
    "file_renamed": "routine",
    "retagged": "routine",
    "other": "routine",
}
NO_REASON: Final = "no reason given"
_REASONED: Final = frozenset({"download_failed", "download_ignored", "import_incomplete"})
_TIER_RANK: Final = {"trouble": 0, "changed": 1, "routine": 2}

_SINCE: Final = f"^(?:{docker._DURATION_PATTERN}|{docker._TIME_PATTERN})$"


class TimelineInput(ToolInput):
    narrows = ("kind", "instance")
    pages_by = "offset"

    since: str = Field(
        default="24h",
        max_length=40,
        pattern=_SINCE,
        description="How far back to look: a duration back from now (90s, 30m, 2h, 1d, 1h30m; at "
        f"most {MAX_DAYS} days) or a time with its zone (2026-12-24T06:00:00Z)",
    )
    kind: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9]{1,32}$",
        max_length=32,
        description="Only the instances of this kind, such as docker or sonarr",
    )
    instance: InstanceName | None = Field(
        default=None, description="Only this instance, by its name"
    )
    limit: Annotated[
        int,
        Field(ge=1, le=MAX_LIMIT, description=f"Most groups to return (1 to {MAX_LIMIT})"),
    ] = DEFAULT_LIMIT
    offset: Annotated[
        int,
        Field(
            ge=0,
            le=10_000,
            description="Groups to skip, to read on: the offset an answer names. Every page "
            "is read again from the apps, so a new event can move the groups between two calls",
        ),
    ] = 0


class Member(ToolItem):
    name: str | None = Field(description="The container's name, fenced")
    at: str | None = Field(description="When it started or stopped, UTC")
    exact: bool = Field(
        description="True if the container's own detail gave the time, false if it is Docker's "
        "rounded 'Up 3 hours' or 'Exited ... ago' text"
    )
    exit_code: int | None = Field(description="The code a stopped container exited with")
    out_of_memory: bool | None = Field(description="True if the container was killed for memory")


class Reason(ToolItem):
    text: str = Field(description="The reason the app gave, as it wrote it, fenced")
    count: int


class Group(ToolItem):
    tier: Tier = Field(
        description="trouble (something failed or stopped), changed (recreated, restarted, "
        "removed) or routine (ordinary successes, counted)"
    )
    what: What
    kind: str
    instance: str
    count: int
    at_least: bool = Field(
        description="True if the count is a lower bound: the app's list was read only as far as "
        "MCParr reads it"
    )
    first: str | None = Field(description="The earliest event of the group, UTC")
    last: str | None = Field(description="The latest event of the group, UTC")
    approximate: bool = Field(
        description="True if a time is from Docker's rounded text and not from the container"
    )
    members: list[Member] = Field(description="Docker's containers, newest first, at most ten")
    members_not_shown: int
    reasons: list[Reason] = Field(
        description="The most common reasons the app gave, with how many events gave each"
    )
    other_reasons: int = Field(description="Events whose reason is not one of those shown")
    downloads: list[str] = Field(
        description="Download codes of some of the events, which the other apps take as `download`"
    )
    see: str = Field(description="The tool that shows these events, and how")


class Source(ToolItem):
    kind: str
    instance: str
    state: Literal["read", "partly_read", "not_read"]
    why: (
        Literal[
            "page_limit",
            "times_approximate",
            "unreachable",
            "timed_out",
            "switched_off",
            "error",
        ]
        | None
    )
    checked: int = Field(description="Events or containers looked at, in the window or not")
    events: int = Field(description="Events found inside the window")
    requests: int
    detail: str | None


class NotAsked(ToolItem):
    kinds: list[str]
    instances: int


class StackTimeline(ToolOutput):
    items_field = "groups"
    counts_offset_rows = True

    since: str = Field(description="The start of the window, UTC")
    until: str = Field(description="When the apps were read, UTC")
    groups: list[Group] = Field(
        description="Trouble first (oldest first), then changes, then routine counts (newest first)"
    )
    total: int
    returned: int
    truncated: bool
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    next_offset: int | None = Field(default=None, exclude_if=lambda value: value is None)
    sources: dict[str, Source] = Field(
        description="Every instance asked, by its name, and how far it was read"
    )
    not_asked: dict[str, NotAsked] = Field(
        description="Instances of other apps that were not asked, by the reason: no_date (its "
        "answer has no time), no_since_filter (its list cannot be cut at a time), "
        "reads_too_much (reading it costs more than this tool spends), not_read"
    )
    now: dict[str, list[str]] = Field(
        description="Containers unhealthy now, by Docker instance: the list gives no time"
    )
    now_not_shown: int
    only: str | None = Field(description="What the question was narrowed to, if it was")
    not_compared: str = Field(description="What this answer does not compare")

    def first(self, count: int) -> Self:
        shorter = super().first(count)
        more = self.offset + count < self.total
        cut = shorter.model_copy(update={"next_offset": self.offset + count if more else None})
        cut._uncut = shorter._uncut
        return cut

    def own_notes(self) -> list[str]:
        """The sentences of this answer's own, in the text and in ``notes``: MCParr's words and
        numbers and the names of its own instances, never a value from an app."""
        whole = self.whole()
        said: list[str] = []
        if self.offset and not self.groups:
            said.append(f"Nothing at offset {self.offset}: there are {whole.total} groups.")
        if not whole.groups:
            quiet = [f"{s.kind} {s.instance}" for s in whole.sources.values() if s.state == "read"]
            if quiet:
                said.append(f"Nothing new in what was read: {_names(quiet)}.")
        unread = [
            f"{s.kind} {s.instance} ({_why(s)})"
            for s in whole.sources.values()
            if s.state == "not_read"
        ]
        if unread:
            said.append(f"Not read: {_names(unread)}.")
        partly = [
            f"{s.kind} {s.instance} ({_why(s)})"
            for s in whole.sources.values()
            if s.state == "partly_read"
        ]
        if partly:
            said.append(f"Read in part: {_names(partly)}.")
        if whole.not_asked:
            asked = "; ".join(
                f"{', '.join(n.kinds)} ({why.replace('_', ' ')})"
                for why, n in whole.not_asked.items()
            )
            said.append(f"Not asked: {asked}.")
        said.append(NOT_COMPARED)
        if any(g.approximate for g in whole.groups):
            said.append(APPROXIMATE_NOTE)
        return said

    def text(self) -> str:
        whole = self.whole()
        read = sum(1 for s in whole.sources.values() if s.state != "not_read")
        left = sum(n.instances for n in whole.not_asked.values())
        head = (
            f"stack_timeline: {counted(whole.total, 'group')} since {_short(whole.since)} "
            f"(read {read} of {counted(len(whole.sources) + left, 'instance')}; "
            "trouble oldest first, the rest newest first"
            + (f", narrowed to {whole.only}" if whole.only else "")
            + ")"
        )
        lines = [head]
        lines.extend(_group_lines(g) for g in self.groups)
        if whole.now:
            shown = _names(
                f"{name} ({where})" for where, names in whole.now.items() for name in names
            )
            more = f" and {whole.now_not_shown} more" if whole.now_not_shown else ""
            lines.append(f"Unhealthy now, no time known: {shown}{more}.")
        lines.extend(self.own_notes())
        return "\n".join(lines)


# --- the words of the text ------------------------------------------------------------------------

_WORDS: Final[Mapping[str, tuple[str, str]]] = {
    "download_failed": ("download failed", "downloads failed"),
    "download_ignored": ("download ignored", "downloads ignored"),
    "import_incomplete": ("import incomplete", "imports incomplete"),
    "container_stopped": ("container stopped", "containers stopped"),
    "container_restarting": ("container restarting", "containers restarting"),
    "container_created": ("container created", "containers created"),
    "container_restarted": ("container restarted", "containers restarted"),
    "file_deleted": ("file deleted", "files deleted"),
    "grabbed": ("release grabbed", "releases grabbed"),
    "imported": ("import", "imports"),
    "downloaded": ("download finished", "downloads finished"),
    "file_renamed": ("file renamed", "files renamed"),
    "retagged": ("file retagged", "files retagged"),
    "other": ("other event", "other events"),
}


def _short(iso: str | None) -> str:
    """``2026-12-25T03:12:09Z`` as ``2026-12-25 03:12Z``."""
    return f"{iso[:10]} {iso[11:16]}Z" if iso and len(iso) >= 16 else "unknown time"


def _names(names: Any, most: int = 8) -> str:
    listed = list(names)
    shown = ", ".join(listed[:most])
    return shown + (f", and {len(listed) - most} more" if len(listed) > most else "")


def _why(source: Source) -> str:
    words = {
        "page_limit": f"only the newest {MAX_PAGES * PAGE} events, so older ones may exist",
        "times_approximate": "some times are Docker's rounded text",
        "unreachable": "could not be reached",
        "timed_out": "took too long",
        "switched_off": "its tool is switched off in the settings",
        "error": "it failed",
    }
    return words[source.why] if source.why else "read"


def _group_lines(group: Group) -> str:
    low, high = _WORDS[group.what]
    count = f"{'at least ' if group.at_least else ''}{group.count}"
    what = low if group.count == 1 and not group.at_least else high
    if group.first == group.last or group.last is None:
        when = _short(group.first)
    else:
        when = f"{_short(group.first)} to {_short(group.last)}"
    if group.approximate:
        when = f"about {when}"
    tool = group.see.split(" ")[0]
    lines = [f"{when}  {group.kind} {group.instance}: {count} {what} (see {tool})"]
    if group.members:
        parts = []
        for m in group.members:
            extra = []
            if m.exit_code is not None:
                extra.append(f"exit {m.exit_code}")
            if m.out_of_memory:
                extra.append("out of memory")
            parts.append(f"{m.name or '?'}" + (f" ({', '.join(extra)})" if extra else ""))
        more = f", and {group.members_not_shown} more" if group.members_not_shown else ""
        lines.append(f"  {', '.join(parts)}{more}")
    lines.extend(f"  {r.count}x {r.text}" for r in group.reasons[:TEXT_REASONS])
    return "\n".join(lines)


# --- what was read, before it is grouped ----------------------------------------------------------


@dataclass
class _Event:
    service: str
    instance: str
    what: str
    at: datetime | None
    approximate: bool = False
    reason: str | None = None
    download: str | None = None
    member: Member | None = None


@dataclass
class _Read:
    events: list[_Event] = field(default_factory=list)
    checked: int = 0
    requests: int = 0
    why: str | None = None
    unhealthy: list[str | None] = field(default_factory=list)
    more: bool = False


def _iso(moment_: datetime) -> str:
    return moment_.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _what_of_history(event: str | None) -> str | None:
    """The kind of event a history record of the arr apps is, or None for one that is not read."""
    if event is None:
        return None
    folded = event.casefold()
    if folded == "downloadfailed":
        return "download_failed"
    if folded == "downloadignored":
        return "download_ignored"
    if folded == "albumimportincomplete":
        return "import_incomplete"
    if folded.endswith("filedeleted"):
        return "file_deleted"
    if folded == "grabbed":
        return "grabbed"
    if folded.endswith("filerenamed"):
        return "file_renamed"
    if folded == "trackfileretagged":
        return "retagged"
    if "imported" in folded:
        return "imported"
    return "other"


type HistoryReader = Callable[[ToolContext, str, datetime], Awaitable[_Read]]


def _arr(module: Any, service: str) -> HistoryReader:
    async def read(context: ToolContext, instance: str, since: datetime) -> _Read:
        found = _Read()
        offset = 0
        for _ in range(MAX_PAGES):
            arguments = module.HistoryInput(
                instance=instance, since=_iso(since), limit=PAGE, offset=offset
            )
            page = await module.history(context, arguments)
            found.requests += 1
            found.checked += page.returned
            for item in page.items:
                at = moment(item.date)
                what = _what_of_history(item.event)
                if at is None or what is None or at < since:
                    continue
                found.events.append(
                    _Event(
                        service,
                        instance,
                        what,
                        at,
                        reason=item.reason,
                        download=item.download,
                    )
                )
            if page.total is not None or page.returned < PAGE:
                return found
            offset += page.returned
        found.more = True
        found.why = "page_limit"
        return found

    return read


async def _sabnzbd(context: ToolContext, instance: str, since: datetime) -> _Read:
    found = _Read()
    page = await sabnzbd.history(context, sabnzbd.HistoryInput(instance=instance, limit=PAGE))
    found.requests = 1
    found.checked = page.returned
    last_in_window = False
    for job in page.items:
        at = moment(job.completed)
        if at is None:
            continue
        last_in_window = at >= since
        if not last_in_window:
            continue
        state = (job.state or "").casefold()
        if state == "failed":
            what = "download_failed"
        elif state == "completed":
            what = "downloaded"
        else:
            continue
        found.events.append(
            _Event("sabnzbd", instance, what, at, reason=job.error, download=job.download)
        )
    if page.truncated and last_in_window:
        found.more = True
        found.why = "page_limit"
    return found


# Docker's own words for a time (go-units duration.go, HumanDuration), as the span of seconds that
# each can stand for. ``hours`` there is rounded to the nearest, so "3 hours" is 2.5 to 3.5 hours.
_SPAN: Final = re.compile(
    r"Less than a second|About a minute|About an hour|(?P<n>[0-9]{1,9}) "
    r"(?P<unit>seconds?|minutes|hours|days|weeks|months|years)"
)
_HOUR: Final = 3600.0


def docker_span(words: str) -> tuple[float, float] | None:
    """The least and the most seconds Docker's duration ``words`` stand for, or None for words
    that are not Docker's."""
    found = _SPAN.fullmatch(words)
    if found is None:
        return None
    if words == "Less than a second":
        return 0.0, 1.0
    if words == "About a minute":
        return 60.0, 120.0
    if words == "About an hour":
        return _HOUR, 1.5 * _HOUR
    n = int(found["n"])
    unit = found["unit"]
    if unit.startswith("second"):
        return float(n), n + 1.0
    if unit == "minutes":
        return 60.0 * n, 60.0 * (n + 1)
    # Whole hours rounded to the nearest: a span of ``n`` of them runs half an hour either way.
    if unit == "hours":
        return (n - 0.5) * _HOUR, (n + 0.5) * _HOUR
    per = {"days": 24, "weeks": 24 * 7, "months": 24 * 30}.get(unit)
    if per is not None:
        return (per * n - 0.5) * _HOUR, (per * (n + 1) - 0.5) * _HOUR
    return 24 * 365 * n * _HOUR, 24 * 365 * (n + 1) * _HOUR


_UP: Final = re.compile(r"Up (?P<words>.+?)(?: \((?:Paused|healthy|unhealthy|health: starting)\))?")
_AGO: Final = re.compile(
    r"(?P<head>Exited|Restarting) \((?P<code>-?[0-9]{1,5})\) (?P<words>.+) ago"
)


@dataclass(frozen=True)
class _Seen:
    name: str | None
    raw: str | None
    what: str
    least: float
    most: float
    code: int | None = None


def _timed(containers: Sequence[Any], now: datetime, since: datetime) -> list[_Seen]:
    """The containers that Docker's text says started, stopped or restarted inside the window, so
    far as a rounded text can say it: those whose least age is within it."""
    window = (now - since).total_seconds()
    found: list[_Seen] = []
    for c in containers:
        text = unfenced(c.status)
        created = moment(c.created)
        if c.state == "running" and (up := _UP.fullmatch(text)):
            span = docker_span(up["words"])
            if span and span[0] <= window and not (created is not None and created >= since):
                found.append(_Seen(c.name, unfenced(c.name), "container_restarted", *span))
        elif c.state in ("exited", "dead", "restarting") and (ago := _AGO.fullmatch(text)):
            span = docker_span(ago["words"])
            if span and span[0] <= window:
                what = (
                    "container_restarting" if ago["head"] == "Restarting" else "container_stopped"
                )
                found.append(_Seen(c.name, unfenced(c.name), what, *span, code=int(ago["code"])))
    found.sort(key=lambda s: s.least)
    return found


async def _docker(
    context: ToolContext, instance: str, since: datetime, now: datetime, *, exact_times: bool
) -> _Read:
    """``exact_times`` is False where the tool that gives a container's own times is switched off:
    every time of the list's text is then approximate."""
    found = _Read()
    listing = await docker.containers(
        context, docker.ContainersInput(instance=instance, limit=MAX_CONTAINERS, offset=0)
    )
    found.requests = 1
    found.checked = listing.returned
    if listing.truncated:
        found.more = True
        found.why = "page_limit"
    for c in listing.containers:
        created = moment(c.created)
        if created is not None and created >= since:
            found.events.append(
                _Event(
                    "docker",
                    instance,
                    "container_created",
                    created,
                    member=Member(
                        name=c.name,
                        at=_iso(created),
                        exact=True,
                        exit_code=None,
                        out_of_memory=None,
                    ),
                )
            )
        if c.health == "unhealthy" and c.state == "running":
            found.unhealthy.append(c.name)
    candidates = _timed(listing.containers, now, since)
    exact: dict[int, docker.Detail] = {}
    limiter = anyio.CapacityLimiter(INSPECT_AT_ONCE)
    inspected = (
        [(i, s) for i, s in enumerate(candidates[:MAX_INSPECTED]) if s.raw] if exact_times else []
    )

    async def inspect(index: int, seen: _Seen) -> None:
        async with limiter:
            try:
                detail = await docker.container(
                    context, docker.ContainerInput(instance=instance, container=seen.raw or "")
                )
            except (ToolError, ServiceError, ValueError):
                return
            found.requests += 1
            exact[index] = detail

    with anyio.move_on_after(INSPECT_SECONDS):
        async with anyio.create_task_group() as group:
            for index, seen in inspected:
                group.start_soon(inspect, index, seen)
    for index, seen in enumerate(candidates):
        detail = exact.get(index)
        exact_at = None
        if detail is not None:
            exact_at = moment(
                detail.started if seen.what == "container_restarted" else detail.finished
            )
        if exact_at is not None and detail is not None:
            if exact_at < since:
                # Docker's text rounds: the container's own time says it was outside the window.
                continue
            stopped = seen.what == "container_stopped"
            member = Member(
                name=seen.name,
                at=_iso(exact_at),
                exact=True,
                exit_code=detail.exit_code if stopped else None,
                out_of_memory=detail.oom_killed if stopped else None,
            )
            found.events.append(_Event("docker", instance, seen.what, exact_at, member=member))
            continue
        # No detail, or one with no time (Docker writes 0001-01-01 for one that never was): the
        # time of the text stands, marked about.
        middle = now - timedelta(seconds=(seen.least + seen.most) / 2)
        at = max(middle, since)
        member = Member(
            name=seen.name,
            at=_iso(at),
            exact=False,
            exit_code=seen.code if seen.what == "container_stopped" else None,
            out_of_memory=None,
        )
        found.events.append(
            _Event("docker", instance, seen.what, at, approximate=True, member=member)
        )
        found.why = found.why or "times_approximate"
    return found


# --- grouping -------------------------------------------------------------------------------------

_EVENT_ARGUMENT: Final[Mapping[str, str]] = {
    "download_failed": "downloadFailed",
    "download_ignored": "downloadIgnored",
    "import_incomplete": "albumImportIncomplete",
}


def _see(service: str, instance: str, what: str, since: str, members: Sequence[Member]) -> str:
    if service == "docker":
        if len(members) == 1 and members[0].name:
            return (
                f"docker_container with instance={instance}, container={unfenced(members[0].name)}"
            )
        return f"docker_containers with instance={instance}"
    if service == "sabnzbd":
        failed = ", failed_only=true" if what == "download_failed" else ""
        return f"sabnzbd_history with instance={instance}{failed}"
    event = _EVENT_ARGUMENT.get(what)
    extra = f", event={event}" if event else ""
    return f"{service}_history with instance={instance}, since={since}{extra}"


def _group(
    events: Sequence[_Event], partly: Mapping[tuple[str, str], bool], since: str
) -> list[Group]:
    by: dict[tuple[str, str, str], list[_Event]] = {}
    for e in events:
        by.setdefault((e.service, e.instance, e.what), []).append(e)
    groups: list[Group] = []
    for (service, instance, what), found in by.items():
        times = sorted(e.at for e in found if e.at is not None)
        members = sorted(
            (e.member for e in found if e.member is not None),
            key=lambda m: m.at or "",
            reverse=True,
        )
        tier = TIERS[what]
        counts = Counter(
            e.reason if e.reason and unfenced(e.reason).strip() else NO_REASON
            for e in found
            if e.reason or what in _REASONED
        )
        top = counts.most_common(MAX_REASONS)
        codes = sorted({e.download for e in found if e.download})[:MAX_CODES]
        groups.append(
            Group(
                tier=tier,
                what=what,  # type: ignore[arg-type]
                kind=service,
                instance=instance,
                count=len(found),
                at_least=partly.get((service, instance), False),
                first=_iso(times[0]) if times else None,
                last=_iso(times[-1]) if times else None,
                approximate=any(e.approximate for e in found),
                members=members[:MAX_MEMBERS],
                members_not_shown=max(len(members) - MAX_MEMBERS, 0),
                reasons=[Reason(text=t, count=n) for t, n in top],
                other_reasons=sum(counts.values()) - sum(n for _, n in top),
                downloads=codes if tier == "trouble" else [],
                see=_see(service, instance, what, since, members),
            )
        )
    groups.sort(key=lambda g: (g.kind, g.instance, g.what))
    groups.sort(key=lambda g: g.last or "", reverse=True)
    # What began first comes first in trouble, where it is likelier the cause; the rest, newest.
    trouble = sorted(
        (g for g in groups if g.tier == "trouble"), key=lambda g: g.first or g.last or ""
    )
    rest = sorted((g for g in groups if g.tier != "trouble"), key=lambda g: _TIER_RANK[g.tier])
    return trouble + rest


# --- the tool -------------------------------------------------------------------------------------


def _window(since: str, now: datetime) -> datetime:
    start = datetime.fromtimestamp(docker.since_seconds(since, now), tz=UTC)
    if now - start > timedelta(days=MAX_DAYS):
        raise BadArguments(f"since: at most {MAX_DAYS} days back")
    return start


def _failed(service: str, instance: str, error: BaseException) -> Source:
    if isinstance(error, TimeoutError):
        return Source(
            kind=service,
            instance=instance,
            state="not_read",
            why="timed_out",
            checked=0,
            events=0,
            requests=0,
            detail=None,
        )
    why: Literal["unreachable", "error"] = "error"
    if isinstance(error, ToolError):
        detail = mask_text(str(error), lines=True) or REDACTED
    elif isinstance(error, ServiceError):
        why = "unreachable" if error.status is None else "error"
        detail = error.reason if error.status is None else f"{error.reason} (HTTP {error.status})"
    else:
        _log.error("stack_timeline in %s failed", instance, exc_info=error)
        detail = "unexpected response"
    return Source(
        kind=service,
        instance=instance,
        state="not_read",
        why=why,
        checked=0,
        events=0,
        requests=0,
        detail=detail,
    )


def stack_timeline_tool(
    sources: StackSources, clock: Callable[[], datetime] | None = None
) -> ToolSpec:
    now_of = clock if clock is not None else (lambda: datetime.now(UTC))

    async def run(context: ToolContext, arguments: TimelineInput) -> StackTimeline:
        now = now_of()
        since = _window(arguments.since, now)
        since_iso = _iso(since)
        enabled = [i for i in sources.instances() if i.enabled]
        if arguments.instance is not None:
            enabled = [i for i in enabled if i.name == arguments.instance]
            if not enabled:
                raise UnknownInstance(f"no enabled instance named {arguments.instance!r}")
        if arguments.kind is not None:
            found = [i for i in enabled if i.kind == arguments.kind]
            if not found:
                raise UnknownInstance(f"no enabled instance of the kind {arguments.kind!r}")
            enabled = found
        only = None
        if arguments.instance is not None or arguments.kind is not None:
            only = " and ".join(
                part
                for part in (
                    f"instance {arguments.instance}" if arguments.instance else None,
                    f"kind {arguments.kind}" if arguments.kind else None,
                )
                if part
            )
        allowed: Tools = sources.tools()
        readers: dict[str, Callable[[ToolContext, str], Awaitable[_Read]]] = {
            "docker": lambda c, i: _docker(
                c, i, since, now, exact_times=allowed.is_enabled("docker_container")
            ),
            "sonarr": lambda c, i: _arr(sonarr, "sonarr")(c, i, since),
            "radarr": lambda c, i: _arr(radarr, "radarr")(c, i, since),
            "lidarr": lambda c, i: _arr(lidarr, "lidarr")(c, i, since),
            "sabnzbd": lambda c, i: _sabnzbd(c, i, since),
        }
        asked = [i for i in enabled if i.kind in ASKED_KINDS]
        results: list[tuple[Source, _Read | None]] = []
        slots: list[tuple[Source, _Read | None] | None] = [None] * len(asked)

        async def one(index: int, service: str, instance: str) -> None:
            if not allowed.is_enabled(LIST_TOOL[service]):
                slots[index] = (
                    Source(
                        kind=service,
                        instance=instance,
                        state="not_read",
                        why="switched_off",
                        checked=0,
                        events=0,
                        requests=0,
                        detail=None,
                    ),
                    None,
                )
                return
            try:
                with anyio.fail_after(SOURCE_SECONDS), reading_as(service):
                    read = await readers[service](context, instance)
            except Exception as error:  # noqa: BLE001 - one odd instance must not hide the others
                slots[index] = (_failed(service, instance, error), None)
                return
            state: Literal["read", "partly_read"] = "partly_read" if read.why else "read"
            slots[index] = (
                Source(
                    kind=service,
                    instance=instance,
                    state=state,
                    why=read.why,  # type: ignore[arg-type]
                    checked=read.checked,
                    events=len(read.events),
                    requests=read.requests,
                    detail=None,
                ),
                read,
            )

        async with anyio.create_task_group() as group:
            for index, i in enumerate(asked):
                group.start_soon(one, index, i.kind, i.name)
        results = [r for r in slots if r is not None]
        events = [e for _, read in results if read is not None for e in read.events]
        partly = {
            (s.kind, s.instance): read.more for s, read in results if read is not None and read.more
        }
        everything = _group(events, partly, since_iso)
        page = everything[arguments.offset : arguments.offset + arguments.limit]
        unhealthy: dict[str, list[str]] = {}
        shown_names = 0
        for s, read in results:
            if read is None:
                continue
            for name in read.unhealthy:
                if shown_names < MAX_NOW:
                    unhealthy.setdefault(s.instance, []).append(name or "?")
                shown_names += 1
        left: Counter[str] = Counter(i.kind for i in enabled if i.kind not in ASKED_KINDS)
        by_reason: dict[str, dict[str, int]] = {}
        for kind, n in sorted(left.items()):
            by_reason.setdefault(NOT_ASKED.get(kind, "not_read"), {})[kind] = n
        not_asked = {
            why: NotAsked(kinds=list(kinds), instances=sum(kinds.values()))
            for why, kinds in by_reason.items()
        }
        return StackTimeline(
            since=since_iso,
            until=_iso(now),
            groups=page,
            total=len(everything),
            returned=len(page),
            truncated=arguments.offset + len(page) < len(everything),
            offset=arguments.offset,
            next_offset=arguments.offset + len(page)
            if arguments.offset + len(page) < len(everything)
            else None,
            sources={s.instance: s for s, _ in results},
            not_asked=not_asked,
            now=unhealthy,
            now_not_shown=max(shown_names - MAX_NOW, 0),
            only=only,
            not_compared=NOT_COMPARED,
        )

    return ToolSpec(
        name="stack_timeline",
        title="What happened since",
        description=(
            "What happened since a time (default 24 hours), in three tiers: "
            "what failed or stopped, then what was recreated, restarted or deleted, then ordinary "
            "successes as counts. Trouble is oldest first, since the first thing to fail is the "
            "likelier cause, the rest newest first. For how it is now, use stack_health. Each "
            "group has its count, first and last time, and the tool that "
            "shows its events. Reads only apps that date their answers: Docker's containers "
            "(created, restarted, stopped, from the list, with the container's own detail for the "
            "few that moved; a time from Docker's rounded text is marked about), the history of "
            "Sonarr, Radarr and Lidarr (at most the newest "
            f"{MAX_PAGES * PAGE} events of each, a count then marked at least), and SABnzbd's "
            "newest finished jobs. `sources` says what was read in full, in part or not at all, "
            "and `not_asked` which other apps were left out and why: nothing new is said only of "
            "what was read. It does not compare app versions, warnings or whether an app answers: "
            "MCParr keeps nothing between calls (`not_compared`). Failure reasons are the apps' "
            "own words, counted when alike. For one app's full list use its own tool "
            "(`see`). Sends one request per history page and one per container list, plus at most "
            f"{MAX_INSPECTED} container details per Docker instance."
        ),
        service="stack",
        input_model=TimelineInput,
        output_model=StackTimeline,
        run=run,
        reads=READS,
    )


__all__ = ["READS", "StackTimeline", "TimelineInput", "docker_span", "stack_timeline_tool"]
