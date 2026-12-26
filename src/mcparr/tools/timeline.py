"""``stack_timeline``: what happened in the stack since a time, from the apps that date it.

It answers "what has changed since yesterday?" for the parts of the stack that already keep a date,
and says plainly which parts it did not read. It stores nothing itself. A version that changed, a
warning that is new or gone and an instance that stopped answering need an earlier state: they are
compared from the snapshots ``stack_health`` keeps (:mod:`mcparr.snapshots`, #537), the nearest
look at or before the start of the window against the latest look, and ``looks`` says which apps
could not be compared and why. ``not_compared`` says what is not compared at all.

What it reads, each through the kind's own reader and its own R1 rules, one request a page:

- Docker: the list of containers (one request) and, for each whose "Up 3 hours" or "Exited ...
  ago" says it started or stopped inside the window, the container's own detail (at most
  :data:`MAX_INSPECTED`, eight at once), which gives the exact times. A container whose detail was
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
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, Literal, Self

import anyio
from pydantic import Field, PrivateAttr

from mcparr import seen_names, snapshots
from mcparr.config import Instance, Tools
from mcparr.db import SnapshotRow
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
from mcparr.tools.stack import StackSources, probe_for_looks
from mcparr.words import counted

_log = logging.getLogger("mcparr.tools.timeline")

# One source may take this long, and Docker's detail requests the last part of it.
SOURCE_SECONDS: Final = 6.0
INSPECT_SECONDS: Final = 3.0
# A host after a reboot or a round of updates restarts most of its containers at once, and a
# loop among them can only be told from a restart by its own detail, so nearly all are read. The
# numbers are measured (see docs/services.md): 100 details, 8 at a time, in 3 seconds in all.
INSPECT_AT_ONCE: Final = 8
MAX_INSPECTED: Final = 100
# A history is read at most this many pages of this many events, then said to hold at least that.
PAGE: Final = 100
MAX_PAGES: Final = 2
MAX_CONTAINERS: Final = 500
MAX_MEMBERS: Final = 10
MAX_REASONS: Final = 3
MAX_CODES: Final = 3
MAX_NOW: Final = 10
MAX_DAYS: Final = 14
DEFAULT_LIMIT: Final = 25
MAX_LIMIT: Final = 100

_COMPARED: Final = (
    "Versions, warnings and whether an app answered are compared with the snapshots a call of "
    "stack_health or stack_timeline keeps, at most one in 6 hours for each app"
)
# The apps whose look keeps the free space of their root folders, by kind.
_SPACE_KINDS: Final[Mapping[str, str]] = {
    "sonarr": "Sonarr",
    "radarr": "Radarr",
    "lidarr": "Lidarr",
}
NOT_COMPARED_OFF: Final = (
    "Versions, warnings, free space and whether an app answered are not compared: snapshots are "
    "switched off in the settings (server.keep_snapshots), and so is anything else an app reports."
)
NOT_COMPARED_UNREAD: Final = (
    "Versions, warnings, free space and whether an app answered are not compared: MCParr's "
    "database could not be read. Nor is anything else an app reports."
)
# The looks taken by this call have this long, beside the other reads, and a slow app costs the rest
# of the answer nothing.
LOOK_SECONDS: Final = 4.0
MAX_CHANGES: Final = 20
MAX_FREE: Final = 10
_SKIP_WORDS: Final[Mapping[str, str]] = {
    "no_earlier_look": "no look at or before the start of the window",
    "earlier_too_old": "the look before the window is more than twice the window older than it",
    "no_later_look": "no look after that one",
    "address_changed": "the address changed, so it may be another server",
}
# In the order they are listed: what is trouble first, so that a cut never drops it behind a
# version change.
_CHANGE_WORDS: Final[Mapping[str, str]] = {
    "stopped_answering": "stopped answering",
    "warnings_new": "warnings new",
    "version_went_back": "version went back",
    "answering_again": "answering again",
    "warnings_cleared": "warnings gone",
    "version_changed": "version changed",
}
_CHANGE_ORDER: Final = tuple(_CHANGE_WORDS)
REMOVED_UNSEEN: Final = (
    "A removed container can't be seen without snapshots: Docker lists only those that exist."
)
REMOVED_LIMITS: Final = (
    "Removals are found by comparing two looks at Docker: one after the later look, or of a "
    "container made after the earlier one, isn't seen."
)
REMOVED_UNNAMED: Final = (
    "A removed container's name isn't known where MCParr holds none: it keeps names in memory "
    "only, so a restart drops them."
)
REMOVED_RENAMED: Final = (
    "A container renamed and also made anew between the two looks can't be told from a removed one."
)
_UNLISTED_WORDS: Final[Mapping[str, str]] = {
    "no_list": "one of the two looks has no whole list of the containers",
    "none_in_common": "no container of the earlier look is there at the later one, so this may be "
    "another Docker, or all were made anew",
}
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
    "container_stopped_on_request",
    "container_restarting",
    "container_restarted_by_docker",
    "container_created",
    "container_restarted",
    "container_finished",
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
    "container_stopped_on_request": "changed",
    "container_restarting": "trouble",
    "container_restarted_by_docker": "trouble",
    "container_created": "changed",
    "container_restarted": "changed",
    "container_finished": "changed",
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
            le=1_000_000,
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
    meaning: str | None = Field(
        description="What the exit code means, only where it is certain: out of memory (137, "
        "and Docker says so), killed (137 otherwise), asked to stop (143)"
    )
    restarts: int | None = Field(
        description="How many times Docker has restarted it after it ended, since it was last "
        "started by hand, from the container's own detail"
    )
    down_seconds: int | None = Field(
        description="For a restart: how long it was down, from the end of its last run to its "
        "start, where the container's own detail gives both"
    )
    created: str | None = Field(
        default=None,
        description="When the container was created, UTC, where that was inside the window and "
        "it then ended, restarted or was restarted by Docker: such a container is one event, "
        "not also a creation",
    )


class Group(ToolItem):
    tier: Tier = Field(
        description="trouble (something failed or stopped), changed (recreated, restarted, "
        "a file deleted) or routine (ordinary successes, counted)"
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
        description="True if a time, and so the count, is from Docker's rounded text and not "
        "from the container"
    )
    began_before: bool = Field(
        description="True if the run may have begun earlier than `first`: see "
        "`began_before_because`"
    )
    began_before_because: Literal["seen_before", "older_not_read", "restart_count"] | None = Field(
        default=None,
        description="Why: seen_before (one of this kind and reason was seen in the hour before "
        "`since`), older_not_read (the app's older entries were not read, so an earlier one may "
        "exist), or restart_count (Docker's count of restarts covers all its restarts)",
    )
    members: list[Member] = Field(description="Docker's containers, newest first, at most ten")
    members_not_shown: int
    reason: str | None = Field(
        description="The reason the app gave, as it wrote it, fenced, or `no reason given`; a "
        "group is one reason of one app. Null for the group of the other reasons"
    )
    other_reasons: int = Field(
        description="For the group of the other reasons of an app: how many reasons it joins"
    )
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
    requests: int = Field(description="Requests sent, a failed one too")
    undated: int = Field(description="Events with no date, not counted in any group")
    after_now: int = Field(description="Events dated after now, not counted in any group")
    not_inspected: int = Field(
        description="Containers listed as restarted whose restart count was not read, so that a "
        "restart by Docker can't be told from one by hand"
    )
    detail: str | None


class NotAsked(ToolItem):
    kinds: list[str]
    instances: int


class AppChange(ToolItem):
    """What differs between two looks at one app (#537). ``before`` and ``after`` are the versions
    where both have the form of one, else null; ``count`` is how many warnings are new or gone
    (never their words). ``earlier`` and ``later`` are the times of the two looks, and
    ``earlier_minutes_before_since`` is how far the first is before the start of the window."""

    kind: str
    instance: str
    what: Literal[
        "version_changed",
        "version_went_back",
        "warnings_new",
        "warnings_cleared",
        "stopped_answering",
        "answering_again",
    ]
    before: str | None = None
    after: str | None = None
    count: int | None = None
    earlier: str
    later: str
    earlier_minutes_before_since: int


class SpaceDrop(ToolItem):
    """Free space that fell at one place, as at two looks. ``apps`` are the instances that report
    it, more than one where their figures say they share a disk. The place itself is never named
    or kept: ``see`` is the tool that shows it."""

    apps: list[str]
    before_bytes: int
    after_bytes: int
    down_bytes: int
    earlier: str
    later: str
    see: str
    probably_one_disk: bool = Field(
        description="True where more than one root folder fell alike, of one app or several"
    )


class DiskFree(ToolItem):
    """The free space of one figure at a look, of Sonarr, Radarr and Lidarr's root folders. It is
    what the look read, at ``at``, not a reading of this call's own. Root folders whose figures
    agree are probably one disk and make one entry; ``apps`` are the instances that have one of
    them. No path is kept."""

    apps: list[str]
    free_bytes: int
    probably_one_disk: bool = Field(
        description="True where more than one root folder gave the figure, of one app or several"
    )
    at: str = Field(description="When the look that read the figure was taken, UTC")
    see: str = Field(description="The tool that gives the current figure")


class RemovedContainers(ToolItem):
    """Containers that a look at Docker had and a later one has not, neither by name nor by id."""

    instance: str
    count: int
    names: list[str] = Field(
        description="Of those MCParr has listed since it started (it keeps names in memory only), "
        "fenced, at most ten"
    )
    names_unknown: int = Field(description="Removed containers whose names MCParr doesn't hold")
    names_not_shown: int
    earlier: str = Field(description="The look that still had them, UTC")
    later: str = Field(description="The look that had them no more, UTC")
    see: str


class NotCompared(ToolItem):
    why: Literal["no_earlier_look", "earlier_too_old", "no_later_look", "address_changed"]
    instances: list[str]


class Looks(ToolItem):
    """How far the apps could be compared with the snapshots. ``skipped`` names, by reason, the
    apps that were not: for them nothing is said, not even that nothing changed."""

    state: Literal["compared", "off", "unavailable"]
    compared: int
    skipped: list[NotCompared] = Field(default_factory=list)
    space_compared: int = Field(
        default=0,
        description="Apps whose free space was compared: both looks had a place in common",
    )
    versions_compared: int = Field(
        default=0, description="Apps whose version was read at both looks"
    )
    warnings_compared: int = Field(
        default=0, description="Apps whose warnings list was read at both looks"
    )
    down_at_both: list[str] = Field(
        default_factory=list,
        description="Apps that did not answer at either look: nothing else of them was compared",
    )
    taken: int = Field(
        default=0,
        description="Looks this call took itself, for apps whose last look was 6 hours old or "
        "more (or none), with the probe and warnings of stack_health: none for an app with a "
        "younger look",
    )
    changes: dict[str, int] = Field(
        default_factory=dict,
        description="How many changes of each kind the comparison found, by `what` of "
        "app_changes: also those that app_changes leaves out",
    )
    first_looks: int = Field(
        default=0,
        description="Of `taken`, the apps that had no look at all before this call's: their "
        "first. Nothing is compared for them yet; a comparison is possible from the next look",
    )
    not_taken: list[str] = Field(
        default_factory=list,
        description="Apps due for a look that did not answer within the call's 4 seconds (not a "
        "change of the app): compared with older looks, or not at all; asked again after an hour",
    )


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
        description="Containers unhealthy now, or stopped with an error from before the window, "
        "by Docker instance, each with what is wrong; the list gives no time for the first"
    )
    now_not_shown: int
    only: str | None = Field(description="What the question was narrowed to, if it was")
    app_changes: list[AppChange] = Field(
        default_factory=list,
        description="What differs in an app's version, warnings or answering between the nearest "
        "look at or before since and the latest look, taken by stack_health. Empty with looks."
        "compared above 0 means nothing differs in those apps; apps in looks.skipped are not "
        "said to be unchanged",
    )
    app_changes_not_shown: int = 0
    space_drops_not_shown: int = 0
    space_drops: list[SpaceDrop] = Field(
        default_factory=list,
        description="Free space that fell by at least 50 GB and at least a tenth of what the place "
        "had at the earlier look, Sonarr, Radarr and Lidarr only; an app that shares a disk is "
        "named in the same line",
    )
    removed_containers: list[RemovedContainers] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="Containers removed between two looks at Docker; when between them isn't known",
    )
    free_space: list[DiskFree] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="Free space at each app's latest look, the least free first: not a current "
        "reading, see `at`. An app is left out where its latest look has no figure or this call "
        "could not read it",
    )
    free_space_not_shown: int = Field(default=0, exclude_if=lambda value: value == 0)
    looks: Looks
    not_compared: str = Field(description="What this answer does not compare")
    # Of the containers not inspected, over all instances: see ``_Read``.
    _ask_again: int = PrivateAttr(default=0)
    _past_limit: int = PrivateAttr(default=0)
    _no_ref: int = PrivateAttr(default=0)
    # What the looks say of removals, by Docker instance, for the notes.
    _removals: tuple[_Compared, ...] = PrivateAttr(default=())
    _logs_on: bool = PrivateAttr(default=True)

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
        # First, since a container Docker keeps restarting may be among them.
        blind = sum(s.not_inspected for s in whole.sources.values())
        if blind:
            said.append(_blind_note(blind, whole._ask_again, whole._past_limit, whole._no_ref))
        skipped = [s for s in whole.sources.values() if s.undated or s.after_now]
        if not whole.groups and not skipped and not whole.removed_containers:
            quiet = [f"{s.kind} {s.instance}" for s in whole.sources.values() if s.state == "read"]
            if quiet:
                said.append(f"Nothing new in what was read: {_names(quiet)}.")
        if skipped:
            said.append(
                "Not counted: "
                + _names(f"{s.kind} {s.instance} ({_skipped(s)})" for s in skipped)
                + "."
            )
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
        said.extend(_removal_notes(whole))
        if any(g.what == "container_restarted_by_docker" for g in whole.groups):
            why = (
                ": its log may tell why (docker_logs, if it is on that tool's list)."
                if whole._logs_on
                else "."
            )
            said.append(
                "A container Docker restarted keeps only its last exit, which may not be the one "
                f"that mattered{why}"
            )
        if any(g.began_before for g in whole.groups):
            said.append(
                'A group marked "may have begun before" was seen in the hour before the window, '
                "or its oldest events were not read."
            )
        if any(
            g.what == "container_finished" and any(not m.exact for m in g.members)
            for g in whole.groups
        ):
            said.append(
                "Finished is by the exit code alone where the container's detail was not read: "
                "one with a restart policy may be a service that is down."
            )
        said.extend(self._looks_notes(whole))
        said.append(whole.not_compared)
        if any(g.approximate for g in whole.groups):
            said.append(APPROXIMATE_NOTE)
        return said

    @staticmethod
    def _looks_notes(whole: StackTimeline) -> list[str]:
        said: list[str] = []
        looks = whole.looks
        if looks.state == "compared":
            # Every change found, not only those listed: a cut must never make "none" of "one".
            whats = set(looks.changes)
            parts = []
            if looks.versions_compared and not whats & {"version_changed", "version_went_back"}:
                parts.append(f"no version differs ({counted(looks.versions_compared, 'app')})")
            if looks.warnings_compared and not whats & {"warnings_new", "warnings_cleared"}:
                parts.append(f"no warning differs ({counted(looks.warnings_compared, 'app')})")
            answering = looks.compared - len(looks.down_at_both)
            if answering and not whats & {"stopped_answering", "answering_again"}:
                parts.append(f"none stopped or began answering ({counted(answering, 'app')})")
            if parts:
                said.append(f"Compared with their snapshots: {'; '.join(parts)}.")
            if looks.down_at_both:
                said.append(
                    f"Did not answer at either look, so nothing of them was compared: "
                    f"{_names(looks.down_at_both)}."
                )
        if looks.state == "compared" and looks.space_compared and not whole.space_drops:
            said.append(
                f"Free space compared for {counted(looks.space_compared, 'app')}: none fell by "
                "50 GB and a tenth."
            )
        if looks.taken and looks.first_looks:
            said.append(
                f"First look at {counted(looks.first_looks, 'app')}: nothing is compared for "
                "them yet, and a comparison is possible from the next look on."
            )
        if looks.taken > looks.first_looks:
            said.append(
                f"Took {counted(looks.taken - looks.first_looks, 'look')} at the apps just now, "
                "as their last look was 6 hours old or more."
            )
        if looks.not_taken:
            said.append(
                f"Did not answer within {LOOK_SECONDS:g} s, so no look was taken (this is not a "
                f"change of the app; asked again after an hour): {_names(looks.not_taken)}. "
                "Older looks were used, if any."
            )
        for skip in looks.skipped:
            said.append(f"Not compared, {_SKIP_WORDS[skip.why]}: {_names(skip.instances)}.")
        if looks.state == "compared" and whole.app_changes_not_shown:
            listed = Counter[str](c.what for c in whole.app_changes)
            missing = [
                f"{_CHANGE_WORDS[what]} {number - listed[what]}"
                for what, number in looks.changes.items()
                if number > listed[what]
            ]
            said.append(
                f"{counted(whole.app_changes_not_shown, 'more change')} not shown: "
                f"{', '.join(missing)}."
            )
        if whole.space_drops_not_shown:
            said.append(
                f"{counted(whole.space_drops_not_shown, 'more fall')} in free space not shown."
            )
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
        lines.extend(_group_lines(g, whole.since) for g in self.groups)
        lines.extend(_between_lines(whole.app_changes, whole.space_drops))
        lines.extend(_removed_line(r) for r in whole.removed_containers)
        lines.extend(_free_lines(whole.free_space, whole.free_space_not_shown))
        if whole.now:
            shown = "; ".join(f"{where}: {', '.join(names)}" for where, names in whole.now.items())
            more = f" and {whole.now_not_shown} more" if whole.now_not_shown else ""
            lines.append(f"Down or unhealthy now, whenever it began: {shown}{more}.")
        lines.extend(self.own_notes())
        return "\n".join(lines)


# --- the words of the text ------------------------------------------------------------------------


def _blind_note(blind: int, ask_again: int, past_limit: int, no_ref: int) -> str:
    """The containers that may have been restarted by Docker and were not found out. It says to
    ask again only for those that another call can read."""
    said = (
        f"{counted(blind, 'container')} listed as restarted or new had no restart count read: "
        "one that Docker keeps restarting can't be told from one restarted by hand or only just "
        "made there."
    )
    if ask_again:
        said += (
            f" Details have {INSPECT_SECONDS:g} seconds in all, and one may fail: asking again "
            f"may read them for {counted(ask_again, 'container')}."
        )
    if past_limit:
        # A shorter since reads nothing new: the window ends now, and these are its older ones.
        said += (
            f" A call reads the details of at most {MAX_INSPECTED} containers for each Docker, the "
            f"most telling first, so {counted(past_limit, 'container')} "
            f"{'was' if past_limit == 1 else 'were'} not asked for: docker_container reads any "
            "one whose name docker_containers shows."
        )
    if no_ref:
        has = "has" if no_ref == 1 else "have"
        said += (
            f" {counted(no_ref, 'container')} {has} neither an ID nor a shown name to ask for "
            "details by."
        )
    rest = blind - ask_again - past_limit - no_ref
    if rest:
        said += (
            f" Asking again changes nothing for {counted(rest, 'container')} (reading details is "
            "switched off in the settings, or Docker gave no count); docker_containers shows the "
            "state now."
        )
    return said


_WORDS: Final[Mapping[str, tuple[str, str]]] = {
    "download_failed": ("download failed", "downloads failed"),
    "download_ignored": ("download ignored", "downloads ignored"),
    "import_incomplete": ("import incomplete", "imports incomplete"),
    "container_stopped": ("container stopped", "containers stopped"),
    "container_stopped_on_request": (
        "container stopped on request",
        "containers stopped on request",
    ),
    "container_restarting": ("container restarting", "containers restarting"),
    "container_restarted_by_docker": (
        "container ended by itself, restarted by Docker",
        "containers ended by themselves, restarted by Docker",
    ),
    "container_created": ("container created", "containers created"),
    "container_restarted": ("container restarted", "containers restarted"),
    "container_finished": ("container finished", "containers finished"),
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


def _between_lines(changes: Sequence[AppChange], drops: Sequence[SpaceDrop]) -> list[str]:
    """What differs between two looks: the times once, for all that was seen between them, and
    under it one line for each kind of change with its apps."""
    pairs: dict[tuple[str, str], list[str]] = {}
    before: dict[str, int] = {}
    grouped: dict[tuple[str, str], dict[str, list[str]]] = {}
    for change in changes:
        pair = (_short(change.earlier), _short(change.later))
        before.setdefault(pair[0], change.earlier_minutes_before_since)
        grouped.setdefault(pair, {}).setdefault(change.what, []).append(_changed(change))
    for pair, kinds in grouped.items():
        pairs[pair] = [
            f"  {_CHANGE_WORDS[what]}: {', '.join(apps)}" for what, apps in kinds.items()
        ]
    for drop in drops:
        pairs.setdefault((_short(drop.earlier), _short(drop.later)), []).append(_space_line(drop))
    lines: list[str] = []
    for (earlier, later), below in pairs.items():
        ago = f" ({before[earlier]} min before the window)" if earlier in before else ""
        lines.append(f"Between the looks at {earlier}{ago} and {later}:")
        lines.extend(below)
    return lines


def _changed(change: AppChange) -> str:
    """One app in a line of :func:`_between_lines`, with its versions or its number of warnings."""
    app = f"{change.kind} {change.instance}"
    if change.before is not None and change.after is not None:
        return f"{app} {change.before} to {change.after}"
    if change.count is not None:
        return f"{app} ({change.count})"
    return app


def _size(number: int) -> str:
    """Bytes as the storage tools show them, in powers of 1000."""
    value = float(number)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.1f} {unit}" if unit not in ("B", "kB") else f"{value:.0f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


def _and(words: Sequence[str]) -> str:
    return " and ".join([", ".join(words[:-1]), words[-1]] if len(words) > 1 else words)


def _not_compared(
    space: Collection[tuple[str, str]],
    off: Collection[tuple[str, str]],
    instances: Sequence[Instance],
    allowed: Tools,
    removals: Sequence[_Compared],
) -> str:
    """What a comparison of looks covered: the free space of the kinds in ``space``, the
    instances it was compared for, and of none whose storage tool is off (``off``); and which
    containers Docker has, only where ``removals`` says that two lists were compared."""
    compared, clauses, said = {kind for kind, _ in space}, [], []
    if names := [title for kind, title in _SPACE_KINDS.items() if kind in compared]:
        clauses.append(f"free space for {_and(names)}")
    switched = {kind for kind, _ in off}
    if names := [title for kind, title in _SPACE_KINDS.items() if kind in switched]:
        tools = [f"{kind}_storage" for kind in _SPACE_KINDS if kind in switched]
        said.append(
            f" Free space is not compared for {_and(names)}: {_and(tools)} "
            f"{'is' if len(tools) == 1 else 'are'} switched off in the settings."
        )
    if any(found.why is None for found in removals):
        clauses.append("which containers Docker has")
    elif any(i.kind == "docker" for i in instances) and not allowed.is_enabled("docker_containers"):
        said.append(
            " Which containers Docker has is not compared: docker_containers is switched off in "
            "the settings."
        )
    return (
        _COMPARED
        + "".join(f", and {clause}" for clause in clauses)
        + "."
        + "".join(said)
        + " Not compared: anything else an app reports."
    )


def _space_line(drop: SpaceDrop) -> str:
    shared = "probably one disk, " if drop.probably_one_disk else ""
    return (
        f"  free space down by {_size(drop.down_bytes)} (to {_size(drop.after_bytes)}): "
        f"{shared}{', '.join(drop.apps)} ({drop.see} shows where)"
    )


def _removed_line(removed: RemovedContainers) -> str:
    named = list(removed.names)
    if removed.names_not_shown:
        named.append(f"and {removed.names_not_shown} more")
    one = removed.count == 1
    if named and removed.names_unknown:
        theirs = "name isn't" if removed.names_unknown == 1 else "names aren't"
        named.append(f"and {removed.names_unknown} whose {theirs} known")
    what = counted(removed.count, "container")
    between = f"between {_short(removed.earlier)} and {_short(removed.later)}"
    said = f"docker {removed.instance}: {what} removed {between}"
    if not named:
        theirs = "its name isn't" if one else "their names aren't"
        return f"{said}; {theirs} known."
    return f"{said}: {', '.join(named)}"


def _removal_notes(whole: StackTimeline) -> list[str]:
    """What the answer can and can't say of removed containers."""
    docker_read = any(s.kind == "docker" and s.state != "not_read" for s in whole.sources.values())
    if whole.looks.state != "compared":
        return [REMOVED_UNSEEN] if docker_read else []
    said = []
    for found in whole._removals:
        if found.why is not None:
            words = _UNLISTED_WORDS.get(found.why) or _SKIP_WORDS[found.why]
            said.append(f"Removed containers of docker {found.instance} can't be told: {words}.")
        elif not found.count:
            said.append(
                f"No removal to report of a container of docker {found.instance} between the "
                f"looks at {_short(found.earlier)} and {_short(found.later)}."
            )
    for found in whole._removals:
        if found.unchecked:
            said.append(
                f"This call could not read all of docker {found.instance}'s containers, so one "
                "listed as removed may be there again."
            )
    if any(removed.names_unknown for removed in whole.removed_containers):
        said.append(REMOVED_UNNAMED)
    if whole.removed_containers:
        said.append(REMOVED_RENAMED)
    if any(found.why is None for found in whole._removals):
        said.append(REMOVED_LIMITS)
    return said


def _free_lines(disks: Sequence[DiskFree], not_shown: int) -> list[str]:
    """One line for figures that agree, each with the time of its look: not a current one."""
    if not disks:
        return []
    lines = ["Free space at the latest look:"]
    for disk in disks:
        shared = "probably one disk, " if disk.probably_one_disk else ""
        lines.append(
            f"  {_size(disk.free_bytes)} free at {_short(disk.at)}: "
            f"{shared}{', '.join(disk.apps)} ({disk.see} shows the current figure)"
        )
    if not_shown:
        lines.append(f"  {counted(not_shown, 'more disk')} with more free space not shown.")
    return lines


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


def _skipped(source: Source) -> str:
    parts = []
    if source.undated:
        parts.append(f"{counted(source.undated, 'event')} with no date")
    if source.after_now:
        parts.append(f"{counted(source.after_now, 'event')} dated after now")
    return ", ".join(parts)


def _group_lines(group: Group, since: str) -> str:
    low, high = _WORDS[group.what]
    count = (
        f"{'at least ' if group.at_least else 'about ' if group.approximate else ''}{group.count}"
    )
    what = low if group.count == 1 and not group.at_least else high
    if group.first == group.last or group.last is None:
        when = _short(group.first)
    else:
        when = f"{_short(group.first)} to {_short(group.last)}"
    if group.approximate:
        when = f"about {when}"
    tool = group.see.split(" ")[0]
    early = ""
    if group.began_before:
        early = f", may have begun before {_short(since)}" + {
            "seen_before": " (the same was seen in the hour before)",
            "older_not_read": " (older entries were not read)",
            "restart_count": " (Docker's count covers all its restarts)",
        }.get(group.began_before_because or "", "")
    if group.reason:
        what += f": {group.reason}"
    elif group.other_reasons:
        what += f", {counted(group.other_reasons, 'other reason')}"
    lines = [f"{when}  {group.kind} {group.instance}: {count} {what}{early} (see {tool})"]
    if group.members:
        parts = []
        for m in group.members:
            extra = []
            if m.exit_code is not None:
                extra.append(f"exit {m.exit_code}")
            if m.meaning:
                extra.append(m.meaning)
            if m.created:
                extra.append(f"created {_short(m.created)[11:]}")
            if group.what == "container_restarted_by_docker" and m.created and m.restarts:
                extra.append(f"then restarted by Docker {counted(m.restarts, 'time')}")
                if m.down_seconds:
                    extra.append(f"last down {_span_words(m.down_seconds)}")
            elif group.what in ("container_restarted", "container_restarted_by_docker"):
                extra.append("last restart" if not m.created else "then restarted")
                if m.down_seconds:
                    extra.append(f"was down {_span_words(m.down_seconds)}")
                if m.restarts:
                    extra.append(f"{m.restarts} restarts by Docker in all")
            parts.append(f"{m.name or '?'}" + (f" ({', '.join(extra)})" if extra else ""))
        more = f", and {group.members_not_shown} more" if group.members_not_shown else ""
        lines.append(f"  {', '.join(parts)}{more}")
    return "\n".join(lines)


# --- removed containers ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Compared:
    """What two looks at one Docker say of removals, for the notes."""

    instance: str
    why: str | None
    count: int = 0
    earlier: str = ""
    later: str = ""
    # Listed as removed, though this call could not read the whole list to see it is not back.
    unchecked: bool = False


@dataclass(frozen=True)
class _Present:
    """The containers one Docker listed in this call, as the codes a look keeps."""

    names: frozenset[str]
    ids: frozenset[str]
    whole: bool


def _removals(
    instances: Sequence[Instance],
    found: Mapping[tuple[str, str], tuple[SnapshotRow | None, SnapshotRow | None]],
    since: datetime,
    now: datetime,
    allowed: Tools,
    current: Mapping[str, _Present],
) -> tuple[list[RemovedContainers], tuple[_Compared, ...]]:
    """The containers each Docker's earlier look had and its latest has not, less those this
    call has listed. Nothing where the tool that lists them is switched off. A name is shown
    where this process has listed it, masked by the rules of this call."""
    listed: list[RemovedContainers] = []
    compared: list[_Compared] = []
    if not allowed.is_enabled("docker_containers") or not snapshots.has_key():
        return listed, ()
    for i in instances:
        if i.kind != "docker":
            continue
        earlier, latest = found[(i.kind, i.name)]
        result = snapshots.removals(
            (i.kind, i.name), earlier, latest, since=since.timestamp(), now=now.timestamp()
        )
        why: str | None = result.why
        # A latest look at another address than the app has now says nothing of this Docker.
        if latest is not None and latest.address != snapshots.code(i.url or ""):
            why = "address_changed"
        if why is not None:
            compared.append(_Compared(i.name, why))
            continue
        then = _iso(datetime.fromtimestamp(result.earlier, tz=UTC))
        later = _iso(datetime.fromtimestamp(result.later, tz=UTC))
        present = current.get(i.name)
        gone = {name for name, _ in result.gone}
        if present is not None:
            gone -= {
                name for name, ident in result.gone if name in present.names or ident in present.ids
            }
        unchecked = bool(gone) and (present is None or not present.whole)
        compared.append(_Compared(i.name, None, len(gone), then, later, unchecked))
        if not gone:
            continue
        held = {snapshots.name_code(i.name, name): name for name in seen_names.names(i.name)}
        with reading_as("docker"):
            shown = sorted(
                (
                    name
                    for code in gone
                    if code in held and (name := docker.shown_name(held[code])) is not None
                ),
                key=unfenced,
            )
        listed.append(
            RemovedContainers(
                instance=i.name,
                count=len(gone),
                names=shown[:MAX_MEMBERS],
                names_unknown=len(gone) - len(shown),
                names_not_shown=max(len(shown) - MAX_MEMBERS, 0),
                earlier=then,
                later=later,
                see=f"docker_containers with instance={i.name}",
            )
        )
    return listed, tuple(compared)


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
    early: bool = False  # trouble that may have begun before the window (see ``_group``)
    container: str | None = None  # Docker: which container, also where names are masked alike
    handle: str | None = None  # Docker: what docker_container takes for it (``Container.handle``)


@dataclass
class _Read:
    events: list[_Event] = field(default_factory=list)
    checked: int = 0
    requests: int = 0
    why: str | None = None
    unhealthy: list[tuple[int, float, str]] = field(default_factory=list)
    not_inspected: int = 0
    # Of ``not_inspected``: those a second call may read, and those past ``MAX_INSPECTED``.
    ask_again: int = 0
    past_limit: int = 0
    # Of ``not_inspected``: those with nothing to ask for their details by.
    no_ref: int = 0
    present: _Present | None = None  # Docker: what it listed
    more: bool = False
    undated: int = 0
    after_now: int = 0
    before: set[tuple[str, str]] = field(default_factory=set)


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


type HistoryReader = Callable[[ToolContext, str, datetime, datetime], Awaitable[_Read]]


def _arr(module: Any, service: str) -> HistoryReader:
    async def read(context: ToolContext, instance: str, since: datetime, now: datetime) -> _Read:
        found = _Read()
        offset = 0
        for _ in range(MAX_PAGES):
            arguments = module.HistoryInput(
                instance=instance, since=_iso(since - LOOKBACK), limit=PAGE, offset=offset
            )
            page = await module.history(context, arguments)
            found.requests += 1
            found.checked += page.returned
            reached = False
            for item in page.items:
                at = moment(item.date)
                what = _what_of_history(item.event)
                if at is not None and at < since:
                    reached = True
                if what is None:
                    continue
                if not _dated(found, at, since, now, what, item.reason):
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
            if reached or page.total is not None or page.returned < PAGE:
                return found
            offset += page.returned
        found.more = True
        found.why = "page_limit"
        return found

    return read


def _reason_key(reason: str | None) -> str:
    """The reason an app gave, fenced, or ``no reason given`` where it gave none."""
    return reason if reason and unfenced(reason).strip() else NO_REASON


def _dated(
    found: _Read, at: datetime | None, since: datetime, now: datetime, what: str, reason: str | None
) -> bool:
    """True if an event is dated and inside the window. One with no date, or dated after now, is
    counted on ``found`` and left out; one from before the window is noted if it is trouble."""
    if at is None:
        found.undated += 1
        return False
    if at > now + _SKEW:
        found.after_now += 1
        return False
    if at < since:
        # Only the hour before the window is evidence that a run began earlier: an older failure
        # of the same kind is another run, or the same one with a quiet hour in between.
        if TIERS.get(what) == "trouble" and at >= since - LOOKBACK:
            found.before.add((what, _reason_key(reason)))
        return False
    return True


async def _sabnzbd(context: ToolContext, instance: str, since: datetime, now: datetime) -> _Read:
    found = _Read()
    page = await sabnzbd.history(context, sabnzbd.HistoryInput(instance=instance, limit=PAGE))
    found.requests = 1
    found.checked = page.returned
    last_in_window = False
    for job in page.items:
        at = moment(job.completed)
        state = (job.state or "").casefold()
        if state == "failed":
            what = "download_failed"
        elif state == "completed":
            what = "downloaded"
        else:
            continue
        if at is not None and at <= now + _SKEW:
            last_in_window = at >= since
        if not _dated(found, at, since, now, what, job.error):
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
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
# Read a little before the window, only to say that a run of failures began before it.
LOOKBACK: Final = timedelta(hours=1)
_SKEW: Final = timedelta(minutes=2)  # a clock a little ahead is not an event from the future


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


_KEPT_UP: Final = frozenset({"always", "unless-stopped"})  # Docker's restart policies for a service
_ENDED: Final = frozenset(
    {"container_stopped", "container_finished", "container_stopped_on_request"}
)
# The one rule for how a container's end counts, in the window and in "now": 143 (the stop signal)
# and 130 (interrupted) are a stop on request, 137 is a stop that was forced or a kill for memory,
# and Docker's own text cannot tell which. Only an inspected container's ``oom_killed`` does.
_ON_REQUEST: Final = frozenset({143, 130})
_FORCED: Final = 137


def _down(detail: docker.Detail) -> int | None:
    """Seconds from the end of a container's last run to its start, where both are known and the
    end came first."""
    ended, started = moment(detail.finished), moment(detail.started)
    if ended is None or started is None or ended >= started:
        return None
    return int((started - ended).total_seconds())


def _span_words(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    if seconds < 86_400:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min"
    return f"{seconds // 86_400} days {seconds % 86_400 // 3600} h"


def _meaning(code: int | None, out_of_memory: bool | None) -> str | None:
    """What an exit code means where that is certain: a memory kill whenever Docker says so (the
    code can be 1 as well as 137), else 137 is a kill; 143 is the stop signal."""
    if out_of_memory:
        return "out of memory"
    if code == 137:
        return "killed"
    if code == 143:
        return "asked to stop"
    return None


_PRIORITY: Final = {
    "container_stopped": 0,
    "container_restarting": 0,
    "container_restarted": 1,
    "container_finished": 2,
    # Made in the window: read after what ended badly or restarted.
    "container_new": 4,
}
# A container is started within seconds of its creation: more than this between the two, past
# the rounding of Docker's text, says it was started again.
_CREATION_SLACK: Final = 120.0
_UP: Final = re.compile(r"Up (?P<words>.+?)(?: \((?:Paused|healthy|unhealthy|health: starting)\))?")
_AGO: Final = re.compile(
    r"(?P<head>Exited|Restarting) \((?P<code>-?[0-9]{1,5})\) (?P<words>.+) ago"
)


@dataclass(frozen=True)
class _Seen:
    name: str | None
    ref: str | None  # what its details are asked by
    key: str  # which container it is, also where it has no ref
    handle: str | None
    what: str
    least: float
    most: float
    code: int | None = None
    # When it was created, if that was inside the window.
    created: datetime | None = None


def _timed(containers: Sequence[Any], now: datetime, since: datetime) -> list[_Seen]:
    """The containers that Docker's text says started, stopped or restarted inside the window, so
    far as a rounded text can say it: those whose least age is within it."""
    window = (now - since).total_seconds()
    found: list[_Seen] = []
    for index, c in enumerate(containers):
        key = c.ref or f"#{index}"
        text = unfenced(c.status)
        created = moment(c.created)
        new = created if created is not None and created >= since else None
        if c.state == "running" and (up := _UP.fullmatch(text)):
            span = docker_span(up["words"])
            if span and span[0] <= window:
                # One created inside the window whose uptime is about its age was only made, or
                # was restarted within minutes: its detail tells, and it is read after the rest.
                what = "container_restarted"
                if new is not None and span[1] + _CREATION_SLACK >= (now - new).total_seconds():
                    what = "container_new"
                found.append(_Seen(c.name, c.ref, key, c.handle, what, *span, created=new))
        elif c.state in ("exited", "dead", "restarting") and (ago := _AGO.fullmatch(text)):
            span = docker_span(ago["words"])
            if span and span[0] <= window:
                code = int(ago["code"])
                if ago["head"] == "Restarting":
                    what = "container_restarting"
                else:
                    # A one-shot job that ended well (a backup, a library run) is no trouble.
                    if code == 0:
                        what = "container_finished"
                    elif code in _ON_REQUEST:
                        what = "container_stopped_on_request"
                    else:
                        what = "container_stopped"
                found.append(
                    _Seen(c.name, c.ref, key, c.handle, what, *span, code=code, created=new)
                )
    # The most telling first, in case not all are inspected: what ended badly, then what was
    # restarted (whether Docker did it), then the rest; the most recent first within each.
    found.sort(key=lambda s: (_PRIORITY.get(s.what, 3), s.least))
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
    if snapshots.has_key():
        rows, whole = listing.listed
        found.present = _Present(
            frozenset(snapshots.name_code(instance, name) for name, _ in rows if name),
            frozenset(snapshots.ident_code(instance, ident) for _, ident in rows if ident),
            whole,
        )
    if listing.truncated:
        found.more = True
        found.why = "page_limit"
    for index, c in enumerate(listing.containers):
        # Which container: its id, or its row where there is nothing to ask for it by.
        which = c.ref or f"#{index}"
        created = moment(c.created)
        if created is not None and created >= since:
            found.events.append(
                _Event(
                    "docker",
                    instance,
                    "container_created",
                    created,
                    container=which,
                    handle=c.handle,
                    member=Member(
                        name=c.name,
                        at=_iso(created),
                        exact=True,
                        exit_code=None,
                        out_of_memory=None,
                        meaning=None,
                        restarts=None,
                        down_seconds=None,
                        created=None,
                    ),
                )
            )
        label = c.name or "?"
        if c.health == "unhealthy" and c.state == "running":
            born = (
                f", created {_short(_iso(created))[11:]}"
                if created is not None and created >= since
                else ""
            )
            found.unhealthy.append((0, 0.0, f"{label} (unhealthy{born})"))
        elif c.state in ("exited", "dead") and (ago := _AGO.fullmatch(unfenced(c.status))):
            span = docker_span(ago["words"])
            code = int(ago["code"])
            # Down from before the window: no event of it here, and nobody else says. A stop on
            # request (or a clean end) is no fault.
            if span and span[0] > (now - since).total_seconds() and code not in {0, *_ON_REQUEST}:
                if code == _FORCED:
                    said = "exit 137: stopped by force, or killed for memory"
                    found.unhealthy.append((2, span[0], f"{label} ({said}, {ago['words']} ago)"))
                else:
                    found.unhealthy.append(
                        (1, span[0], f"{label} (exit {code}, {ago['words']} ago)")
                    )
    candidates = _timed(listing.containers, now, since)
    exact: dict[int, docker.Detail] = {}
    limiter = anyio.CapacityLimiter(INSPECT_AT_ONCE)
    inspected = (
        [(i, s) for i, s in enumerate(candidates[:MAX_INSPECTED]) if s.ref] if exact_times else []
    )

    async def inspect(index: int, seen: _Seen, ask: Callable[[str], Awaitable[Any]]) -> None:
        async with limiter:
            found.requests += 1  # a failed or cut-off request was sent as well
            try:
                detail = await ask(seen.ref or "")
            except (ToolError, ServiceError, ValueError):
                return
            exact[index] = detail

    if inspected:
        try:
            async with docker.inspecting(context, instance) as ask:
                with anyio.move_on_after(INSPECT_SECONDS):
                    async with anyio.create_task_group() as group:
                        for index, seen in inspected:
                            group.start_soon(inspect, index, seen, ask)
        except (ToolError, ServiceError, ValueError):
            _log.warning("stack_timeline read no container detail of %s", instance, exc_info=True)

    def unread(index: int, seen: _Seen) -> None:
        found.not_inspected += 1
        if not exact_times:
            return
        if not seen.ref:
            found.no_ref += 1
            return
        if index >= MAX_INSPECTED:
            found.past_limit += 1
        elif index not in exact:  # cut by the time limit, or its request failed
            found.ask_again += 1

    merged: set[str] = set()
    for index, seen in enumerate(candidates):
        detail = exact.get(index)
        if seen.what == "container_new":
            # Made in the window, and its uptime is about its age: only its restart count says
            # whether it was restarted since. One that was not is only the creation above.
            if detail is None or detail.restart_count is None:
                unread(index, seen)
                continue
            if detail.restart_count == 0:
                continue
            seen = replace(seen, what="container_restarted")
        exact_at = None
        if detail is not None:
            exact_at = moment(
                detail.started if seen.what == "container_restarted" else detail.finished
            )
        if exact_at is not None and detail is not None:
            if exact_at < since:
                # Docker's text rounds: the container's own time says it was outside the window.
                continue
            what = seen.what
            if what == "container_finished" and unfenced(detail.restart_policy) in _KEPT_UP:
                # Exit 0 is no trouble for a job, but a service that should be running is down.
                what = "container_stopped"
            restarted_by_docker = (
                what == "container_restarted"
                and detail.restart_count is not None
                and detail.restart_count > 0
            )
            if restarted_by_docker:
                # Docker counts a restart only when it restarted a container that had ended (a
                # start by hand sets the count back): that is trouble, not a change.
                what = "container_restarted_by_docker"
            ended = seen.what in _ENDED
            member = Member(
                name=seen.name,
                at=_iso(exact_at),
                exact=True,
                exit_code=detail.exit_code if ended else None,
                out_of_memory=detail.oom_killed if ended else None,
                meaning=_meaning(detail.exit_code, detail.oom_killed) if ended else None,
                restarts=detail.restart_count if seen.what == "container_restarted" else None,
                down_seconds=_down(detail) if seen.what == "container_restarted" else None,
                created=None if seen.created is None else _iso(seen.created),
            )
            if what == "container_restarted" and detail.restart_count is None:
                unread(index, seen)
            found.events.append(
                _Event(
                    "docker",
                    instance,
                    what,
                    exact_at,
                    member=member,
                    container=seen.key,
                    handle=seen.handle,
                    # Its restarts all came after its creation, inside the window: it began here.
                    early=restarted_by_docker and seen.created is None,
                )
            )
            if seen.created is not None and TIERS[what] == "trouble":
                merged.add(seen.key)
            continue
        # No detail, or one with no time (Docker writes 0001-01-01 for one that never was): the
        # time of the text stands, marked about.
        middle = now - timedelta(seconds=(seen.least + seen.most) / 2)
        at = max(middle, since)
        member = Member(
            name=seen.name,
            at=_iso(at),
            exact=False,
            exit_code=seen.code if seen.what in _ENDED else None,
            out_of_memory=None,
            meaning=_meaning(seen.code, None) if seen.what in _ENDED else None,
            restarts=None,
            down_seconds=None,
            created=None if seen.created is None else _iso(seen.created),
        )
        found.events.append(
            _Event(
                "docker",
                instance,
                seen.what,
                at,
                approximate=True,
                member=member,
                container=seen.key,
                handle=seen.handle,
            )
        )
        if seen.created is not None and TIERS[seen.what] == "trouble":
            merged.add(seen.key)
        if seen.what == "container_restarted":
            unread(index, seen)
        found.why = found.why or "times_approximate"
    # A container created inside the window that then ended badly or was restarted by Docker is
    # one event, with its creation said in it, not trouble and a creation beside it.
    found.events = [
        e
        for e in found.events
        if not (e.what == "container_created" and e.container and e.container in merged)
    ]
    if not exact_times:
        # docker_container is switched off: no pointer may name it.
        for e in found.events:
            e.handle = None
    return found


# --- grouping -------------------------------------------------------------------------------------

_EVENT_ARGUMENT: Final[Mapping[str, str]] = {
    "download_failed": "downloadFailed",
    "download_ignored": "downloadIgnored",
    "import_incomplete": "albumImportIncomplete",
}


def _see(service: str, instance: str, what: str, since: str, events: Sequence[_Event]) -> str:
    if service == "docker":
        if len(events) == 1 and events[0].handle:
            return f"docker_container with instance={instance}, container={events[0].handle}"
        return f"docker_containers with instance={instance}"
    if service == "sabnzbd":
        failed = ", failed_only=true" if what == "download_failed" else ""
        return f"sabnzbd_history with instance={instance}{failed}"
    event = _EVENT_ARGUMENT.get(what)
    extra = f", event={event}" if event else ""
    return f"{service}_history with instance={instance}, since={since}{extra}"


def _group(
    events: Sequence[_Event],
    partly: Mapping[tuple[str, str], bool],
    since: str,
    before: set[tuple[str, str, str, str]],
) -> list[Group]:
    """One group per app, kind of event and, for failures, reason: each has its own first time,
    count and mark. An app with more than ``MAX_REASONS`` reasons for one kind of event keeps the
    most common as groups and joins the rest in one."""
    by: dict[tuple[str, str, str, str | None], list[_Event]] = {}
    for e in events:
        reason = _reason_key(e.reason) if e.what in _REASONED else None
        by.setdefault((e.service, e.instance, e.what, reason), []).append(e)

    def make(
        key: tuple[str, str, str, str | None],
        found: list[_Event],
        *,
        other: int = 0,
        earlier: bool = False,
    ) -> Group:
        service, instance, what, reason = key
        times = sorted(e.at for e in found if e.at is not None)
        members = sorted(
            (e.member for e in found if e.member is not None),
            key=lambda m: m.at or "",
            reverse=True,
        )
        tier = TIERS[what]
        codes = sorted({e.download for e in found if e.download})[:MAX_CODES]
        cut = partly.get((service, instance), False)
        because: Literal["seen_before", "older_not_read", "restart_count"] | None = None
        if tier == "trouble":
            if service != "docker" and earlier:
                because = "seen_before"
            elif service != "docker" and cut:
                because = "older_not_read"
            elif any(e.early for e in found):
                because = "restart_count"
        return Group(
            tier=tier,
            what=what,  # type: ignore[arg-type]
            kind=service,
            instance=instance,
            count=len(found),
            at_least=cut,
            first=_iso(times[0]) if times else None,
            last=_iso(times[-1]) if times else None,
            approximate=any(e.approximate for e in found),
            # Older events not read (a page limit) leave ``first`` no more than the oldest read.
            began_before=because is not None,
            began_before_because=because,
            members=members[:MAX_MEMBERS],
            members_not_shown=max(len(members) - MAX_MEMBERS, 0),
            reason=reason if other == 0 else None,
            other_reasons=other,
            downloads=codes if tier == "trouble" else [],
            see=_see(service, instance, what, since, found),
        )

    groups: list[Group] = []
    reasoned: dict[
        tuple[str, str, str], list[tuple[tuple[str, str, str, str | None], list[_Event]]]
    ]
    reasoned = {}
    for key, found in by.items():
        if key[3] is None:
            groups.append(make(key, found))
        else:
            reasoned.setdefault(key[:3], []).append((key, found))
    for kind_key, listed in reasoned.items():
        # Most common first, then the one that began first. The reason that began first of all is
        # always kept, whatever its count: it is the likeliest cause.
        def began(item: Any) -> tuple[datetime, str]:
            return min((e.at for e in item[1] if e.at is not None), default=_EPOCH), str(item[0][3])

        listed.sort(key=lambda item: (-len(item[1]), *began(item)))
        shown = listed[:MAX_REASONS]
        earliest = min(listed, key=began)
        if earliest not in shown:
            shown = [*shown[: MAX_REASONS - 1], earliest]
        for key, found in shown:
            groups.append(make(key, found, earlier=(*kind_key, key[3] or "") in before))
        rest = [item for item in listed if item not in shown]
        if rest:
            joined = [e for _, found in rest for e in found]
            earlier = any((*kind_key, key[3] or "") in before for key, _ in rest)
            groups.append(make((*kind_key, None), joined, other=len(rest), earlier=earlier))
    groups.sort(key=lambda g: (g.kind, g.instance, g.what, g.reason or ""))
    groups.sort(key=lambda g: g.last or "", reverse=True)
    # What began first comes first in trouble, where it is likelier the cause; the rest, newest.
    # A run that may have begun before the window sorts after the trouble that surely began in it.
    trouble = sorted(
        (g for g in groups if g.tier == "trouble"),
        key=lambda g: (g.began_before, g.first or g.last or ""),
    )
    rest_groups = sorted(
        (g for g in groups if g.tier != "trouble"), key=lambda g: _TIER_RANK[g.tier]
    )
    return trouble + rest_groups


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
            undated=0,
            after_now=0,
            not_inspected=0,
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
        undated=0,
        after_now=0,
        not_inspected=0,
        detail=detail,
    )


def _reads(kinds: Mapping[str, Any]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """What this tool may send: the history and container reads, and, for a look at any app, the
    probe, the warnings list and the places that ``stack_health`` sends (and no other request)."""
    merged: dict[str, list[str]] = {kind: list(names) for kind, names in READS}
    for name, kind in kinds.items():
        extra = (
            *kind.probe_requests,
            *kind.warning_requests,
            *kind.place_requests,
            *kind.roster_requests,
        )
        if extra:
            own = merged.setdefault(name, [])
            own.extend(rule for rule in extra if rule not in own)
    return tuple((kind, tuple(names)) for kind, names in merged.items())


async def _disks(
    store: snapshots.Snapshots,
    instances: Sequence[Instance],
    found: Mapping[tuple[str, str], tuple[object, SnapshotRow | None]],
    left_out: Collection[tuple[str, str]],
) -> tuple[list[DiskFree], int]:
    """The free space the latest look of each app read, from what is stored: no request. Left
    out: the apps in ``left_out`` (the storage tool switched off, or not read in this call), one
    marked as not having given its last look, and a look at another address than the app has
    now."""
    unanswered = await store.unanswered(list(found))
    # Without the key an address can't be told from another one, and then no figure is shown.
    if unanswered is None or not snapshots.has_key():
        return [], 0
    addresses = {(i.kind, i.name): snapshots.code(i.url or "") for i in instances}
    latest = {
        key: row
        for key, (_, row) in found.items()
        if row is not None
        and key not in left_out
        and key not in unanswered
        and row.address == addresses[key]
    }
    disks = []
    for disk in snapshots.free_space(latest):
        disks.append(
            DiskFree(
                apps=[f"{kind} {name}" for kind, name in disk.apps],
                free_bytes=disk.free,
                probably_one_disk=disk.places > 1,
                at=_iso(datetime.fromtimestamp(disk.taken, tz=UTC)),
                see=f"{disk.apps[0][0]}_storage",
            )
        )
    return disks[:MAX_FREE], max(len(disks) - MAX_FREE, 0)


async def _compare(
    sources: StackSources,
    instances: Sequence[Instance],
    since: datetime,
    now: datetime,
    taken: tuple[int, list[str]],
    allowed: Tools,
    failed: set[tuple[str, str]],
    current: Mapping[str, _Present],
) -> tuple[
    list[AppChange],
    tuple[int, int],
    list[SpaceDrop],
    Looks,
    str,
    tuple[list[DiskFree], int],
    tuple[list[RemovedContainers], tuple[_Compared, ...]],
]:
    """What differs in the apps' versions, warnings and answering, from the snapshots; never
    raises: a database that cannot be read is said, not hidden."""
    store = sources.snapshots()
    if store is None:
        return [], (0, 0), [], Looks(state="off", compared=0), NOT_COMPARED_OFF, ([], 0), ([], ())
    found = await store.looks([(i.kind, i.name) for i in instances], since.timestamp())
    if found is None:
        unavailable = Looks(state="unavailable", compared=0)
        return [], (0, 0), [], unavailable, NOT_COMPARED_UNREAD, ([], 0), ([], ())
    # An app whose storage tool is switched off shows no figure of its disks anywhere.
    hidden = {key for key in found if not allowed.is_enabled(f"{key[0]}_storage")}
    result = snapshots.compare(found, since=since.timestamp(), now=now.timestamp(), no_space=hidden)
    changes = [
        AppChange(
            kind=c.kind,
            instance=c.instance,
            what=c.what,
            before=c.before,
            after=c.after,
            count=c.count,
            earlier=_iso(datetime.fromtimestamp(c.earlier, tz=UTC)),
            later=_iso(datetime.fromtimestamp(c.later, tz=UTC)),
            earlier_minutes_before_since=max(round((since.timestamp() - c.earlier) / 60), 0),
        )
        for c in sorted(result.changes, key=lambda c: _CHANGE_ORDER.index(c.what))
    ]
    # A first look is one with none before it at all: one inside the window is a look already.
    fresh = [
        key
        for key, (earlier, latest) in found.items()
        if earlier is None and latest is not None and latest.taken >= now.timestamp() - 60
    ]
    older = await store.looks(fresh, now.timestamp() - 60) if fresh else {}
    first = sum(1 for key in fresh if older is not None and older[key][0] is None)
    looks = Looks(
        state="compared",
        compared=len(result.compared),
        space_compared=len(result.space_compared),
        versions_compared=result.versions_compared,
        warnings_compared=result.warnings_compared,
        down_at_both=[f"{kind} {name}" for kind, name in result.down_at_both],
        taken=taken[0],
        first_looks=min(first, taken[0]),
        changes=dict(Counter(c.what for c in changes)),
        not_taken=[f"{name}" for name in taken[1]],
        skipped=[
            NotCompared(why=why, instances=[f"{kind} {name}" for kind, name in names])
            for why, names in result.skipped.items()
        ],
    )
    drops = [
        SpaceDrop(
            apps=[f"{kind} {name}" for kind, name in d.apps],
            before_bytes=d.before,
            after_bytes=d.after,
            down_bytes=d.before - d.after,
            earlier=_iso(datetime.fromtimestamp(d.earlier, tz=UTC)),
            later=_iso(datetime.fromtimestamp(d.later, tz=UTC)),
            see=f"{d.apps[0][0]}_storage",
            probably_one_disk=d.places > 1,
        )
        for d in result.space
    ]
    removed = _removals(instances, found, since, now, allowed, current)
    return (
        changes[:MAX_CHANGES],
        (max(len(changes) - MAX_CHANGES, 0), max(len(drops) - MAX_CHANGES, 0)),
        drops[:MAX_CHANGES],
        looks,
        _not_compared(result.space_compared, hidden, instances, allowed, removed[1]),
        await _disks(store, instances, found, hidden | failed),
        removed,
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
            "sonarr": lambda c, i: _arr(sonarr, "sonarr")(c, i, since, now),
            "radarr": lambda c, i: _arr(radarr, "radarr")(c, i, since, now),
            "lidarr": lambda c, i: _arr(lidarr, "lidarr")(c, i, since, now),
            "sabnzbd": lambda c, i: _sabnzbd(c, i, since, now),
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
                        undated=0,
                        after_now=0,
                        not_inspected=0,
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
                    undated=read.undated,
                    after_now=read.after_now,
                    not_inspected=read.not_inspected,
                    detail=None,
                ),
                read,
            )

        taken: tuple[int, list[str]] = (0, [])
        store = sources.snapshots()

        async def looking() -> None:
            # Beside the reads above, and in a limit of its own: a look is taken only for an app
            # whose last look is 6 hours old or more, with the probe and the warnings (and, for
            # Sonarr, Radarr and Lidarr, the root folders) that stack_health reads.
            nonlocal taken
            if store is None or not enabled:
                return
            try:
                taken = await probe_for_looks(
                    context, enabled, sources.kinds, store, LOOK_SECONDS, allowed
                )
            except Exception:  # noqa: BLE001 - a look that fails must not cost the answer
                _log.exception("looks at the apps were not taken")

        async with anyio.create_task_group() as group:
            group.start_soon(looking)
            for index, i in enumerate(asked):
                group.start_soon(one, index, i.kind, i.name)
        results = [r for r in slots if r is not None]
        events = [e for _, read in results if read is not None for e in read.events]
        partly = {
            (s.kind, s.instance): read.more for s, read in results if read is not None and read.more
        }
        before = {
            (s.kind, s.instance, what, reason)
            for s, read in results
            if read is not None
            for what, reason in read.before
        }
        everything = _group(events, partly, since_iso, before)
        page = everything[arguments.offset : arguments.offset + arguments.limit]
        # Unhealthy and running first, then those that ended with an error (the latest first), then
        # the forced stops: an old stop never pushes out a fault that is there now.
        down = sorted(
            (item, s.instance) for s, read in results if read is not None for item in read.unhealthy
        )
        unhealthy: dict[str, list[str]] = {}
        for (_rank, _age, label), where in down[:MAX_NOW]:
            unhealthy.setdefault(where, []).append(label)
        shown_names = len(down)
        left: Counter[str] = Counter(i.kind for i in enabled if i.kind not in ASKED_KINDS)
        by_reason: dict[str, dict[str, int]] = {}
        for kind, n in sorted(left.items()):
            by_reason.setdefault(NOT_ASKED.get(kind, "not_read"), {})[kind] = n
        not_asked = {
            why: NotAsked(kinds=list(kinds), instances=sum(kinds.values()))
            for why, kinds in by_reason.items()
        }
        # Asked in this call and not read: nothing older is said of their disks.
        failed = {
            (s.kind, s.instance)
            for s, _ in results
            if s.state == "not_read" and s.why != "switched_off"
        }
        # The containers this call has listed: none of them is removed, whatever a look says.
        current = {
            s.instance: read.present
            for s, read in results
            if s.kind == "docker" and read is not None and read.present is not None
        }
        shown, hidden, drops, looks, not_compared, (disks, more_disks), removed = await _compare(
            sources, enabled, since, now, taken, allowed, failed, current
        )
        answer = StackTimeline(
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
            app_changes=shown,
            space_drops=drops,
            app_changes_not_shown=hidden[0],
            space_drops_not_shown=hidden[1],
            looks=looks,
            not_compared=not_compared,
            free_space=disks,
            free_space_not_shown=more_disks,
            removed_containers=removed[0],
        )
        answer._removals = removed[1]
        answer._ask_again = sum(read.ask_again for _, read in results if read is not None)
        answer._logs_on = allowed.is_enabled("docker_logs")
        answer._past_limit = sum(read.past_limit for _, read in results if read is not None)
        answer._no_ref = sum(read.no_ref for _, read in results if read is not None)
        return answer

    return ToolSpec(
        name="stack_timeline",
        title="What happened since",
        description=(
            "What happened since a time (default 24 hours): failed downloads and imports, "
            "stopped, restarted or removed containers, successes as counts. Trouble "
            "comes first, oldest first, since the first failure is the likelier cause; one group "
            "per app and reason. Reads Docker and the history of Sonarr, Radarr, Lidarr and "
            "SABnzbd. A changed or older version, new or gone warnings and an app that stopped "
            "answering come from snapshots stack_health keeps (`app_changes`, `looks`). "
            "`sources` and `not_asked` say what was not read. For how it is now, use "
            "stack_health."
        ),
        service="stack",
        input_model=TimelineInput,
        output_model=StackTimeline,
        run=run,
        reads=_reads(sources.kinds),
    )


__all__ = ["READS", "StackTimeline", "TimelineInput", "docker_span", "stack_timeline_tool"]
