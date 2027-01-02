"""Tools that span the stack. ``stack_health``: every instance's state and MCParr's own messages."""

from __future__ import annotations

import logging
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import Any, Final, Literal, Self

import anyio
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

from mcparr import __version__, reasons
from mcparr.config import Instance, Tools
from mcparr.files import read_in_thread
from mcparr.health import Health, HealthMessage, Severity
from mcparr.installed import installed_version
from mcparr.kinds.base import (
    AppWarning,
    Listed,
    Place,
    Probe,
    ProbeFunction,
    ServiceKind,
    WarningsFunction,
    clean_version,
)
from mcparr.kinds.common import InstanceName, word
from mcparr.kinds.common import text as masked_text
from mcparr.outbound.client import (
    LoginConfiguration,
    LoginPaused,
    LoginWithheld,
    ServiceClient,
    ServiceError,
)
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety.masker import mask_text
from mcparr.safety.own import quoted_name, without_own_user_names
from mcparr.safety.redact import REDACTED, current_held, holding
from mcparr.safety.shown import reading_as
from mcparr.setup_gaps import SetupGap, setup_gaps
from mcparr.snapshots import Look, Snapshots
from mcparr.tools.registry import (
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnknownInstance,
)
from mcparr.words import counted

_log = logging.getLogger("mcparr.tools.stack")

PROBE_DEADLINE_SECONDS = 15.0
# What an instance's state says when the answer is not the app's: the tools' words, and where the
# fault usually is (#506).
NOT_THE_APPS: Final = (
    "the answer is not in the expected shape: is the address right, or is a login page or a "
    "proxy in front of the app?"
)
# Once the probe has answered, an app's own list has this long more at most (#450).
WARNINGS_SECONDS: Final = 3.0
# What stack_health says of an app's own warnings (#450): at most this many per app, each cut to
# this many characters; the rest is counted, and the app's status tool shows all of them.
MAX_REPORTED: Final = 5
REPORTED_LENGTH: Final = 200
INSTALL_READ_SECONDS = 2.0
# Held while a read of the installed version runs, an abandoned one included (#315).
_install_read = threading.Lock()
# How the call being run came: ``http`` or ``stdio``. The service sets it for each call; it is None
# where a tool runs outside a call (the interface's own checks), and ``stack_health`` then says
# nothing of it.
CALL_TRANSPORT: Final[ContextVar[Literal["http", "stdio"] | None]] = ContextVar(
    "mcparr_call_transport", default=None
)
# Why the caller of a call of ``stack_health`` is not offered a change tool for some or all of the
# changes that are switched on (#680): its token's level, the default token, or stdio, and whether
# what the level does not allow is a search or an approval, which is said in its own words. The
# service sets it for each call; None where there is nothing to say.
type ChangesWithheld = Literal["token_level", "default_token", "stdio"]
CALL_CHANGES: Final[ContextVar[tuple[ChangesWithheld, bool] | None]] = ContextVar(
    "mcparr_call_changes", default=None
)
_SEARCH_WITHHELD: Final = "Searching or approving needs a token at Read, write and search."
_WITHHELD: Final[Mapping[ChangesWithheld, str]] = {
    "token_level": "Changes are switched on, but this token's level allows none of them, so no "
    "tool for making changes is offered. To use one, set the token's Level under Settings, "
    "Access in MCParr, then reconnect.",
    "default_token": "Changes are switched on, but this token always stays read-only, so no tool "
    "for making changes is offered. To make changes, connect with another token and set its "
    "Level under Settings, Access in MCParr.",
    "stdio": "Changes are switched on, but MCParr makes none over stdio, so no tool for making "
    "them is offered. To make changes, connect over HTTP with a token and set its Level under "
    "Settings, Access in MCParr.",
}
# Where a call of ``stack_health`` collects what each probe gave, for the snapshots (#537).
# The instances whose places are read in this call: those whose last look is six hours old.
_DUE: ContextVar[frozenset[tuple[str, str]] | None] = ContextVar("mcparr_health_due", default=None)
PLACES_SECONDS: Final = 3.0
# The settings' tool list for the looks of this call: a list whose tool is off is not read.
_TOOLS: ContextVar[Tools | None] = ContextVar("mcparr_health_tools", default=None)
_LOOKS: ContextVar[list[Look] | None] = ContextVar("mcparr_health_looks", default=None)
# The health message that says the MCParr installed on disk is not the one running (#319).
INSTALL_HEALTH_KEY: Final = "install"


class _Busy(Enum):
    """Another read of the installed version was still running, so none was made."""

    BUSY = "busy"


BUSY: Final = _Busy.BUSY

type State = Literal["ok", "unreachable", "error", "not_confirmed", "disabled", "file_source"]


class ReportedItem(ToolItem):
    level: Literal["warning", "error"]
    source: str | None = None
    message: str | None = None


class Reported(ToolItem):
    """What an app says about itself in its own health list (#450). ``read`` is False when the list
    could not be read, and the counts then say nothing. ``more`` is how many of the ``warnings`` and
    ``errors`` are not in ``items``; ``see`` is the tool that shows the whole list."""

    read: bool
    warnings: int = 0
    errors: int = 0
    items: list[ReportedItem] = Field(default_factory=list)
    more: int = 0
    see: str


class Incomplete(ToolItem):
    """A tool of an instance that cannot be used until an option is filled in (#479). The instance
    works: this is no state and no warning of the app."""

    tool: str
    option: str
    message: str


class InstanceHealth(ToolItem):
    instance: str
    kind: str
    state: State
    version: str | None = None
    detail: str | None = None
    # What its operator calls it (``Radarr UHD``), beside the id above; null where none is set.
    friendly_name: str | None = None
    # None for a kind that keeps no such list, or an app that was not reached.
    reported: Reported | None = None
    # Tools that are switched on and cannot work yet for want of an option, whatever the state.
    incomplete: list[Incomplete] = Field(default_factory=list)


class Message(ToolItem):
    severity: Literal["warning", "error"]
    message: str


def _has_problem(item: InstanceHealth) -> bool:
    """An instance that is not well, or says it is not, or is not set up: the last to go from an
    answer that is cut to fit (#532). A disabled one was switched off on purpose (#696)."""
    reported = item.reported
    return (
        item.state not in {"ok", "file_source", "disabled"}
        or bool(item.incomplete)
        or (reported is not None and (not reported.read or reported.warnings + reported.errors > 0))
    )


# How many of an app's own warnings an answer that is too long keeps, by step (see ``squeeze``).
_KEPT_REPORTED: Final = (3, 1, 0)


class StackHealth(ToolOutput):
    cut_field = "instances"
    hidden_fields = ("searches_withheld",)

    mcparr_version: str
    installed_version: str | None = None
    transport: Literal["http", "stdio"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="How this MCParr was reached: http, or stdio, a process the client started "
        "on its own computer, which reads the instances, tool switches and masking of that "
        "computer's own data directory. Another MCParr, reached the other way, may offer other "
        "tools",
    )
    tools_switched_off: int = Field(
        default=0,
        description="How many tools of the apps that have an enabled instance are switched off "
        "in the settings, so they are not offered; a tool of an app with no instance is not "
        "counted. Counted over every instance, also when the call asked for one",
    )
    # Spelled out, so that the schema holds the values in place, as for ``transport``.
    changes_withheld: Literal["token_level", "default_token", "stdio"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Set when this caller is offered no tool for any change switched on, or none "
        "for a search or approval that is on: token_level (the token's level allows none, or no "
        "search or approval), default_token (that token always stays read-only) or stdio (no "
        "change is made over stdio)",
    )
    # Which of the two notes on ``token_level`` applies. Kept while the result is cleaned and cut,
    # and no field of the answer or its schema.
    searches_withheld: SkipJsonSchema[bool] = Field(default=False, exclude_if=lambda one: not one)
    instances: list[InstanceHealth]
    messages: list[Message]
    only: str | None = Field(
        default=None,
        description="Set when the call asked for one instance or one kind, as 'instance s03' or "
        "'kind radarr': the counts then cover only those, and the others were not checked",
    )
    not_checked: int = Field(
        default=0,
        description="How many other instances were not checked, because the call asked for one "
        "instance or one kind; 0 for a call with no arguments",
    )
    not_shown_with_problem: list[str] = Field(
        default_factory=list,
        description="The instances with a problem that are not shown, to keep the answer short "
        "enough for a client, by kind and name; only where there are more of them than fit. "
        "The instance's own status tool shows each",
    )
    not_shown_well: list[str] = Field(
        default_factory=list,
        description="The instances that are well or disabled and are not shown, to keep the "
        "answer short enough for a client, by kind and name. Those with a problem are left "
        "until last",
    )

    def first(self, count: int) -> Self:
        """Only ``count`` instances, those with a problem first: one that is well is not shown
        before one that is not, and each one not shown is named, those with a problem apart."""
        order = sorted(
            range(len(self.instances)), key=lambda n: (not _has_problem(self.instances[n]), n)
        )
        keep = set(order[:count])
        kept = [item for n, item in enumerate(self.instances) if n in keep]
        sick: list[str] = []
        well: list[str] = []
        for n, item in enumerate(self.instances):
            if n not in keep:
                (sick if _has_problem(item) else well).append(f"{item.kind} {item.instance}")
        shorter = self.model_copy(
            update={
                "instances": kept,
                "not_shown_with_problem": [*self.not_shown_with_problem, *sick],
                "not_shown_well": [*self.not_shown_well, *well],
            }
        )
        shorter._uncut = self.whole()
        return shorter

    def squeeze(self, step: int) -> tuple[Self, str] | None:
        """Fewer of each app's own warnings (3, then 1, then none), counted in ``more``, before an
        instance is not shown: an app's status tool shows them all."""
        if step > len(_KEPT_REPORTED):
            return None
        keep = _KEPT_REPORTED[step - 1]
        shortened: list[InstanceHealth] = []
        for item in self.instances:
            reported = item.reported
            if reported is None or len(reported.items) <= keep:
                shortened.append(item)
                continue
            gone = len(reported.items) - keep
            reported = reported.model_copy(
                update={"items": reported.items[:keep], "more": reported.more + gone}
            )
            shortened.append(item.model_copy(update={"reported": reported}))
        smaller = self.model_copy(update={"instances": shortened})
        smaller._uncut = self.whole()
        words = "none" if keep == 0 else f"at most {keep}"
        return (
            smaller,
            f"Each app's own warnings are shortened to {words} each, to keep the answer short "
            "enough for a client; the app's status tool shows them all.",
        )

    def own_notes(self) -> list[str]:
        """How MCParr was reached, how many tools are switched off and why no change tool is
        offered, as the text writes it and ``notes`` holds it for a client that reads the
        structured part alone; empty where there is nothing to say."""
        said: list[str] = []
        if self.transport == "stdio":
            said.append("Reached over stdio, with the settings of the computer it runs on.")
        elif self.transport == "http":
            said.append("Reached over HTTP.")
        if self.tools_switched_off:
            are, they = ("is", "it is") if self.tools_switched_off == 1 else ("are", "they are")
            said.append(
                f"{counted(self.tools_switched_off, 'tool')} of the apps set up here {are} "
                f"switched off in the settings, so {they} not offered."
            )
        if self.changes_withheld is not None:
            searches = self.searches_withheld
            said.append(_SEARCH_WITHHELD if searches else _WITHHELD[self.changes_withheld])
        return said

    def text(self) -> str:
        whole = self.whole()
        # An app's own list is kept only for an app whose state is ok (see ``_probe``).
        reporting = sum(
            1
            for i in whole.instances
            if i.reported is not None
            and i.reported.read
            and i.reported.warnings + i.reported.errors
        )
        unread = sum(1 for i in whole.instances if i.reported is not None and not i.reported.read)
        healthy = sum(
            1
            for i in whole.instances
            if i.state in {"ok", "file_source"}
            and (
                i.reported is None
                or (i.reported.read and not i.reported.warnings + i.reported.errors)
            )
        )
        # A disabled instance is not checked, so it is named beside the total, not in it (#696).
        disabled = {f"{i.kind} {i.instance}" for i in whole.instances if i.state == "disabled"}
        enabled = len(whole.instances) - len(disabled)
        if disabled and not enabled:
            none = "No" if self.only is None else "no"
            head = f"{none} instances checked, {len(disabled)} disabled; "
        else:
            beside = f", {len(disabled)} disabled" if disabled else ""
            head = f"{healthy} of {enabled} instances healthy{beside}; "
        if self.only is not None:
            head = f"Only {self.only} was asked for: {head}"
        if reporting:
            head += f"{reporting} ok but reporting warnings or errors of their own; "
        if unread:
            head += f"{unread} not fully checked (their own warnings could not be read); "
        first = head + counted(len(self.messages), "health message")
        if self.only is not None and self.not_checked:
            others = (
                "The other instance wasn't"
                if self.not_checked == 1
                else f"The other {self.not_checked} weren't"
            )
            first += f". {others} checked."
        lines = [first]
        lines.extend(self.own_notes())
        for item in self.instances:
            version = f" {item.version}" if item.version else ""
            detail = f" ({item.detail})" if item.detail else ""
            friendly = f' ("{quoted_name(item.friendly_name)}")' if item.friendly_name else ""
            lines.append(f"{item.kind} {item.instance}{friendly}: {item.state}{version}{detail}")
            lines.extend(f"  not set up: {gap.message}" for gap in item.incomplete)
            reported = item.reported
            if reported is None:
                continue
            if not reported.read:
                lines.append(f"  its own warnings were not read; {reported.see} shows them")
                continue
            if reported.warnings + reported.errors == 0:
                continue
            lines.append(
                f"  reports {counted(reported.warnings, 'warning')} and "
                f"{counted(reported.errors, 'error')}; "
                f"{reported.see} shows them"
            )
            lines.extend(
                f"  {r.level} {r.source or 'unnamed'}: {r.message or ''}" for r in reported.items
            )
            if reported.more:
                lines.append(f"  and {reported.more} more")
        if self.not_shown_with_problem:
            lines.append(f"not shown, with a problem: {', '.join(self.not_shown_with_problem)}")
        if self.not_shown_well:
            well = "well or disabled" if disabled.intersection(self.not_shown_well) else "well"
            lines.append(f"not shown, {well}: {', '.join(self.not_shown_well)}")
        lines.extend(f"{m.severity}: {m.message}" for m in self.messages)
        return "\n".join(lines)


class HealthInput(ToolInput):
    narrows = ("instance", "kind")

    instance: InstanceName | None = Field(
        default=None,
        description="Only this instance, by its name: how to read one that a long answer "
        "does not show",
    )
    kind: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9]{1,32}$",
        max_length=32,
        description="Only the instances of this kind, such as sonarr",
    )


@dataclass(frozen=True)
class StackSources:
    """What ``stack_health`` reads besides the tool context: instances, kinds, health messages, and
    the MCParr version installed on disk now."""

    instances: Callable[[], Sequence[Instance]]
    kinds: Mapping[str, ServiceKind]
    messages: Callable[[], list[HealthMessage]]
    installed_version: Callable[[], str | None] = installed_version
    # The tool allowlist, for the tools a kind cannot serve yet for want of an option (#479).
    tools: Callable[[], Tools] = Tools
    # Where a look at each app is kept (#537), or None while ``server.keep_snapshots`` is off.
    snapshots: Callable[[], Snapshots | None] = lambda: None


@dataclass(frozen=True)
class ProbeResult:
    state: State
    version: str | None = None
    detail: str | None = None
    # Why the probe failed, one word of mcparr.reasons.REASONS; None where it did not (#421).
    reason: str | None = None
    # What the app's own list held, as it wrote it; None if it was not asked for or not read.
    warnings: tuple[AppWarning, ...] | None = None
    # The app could not be reached and the log's line for that failure was written
    # (mcparr.outbound.down).
    logged_down: bool = False


async def run_probe(
    kind: ServiceKind, client: ServiceClient, name: str, *, warnings: bool = False
) -> ProbeResult:
    """Send ``kind``'s probe through ``client`` and close it; any failure is a result, not raised.

    Used by ``stack_health`` and the interface's Test button, so both behave the same. With
    ``warnings``, which only ``stack_health`` asks for, a kind that keeps a list of its own
    warnings has it read too, at the same time and inside the same deadline (#450). A list that
    cannot be read leaves the probe's result as it is.
    """
    if kind.probe is None:
        await client.aclose()
        return ProbeResult("error", detail="this kind is read from files", reason=reasons.INTERNAL)
    result: Probe | None = None
    detail: str | None = None
    state: State = "ok"
    read = _Read()
    reason: str | None = None
    logged_down = False
    try:
        with anyio.move_on_after(PROBE_DEADLINE_SECONDS):
            if warnings and kind.warnings is not None:
                await _probed_with_warnings(kind.probe, kind.warnings, client, name, read)
                result = read.probe
            else:
                result = await kind.probe(client)
        # The deadline fell while the list was still being read: the probe had answered.
        result = result if result is not None else read.probe
        if result is None:
            state, detail, reason = "unreachable", "timed out", reasons.TIMED_OUT
            # Its own end comes before the client's: ask whether it was still waiting for another
            # instance's login, in which case this app was never asked (#515).
            if (waited := client.waiting_error()) is not None:
                state, detail, reason = "error", waited.reason, reasons.WAITED
            else:
                logged_down = client.timed_out().down_said
    except ServiceError as error:
        # A withheld or paused login, or an account that cannot log in as it is, is a known state
        # of the instance, not a failure to reach it.
        known = error.status is not None or isinstance(
            error, LoginWithheld | LoginPaused | LoginConfiguration
        )
        state = "error" if known else "unreachable"
        detail = error.reason if error.status is None else f"{error.reason} (HTTP {error.status})"
        reason = error.code
        logged_down = error.down_said
    except (RequestNotAllowed, ValueError):
        state, detail, reason = "error", "unexpected response", reasons.INTERNAL
    except Exception as error:  # noqa: BLE001 - one odd instance must not hide the others
        _log.exception("probe of %s failed", name)
        # A ToolError of the kind (an answer not its own) has its word; any other is internal.
        state, detail, reason = "error", "unexpected response", reasons.of(error)
        if reason == reasons.UNEXPECTED_ANSWER:
            # An answer that is not the app's (#506): in the words its own tools use.
            detail = NOT_THE_APPS
    finally:
        with anyio.CancelScope(shield=True):
            await client.aclose()
    version = clean_version(result.version) if result is not None else None
    if result is not None and result.problem is not None:
        state, detail, reason = "error", result.problem, result.reason or reasons.INTERNAL
    elif result is not None and result.note is not None:
        detail = result.note
    return ProbeResult(
        state,
        version,
        detail,
        reason,
        None if read.warnings is None else tuple(read.warnings),
        logged_down,
    )


@dataclass
class _Read:
    """What a probe and a list read beside it have given so far: kept when the deadline falls
    between them, so an answered probe is not lost to a list that hangs."""

    probe: Probe | None = None
    error: Exception | None = None
    warnings: list[AppWarning] | None = None


def _level(error: Exception) -> int:
    """The level of a line about a read beside the probe: debug where the app could not be
    reached, which has its own line (:mod:`mcparr.outbound.down`)."""
    down = isinstance(error, ServiceError) and error.down is not None
    return logging.DEBUG if down else logging.WARNING


async def _probed_with_warnings(
    probe_with: ProbeFunction,
    warnings_with: WarningsFunction,
    client: ServiceClient,
    name: str,
    read: _Read,
) -> None:
    """The probe, and the app's own list beside it, into ``read``. The probe's error is raised as
    if it ran alone; the list's is not raised, and leaves ``read.warnings`` None."""

    listing_scope = anyio.CancelScope()

    async def probe() -> None:
        try:
            read.probe = await probe_with(client)
            listing_scope.deadline = min(
                listing_scope.deadline, anyio.current_time() + WARNINGS_SECONDS
            )
        except Exception as error:  # noqa: BLE001 - raised again below, outside the task group
            read.error = error
            group.cancel_scope.cancel()

    async def listing() -> None:
        try:
            with listing_scope:
                read.warnings = list(await warnings_with(client))
        except Exception as error:  # noqa: BLE001 - an unread list is a result, not a failure
            _log.log(
                _level(error),
                "the warnings of %s were not read (%s)",
                name,
                type(error).__name__,
            )

    async with anyio.create_task_group() as group:
        group.start_soon(probe)
        group.start_soon(listing)
    if read.error is not None:
        raise read.error


def _reported(kind: ServiceKind, found: tuple[AppWarning, ...] | None) -> Reported:
    """An app's own list as ``stack_health`` says it: counted in full, errors first, at most
    ``MAX_REPORTED`` of them shown, each text masked as the app's status tool masks it, under the
    setting of the app's kind, fenced and cut."""
    assert kind.warnings_tool is not None  # noqa: S101 - narrows the type
    if found is None:
        return Reported(read=False, see=kind.warnings_tool)
    ordered = sorted(found, key=lambda w: w.level != "error")
    with reading_as(kind.name):
        shown = [
            ReportedItem(
                level=w.level,
                source=word(w.source, max_length=80),
                message=masked_text(
                    kind.name, "health.message", w.text, max_length=REPORTED_LENGTH
                ),
            )
            for w in ordered[:MAX_REPORTED]
        ]
    return Reported(
        read=True,
        warnings=sum(1 for w in found if w.level == "warning"),
        errors=sum(1 for w in found if w.level == "error"),
        items=shown,
        more=max(0, len(ordered) - MAX_REPORTED),
        see=kind.warnings_tool,
    )


async def probe_instance(
    context: ToolContext, instance: Instance, kind: ServiceKind, *, warnings: bool = False
) -> ProbeResult:
    """One instance's state, as ``stack_health`` reports it, with the reason a probe failed.

    A switched-off instance and one read from files send nothing, and an instance whose address is
    not confirmed, or whose login was rejected before, sends no credential (R1). With ``warnings``,
    an app that keeps a list of its own has it read too (see :func:`run_probe`)."""
    if not instance.enabled:
        return ProbeResult("disabled")
    if kind.probe is None:
        return ProbeResult("file_source")
    try:
        client = context.client(instance.name)
    except ToolError as error:
        return ProbeResult("not_confirmed", detail=str(error), reason=reasons.NOT_CONFIRMED)
    return await run_probe(kind, client, instance.name, warnings=warnings)


def reported_by(instance: str, kind: ServiceKind, result: ProbeResult) -> Reported | None:
    """What the app says about itself, as ``stack_health`` and Home both show it: None for a kind
    that keeps no such list and for an app that is not ``ok`` (a list read beside a failed probe is
    not shown). A list that cannot be read, or shown, is ``read=False``: not fully checked."""
    if kind.warnings is None or result.state != "ok":
        return None
    assert kind.warnings_tool is not None  # noqa: S101 - set with ``warnings``
    try:
        return _reported(kind, result.warnings)
    except Exception:  # noqa: BLE001 - the app's own list must not fail the whole call
        _log.exception("the warnings of %s could not be shown", instance)
        return Reported(read=False, see=kind.warnings_tool)


async def _probe(context: ToolContext, instance: Instance, kind: ServiceKind) -> InstanceHealth:
    base: dict[str, Any] = {
        "instance": instance.name,
        "kind": instance.kind,
        "friendly_name": instance.friendly_name,
    }
    places: Sequence[Place] | None = None
    listed: Sequence[Listed] | None = None
    due = (instance.kind, instance.name) in (_DUE.get() or frozenset())
    tools = _TOOLS.get()
    roster = kind.roster
    if roster is not None and tools is not None and not tools.is_enabled(kind.roster_tool or ""):
        roster = None

    # A look is due: the places and the containers are read beside the probe, each in a limit of
    # its own, so a slow answer costs the probe nothing.
    async def read_places() -> None:
        nonlocal places
        places = await _read_for_look(context, instance, kind.places)

    async def read_roster() -> None:
        nonlocal listed
        listed = await _read_for_look(context, instance, roster)

    async with anyio.create_task_group() as group:
        if due and kind.places is not None:
            group.start_soon(read_places)
        if due and roster is not None:
            group.start_soon(read_roster)
        result = await probe_instance(context, instance, kind, warnings=True)
    health = InstanceHealth(
        **base,
        state=result.state,
        version=result.version,
        detail=result.detail,
        reported=reported_by(instance.name, kind, result),
    )
    taken = _LOOKS.get()
    if taken is not None and (found := _look(instance, health, result, places, listed)) is not None:
        taken.append(found)
    return health


def _look(
    instance: Instance,
    health: InstanceHealth,
    result: ProbeResult,
    places: Sequence[Place] | None,
    containers: Sequence[Listed] | None,
) -> Look | None:
    """What a snapshot keeps of a probe, or None where the app was not asked (switched off, not
    confirmed, read from files). Counts only where the app's own list was read; the warnings' raw
    texts go to :func:`mcparr.snapshots.row`, which keeps keyed codes of them and nothing else."""
    if health.state not in {"ok", "unreachable", "error"}:
        return None
    answered = health.state == "ok"
    reported = health.reported
    listed = answered and reported is not None and reported.read and result.warnings is not None
    texts = (
        [f"{w.level}\x00{w.source or ''}\x00{w.text or ''}" for w in result.warnings or ()]
        if listed
        else []
    )
    return Look(
        kind=instance.kind,
        instance=instance.name,
        address=instance.url,
        answered=answered,
        version=health.version if answered else None,
        warnings=reported.warnings if listed and reported is not None else None,
        errors=reported.errors if listed and reported is not None else None,
        texts=texts,
        places=tuple(places or ()) if answered else (),
        containers=containers if answered else None,
    )


async def _read_for_look[T](
    context: ToolContext, instance: Instance, read: Callable[[ServiceClient], Awaitable[T]] | None
) -> T | None:
    """What ``read`` gives of the app, or None if it could not be read in :data:`PLACES_SECONDS`:
    a look is then taken without it, and the answer is as it was."""
    assert read is not None  # noqa: S101 - narrows the type
    try:
        client = context.client(instance.name)
    except ToolError:
        return None
    try:
        with anyio.move_on_after(PLACES_SECONDS):
            return await read(client)
    except Exception as error:  # noqa: BLE001 - a look's extra, never the answer's
        _log.log(
            _level(error),
            "%s was not read for a look (%s)",
            instance.name,
            type(error).__name__,
        )
    finally:
        with anyio.CancelScope(shield=True):
            await client.aclose()
    return None


async def _look_at(
    context: ToolContext, instance: Instance, kind: ServiceKind, done: set[str]
) -> None:
    """Probe one instance for a look. ``done`` gets its name once the probe has ended: one that
    ends without a look was not asked (switched off, or not confirmed), which is no failure."""
    try:
        await _probe(context, instance, kind)
    except Exception:  # noqa: BLE001 - one odd instance must not stop the other looks
        _log.exception("a look at %s was not taken", instance.name)
    else:
        done.add(instance.name)


async def probe_for_looks(
    context: ToolContext,
    instances: Sequence[Instance],
    kinds: Mapping[str, ServiceKind],
    store: Snapshots,
    seconds: float,
    tools: Tools,
) -> tuple[int, list[str]]:
    """Take a look at each of ``instances`` whose last look is six hours old or older (or that has
    none): the probe, the app's own warnings and its places, as ``stack_health`` reads them, all
    through one shared function and the same allowed requests, in ``seconds`` at most. Returns how
    many looks were kept and the names of the instances that were due and gave none in time. An
    instance with a look younger than six hours is not asked for anything."""
    askable = [i for i in instances if kinds[i.kind].probe is not None and i.enabled]
    due = await store.due([(i.kind, i.name) for i in askable])
    chosen = [i for i in askable if (i.kind, i.name) in due]
    if not chosen:
        return 0, []
    looks: list[Look] = []
    done: set[str] = set()
    first = _LOOKS.set(looks)
    second = _DUE.set(frozenset(due))
    third = _TOOLS.set(tools)
    try:
        with anyio.move_on_after(seconds):
            async with anyio.create_task_group() as group:
                for instance in chosen:
                    group.start_soon(_look_at, context, instance, kinds[instance.kind], done)
    finally:
        _TOOLS.reset(third)
        _DUE.reset(second)
        _LOOKS.reset(first)
    got = {(look.kind, look.instance) for look in looks}
    missing = [i for i in chosen if (i.kind, i.name) not in got and i.name not in done]
    # What gave no look in time is noted, not left out: it is asked for again after an hour, not
    # at every call, and it is no change of the app (it says nothing of it).
    marks = [
        Look(i.kind, i.name, i.url, False, None, None, None, (), (), cut=True) for i in missing
    ]
    kept = await store.take(looks)
    await store.take(marks)
    return kept, [i.name for i in missing]


def _incomplete(gaps: Sequence[SetupGap]) -> dict[str, list[Incomplete]]:
    """The gaps of each instance, as ``stack_health`` returns them."""
    by_instance: dict[str, list[Incomplete]] = {}
    for gap in gaps:
        by_instance.setdefault(gap.instance, []).append(
            Incomplete(tool=gap.tool, option=gap.option, message=gap.message)
        )
    return by_instance


async def _installed(read: Callable[[], str | None]) -> str | _Busy | None:
    """The installed version, or None if it can't be read in time or isn't a version. The read runs
    in a worker thread, abandoned after ``INSTALL_READ_SECONDS``, so a hung disk holds neither this
    call nor the event loop. While a read is still running, abandoned or not, no other starts and
    this gives ``BUSY``, so ``stack_health`` and ``check_install`` together never hold more than one
    of the file reads the tools share. This check never fails its caller (R6), and the value is kept
    to a version's form, though it is MCParr's own."""
    if not _install_read.acquire(blocking=False):
        return BUSY
    # Whichever comes first frees the flag: the read when it ends, or this call if it never began.
    claim = threading.Lock()

    def guarded() -> str | None:
        if not claim.acquire(blocking=False):
            return None
        try:
            return read()
        finally:
            _install_read.release()

    value: str | None = None
    try:
        with anyio.move_on_after(INSTALL_READ_SECONDS):
            value = await read_in_thread(guarded)
    except OSError as error:
        _log.warning("the installed MCParr version could not be read (%s)", type(error).__name__)
        return None
    except Exception:  # noqa: BLE001 - an unreadable install must not hide the instances
        _log.exception("reading the installed MCParr version failed")
        return None
    finally:
        if claim.acquire(blocking=False):
            _install_read.release()
    return clean_version(value)


def stale_message(running: str, installed: str) -> str:
    return (
        f"MCParr {running} is running, but {installed} is installed: restart MCParr, or reconnect "
        "the MCP client that started it"
    )


async def check_install(health: Health, read: Callable[[], str | None] = installed_version) -> None:
    """Set the ``install`` health message when the MCParr installed on disk is not the one running,
    as ``stack_health`` says it, and clear it when they match or the install can't be read, which
    is unknown, not stale (#319). It reads as ``stack_health`` does, under the same flag; while
    another read is still running, it makes none and the message stands."""
    installed = await _installed(read)
    if installed is BUSY:
        return
    if installed is None or installed == __version__:
        health.clear(INSTALL_HEALTH_KEY)
    else:
        health.set(INSTALL_HEALTH_KEY, Severity.WARNING, stale_message(__version__, installed))


def stack_health_tool(sources: StackSources) -> ToolSpec:
    async def run(context: ToolContext, arguments: HealthInput) -> StackHealth:
        instances = list(sources.instances())
        everyone = len(instances)
        if arguments.instance is not None:
            instances = [i for i in instances if i.name == arguments.instance]
            if not instances:
                raise UnknownInstance(f"no enabled instance named {arguments.instance!r}")
        if arguments.kind is not None:
            found = [i for i in instances if i.kind == arguments.kind]
            if not found and arguments.instance is not None:
                raise UnknownInstance(
                    f"{arguments.instance!r} is not a {arguments.kind} instance: it is a "
                    f"{instances[0].kind} instance"
                )
            if not found:
                raise UnknownInstance(f"no enabled instance of the kind {arguments.kind!r}")
            instances = found
        only = None
        if arguments.instance is not None and arguments.kind is not None:
            only = f"instance {arguments.instance} (kind {arguments.kind})"
        elif arguments.instance is not None:
            only = f"instance {arguments.instance}"
        elif arguments.kind is not None:
            only = f"kind {arguments.kind}"
        results: list[InstanceHealth | None] = [None] * len(instances)
        looks: list[Look] = []
        reset = _LOOKS.set(looks)
        store = sources.snapshots()
        due = await store.due([(i.kind, i.name) for i in instances]) if store else set()
        reset_due = _DUE.set(frozenset(due))

        allowed = sources.tools()
        reset_tools = _TOOLS.set(allowed)
        gaps = _incomplete(setup_gaps(instances, sources.kinds, allowed))

        async def one(index: int, instance: Instance) -> None:
            probed = await _probe(context, instance, sources.kinds[instance.kind])
            update: dict[str, Any] = {"incomplete": gaps.get(instance.name, [])}
            reported = probed.reported
            if reported is not None and not allowed.is_enabled(reported.see):
                # The tool that shows the list is switched off: do not send the reader to it.
                update["reported"] = reported.model_copy(
                    update={"see": f"the app itself (its tool {reported.see} is switched off)"}
                )
            results[index] = probed.model_copy(update=update)

        try:
            async with anyio.create_task_group() as group:
                for index, instance in enumerate(instances):
                    group.start_soon(one, index, instance)
        finally:
            _LOOKS.reset(reset)
            _DUE.reset(reset_due)
            _TOOLS.reset(reset_tools)
        # A look at each app, of what these probes already gave: no other request, and never
        # a reason for this answer to fail.
        if store is not None and due:
            try:
                await store.take([k for k in looks if (k.kind, k.instance) in due])
            except Exception:  # noqa: BLE001 - a look that fails must not cost the answer
                _log.exception("a look at the apps was not kept")
        # Information is for the web interface alone: there is nothing in it to act on, and the
        # schema of this answer is the one every earlier token was given.
        held = [m for m in sources.messages() if m.severity is not Severity.INFO]
        installed = await _installed(sources.installed_version)
        # This call's own read says whether the install is stale; while another read runs, it
        # makes none, and the health message the last check set stands (#319).
        first = [m for m in held if m.key == INSTALL_HEALTH_KEY]
        if installed is BUSY:
            installed = None
        elif installed is not None and installed != __version__:
            stale = stale_message(__version__, installed)
            first = [HealthMessage(INSTALL_HEALTH_KEY, Severity.WARNING, stale)]
        else:
            first = []
        # MCParr writes these messages whole: a held user name that is an instance's name or a
        # kind's hides nothing in them, and every other held value still does (#517).
        own = {
            *sources.kinds,
            *(i.name for i in instances),
            *(i.friendly_name for i in instances if i.friendly_name),
        }
        current = current_held()
        with (
            holding(without_own_user_names(current, own)) if current is not None else nullcontext()
        ):
            messages = [
                Message(
                    severity="error" if m.severity == "error" else "warning",
                    message=mask_text(m.message, lines=True) or REDACTED,
                )
                for m in first + [m for m in held if m.key != INSTALL_HEALTH_KEY]
            ]
            # A friendly name is the operator's own text, not an app's, so it is not fenced. A
            # held user name that is the whole of it stays readable, as an instance's name does; one
            # inside a longer name, and any held password or key, is hidden (#468).
            named = [
                r.model_copy(update={"friendly_name": mask_text(r.friendly_name) or REDACTED})
                if r is not None and r.friendly_name is not None
                else r
                for r in results
            ]
        enabled_kinds = {i.kind for i in sources.instances() if i.enabled}
        switched_off = sum(
            1
            for name, kind in sources.kinds.items()
            if name in enabled_kinds
            for spec in kind.tools
            if not allowed.is_enabled(spec.name)
        )
        withheld, searches = CALL_CHANGES.get() or (None, False)
        return StackHealth(
            mcparr_version=__version__,
            installed_version=installed,
            transport=CALL_TRANSPORT.get(),
            tools_switched_off=switched_off,
            changes_withheld=withheld,
            searches_withheld=searches,
            instances=[r for r in named if r is not None],
            messages=messages,
            only=only,
            not_checked=everyone - len(instances) if only is not None else 0,
        )

    return ToolSpec(
        name="stack_health",
        title="Stack health",
        description=(
            "Every configured instance: reachable or not, its version, MCParr's own health "
            "messages, and whether the MCParr installed on disk is the one running. state says "
            "whether MCParr can read the app, not that the app is well: Sonarr, Radarr, Prowlarr "
            "and Bazarr also say how many warnings and errors they report about themselves, with "
            "the first few shortened (reported), and the tool that shows all of them. An app can "
            "be ok and report warnings. It covers reachability, version and those health checks "
            "only: it does not read queues, downloads, history, disk space, scheduled jobs or "
            'whether anything is playing, so "ok" does not say a download is moving or a '
            "library is up to date: ask the app's own tools for that. Sends each instance its "
            "status request and, for those "
            "apps, one request for the results of their last health checks, which starts no "
            "check. incomplete lists a tool that is switched on and cannot be used until an "
            "option of its instance is filled in (Calibre-Web's ingest folder, Docker's "
            "log_containers): the instance works, and its state and its own warnings are "
            "not affected. installed_version is null when the install can't "
            "be read, or was not read on this call because another read was in progress. "
            "transport says whether this MCParr was reached over http or stdio (a stdio process "
            "has the settings of its own computer, so another MCParr may offer other tools), and "
            "tools_switched_off counts the tools of apps that have an instance that are switched "
            "off in the settings, so not offered. For what happened since a time, not how it is "
            "now, use stack_timeline."
        ),
        service="stack",
        input_model=HealthInput,
        output_model=StackHealth,
        run=run,
    )
