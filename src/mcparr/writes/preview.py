"""The preview of a change: what an offered action answers when it is called without
``confirm_token``. What a call with the code does is in :mod:`mcparr.writes.confirm`, which
uses the steps here.

An action marked ``at_once`` that the owner lets run without a question gets no code and no
question either: its plan goes on to :meth:`~mcparr.writes.confirm.Confirms.at_once` in this same
call.

The call goes through these steps, and the first that says no ends it: the arguments are typed,
the instance is taken and the gate is asked, the preview limit counts the call, the guard looks at
the arguments, a change a person has to confirm ends here where the client cannot be asked, the
action plans, the one request the plan stands for is built and checked without sending, the limits
look at the target, and the preview is kept under a one-time code. The answer says in plain words
what would change. A change a person has to confirm gets no code: it goes on to
:mod:`mcparr.writes.person`, which asks in this same call.

Nothing here can change an app. The plan gets a context that reads with the action's
``plan_reads`` and nothing else, and this module has no write client: it does not import one.

Everything that reads or writes the disk, or waits for a lock, runs in a worker thread, in a pool
of its own, so that a held lock on the data directory does not hold up the calls that only read.
"""

from __future__ import annotations

import contextlib
import functools
import hmac
import json
import logging
import secrets
import time
import unicodedata
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import parse_qsl

import anyio
import anyio.to_thread
import mcp_types as types
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.context import ServerRequestContext
from pydantic import BaseModel, ValidationError
from starlette.requests import HTTPConnection

from mcparr import reasons
from mcparr.config import Instance
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.kinds.common import text as app_text
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.runtime import Runtime
from mcparr.safety import shown
from mcparr.safety.marker_guard import plain_markers
from mcparr.safety.masker import Literal as Sensitive
from mcparr.safety.masker import call_declared, declare_for_call
from mcparr.safety.redact import HeldSecrets, current_held, holding
from mcparr.tools.registry import ToolContext, ToolError, ToolInput
from mcparr.writes.classes import (
    MAX_ITEMS,
    Confirmer,
    PersonReason,
    Tier,
    allows,
    reason_sentences,
)
from mcparr.writes.elicit import (
    NEEDS_PERSON,
    ONE_AT_A_TIME,
    OWNER_MAY_DELEGATE,
    OWNER_MAY_LET_RUN,
    can_ask,
    session_of,
    with_way_out,
)
from mcparr.writes.guard import (
    CHECK_FAILED,
    GuardRefused,
    check_arguments,
    check_request,
    refused_names,
)
from mcparr.writes.journal import HELD_REMOVED, WITHHELD, Code, Entry, Journal
from mcparr.writes.lease import Lease
from mcparr.writes.limits import (
    Limit,
    Limits,
    Reason,
    Refusal,
    Subject,
    held_back,
    target_reference,
)
from mcparr.writes.settings import (
    ENDED_AT_LIMIT,
    Restarts,
    Tags,
    WriteSettings,
    ends_seen,
)
from mcparr.writes.spec import (
    FIELD_NAME,
    MAX_ITEM_CHARS,
    MAX_PARENT_CHARS,
    ActionSpec,
    ExpectedRequest,
    MediaServer,
    OwnerSetting,
    Plan,
    PlanRefused,
    person_reasons,
)
from mcparr.writes.tiers import caller_tier
from mcparr.writes.token import (
    MAX_ANSWER_BYTES,
    Binding,
    Issued,
    PreviewError,
    PreviewInvalid,
    PreviewStore,
    Replay,
    canonical,
    fingerprint,
)
from mcparr.writes.where import where
from mcparr.writes.words import alone, asked, bare, begun, field_words
from mcparr.writes.wrules import RoundTripRule, WriteList, WriteRule, build_write_request

if TYPE_CHECKING:
    from mcparr.service import McpService

MAX_REFUSAL_NAMES: Final = 20
_log = logging.getLogger("mcparr.writes.preview")

PLAN_SECONDS: Final = 30.0
# Rows that count for nothing (a refusal by the gate or a limit) that one token may add in an
# hour: a client that calls in a loop must not grow the journal. The rest are Activity only.
QUIET_ROWS_PER_HOUR: Final = 60
# Threads for the disk work of all previews together. A held lock keeps them, and no others.
THREADS: Final = 4
# How long a client of the plan may take to close.
CLOSE_SECONDS: Final = 5.0
# How long the gate waits for each of the journal's locks: a preview that another process's lock
# holds up is told no soon, and the calls queued behind it with it.
GATE_LOCK_SECONDS: Final = 2.0

HEALTH_LIMITS: Final = "writes:limits"
# stack_health gives every health message to every assistant: a fixed text.
LIMITS_MESSAGE: Final = (
    "MCParr's limits on changes could not be read or counted, so changes are refused; MCParr's "
    "log says why"
)

# What a refusal of a call with a code says. It cannot know what an earlier call with it did.
MAY_HAVE_SENT_BEFORE: Final = (
    "This call sent nothing. If you sent this code before, that call may have changed the app: "
    "look in the journal or the app before doing anything else."
)
NOTHING: Final = "Nothing was sent."
# What the answer kept for a repeat needs beside what the preview already says of the change: the
# outcome, MCParr's first and last lines and the marks of the JSON.
_KEPT_ROOM: Final = 2048
TOO_MANY_ITEMS: Final = (
    f"This change names more items than MCParr can show: at most {MAX_ITEMS}, and fewer where "
    f"their titles are long. Send fewer. {NOTHING}"
)
INTERNAL: Final = "internal error; nothing was sent"
NOT_HERE: Final = f"changes are not available on this server now. {NOTHING}"
NOT_FOR_CALLER: Final = f"this action is not available to this caller. {NOTHING}"
NOT_ON: Final = f"this action is not switched on for this instance. {NOTHING}"
TIME_LIMIT: Final = f"{ENDED_AT_LIMIT} {NOTHING}"
NO_SUCH_INSTANCE: Final = f"there is no enabled instance of that name for this action. {NOTHING}"
UNCONFIRMED: Final = (
    "the instance's credential is not yet confirmed for its URL; confirm it in MCParr's "
    f"interface. {NOTHING}"
)
LOCKED: Final = (
    "changes are not available: MCParr's journal takes no change now; MCParr's log and Home "
    f"page say why. {NOTHING}"
)
CHANGED: Final = f"MCParr's settings changed during this call; preview again. {NOTHING}"
LEVEL_CHANGED: Final = f"this caller's level changed during this call; preview again. {NOTHING}"
STOPPING: Final = "interrupted: MCParr is stopping"
UNSENDABLE: Final = (
    f"the change this preview shows cannot be sent safely, so there is no preview. {NOTHING}"
)
UNPREVIEWABLE: Final = f"This change cannot be previewed safely. {NOTHING}"
NOT_LISTED: Final = (
    "This change needs a person to confirm it. This program says it can show the question, but "
    "MCParr takes that from an older one only if its name is in writes.person_clients, a setting "
    f"of MCParr's owner. {NOTHING} The owner can add its name there, or use Claude Code, or the "
    "Code tab of Claude Desktop with MCParr added over HTTP."
)

# Why nobody can be asked through the client of a call, where no refusal says it.
NO_FORM_HERE: Final = (
    "A person can only be asked through a program that can show the question and gives its name. "
    "This one does not, so the change cannot be made through it. Use Claude Code, or the Code tab "
    "of Claude Desktop with MCParr added over HTTP."
)
NOT_LISTED_HERE: Final = (
    "This program says it can show the question, but MCParr takes that from an older one only if "
    "its name is in writes.person_clients, a setting of MCParr's owner, so the change cannot be "
    "made through it until the owner adds its name there. Claude Code, and the Code tab of Claude "
    "Desktop with MCParr added over HTTP, can also be used."
)

# What the assistant does next, as ``next_step`` in the structured answer: a client may read that
# part alone. MCParr's words only.
NEXT_PREVIEW: Final = (
    "Show this preview to the user and stop. Send the code only after the user has said yes to "
    "this preview: asking for the change was not yet that yes."
)
NEXT_DRY_RUN: Final = (
    "This was a dry run: nothing was sent and there is no code. If the user asked for the change "
    "itself, send the call without dry_run, show that preview and send its code only after a yes. "
    "Do not ask for a yes to this dry run."
)
NEXT_DRY_RUN_UNASKED: Final = "This was a dry run, so there is no code. Show it to the user."
NEXT_DRY_RUN_PERSON: Final = (
    "This was a dry run: nothing was sent. To make the change, send the call without dry_run: "
    "MCParr asks the user. Do not ask them yourself."
)
NEXT_DRY_RUN_AT_ONCE: Final = (
    "This was a dry run: nothing was sent. If the user asked for the change itself, send the call "
    "without dry_run. Do not ask them to confirm it."
)
NEXT_NO_CHANGE: Final = "It is already as asked: there is no code and nothing to send."
NEXT_NO_CHANGE_PERSON: Final = "It is already as asked: there is nothing to send."
# The refusals of a plan that are about one item of the call, so that the others of it are as
# free as they were. A closed list: any other refusal, and one added later, holds them all.
ABOUT_ONE_ITEM: Final = frozenset(
    {
        "already_queued",
        "no_server",
        "not_by_artist",
        "not_found",
        "not_in_series",
        "not_pending",
        "same_show",
        "special_episode",
        "target_mismatch",
        "uncertain_type",
        "words_hidden",
    }
)


@dataclass
class Call:
    """One call of an offered action, as the service hands it over, and what of it may be
    recorded: ``instance`` once it is a configured one, and ``guard_passed`` once the arguments
    hold neither a value MCParr holds nor the caller's token."""

    ctx: ServerRequestContext[Any]
    action: ActionSpec
    arguments: dict[str, Any] = field(repr=False)
    began: HeldSecrets = field(repr=False)
    client: str
    address: str | None
    token_id: str | None
    """The stable id of the caller's token, never its name."""
    instance: str | None = None
    guard_passed: bool = False
    in_turn: bool = False
    """A call with a code holds the preview's turn, so no earlier call with it sent anything."""
    approved: bool = False
    """Whether a person's yes was taken in this call."""
    at_once: bool = False
    """The change goes out in this call without a question, as the owner set."""
    together: object | None = None
    """Where the call named several items for an action that the owner lets run without a
    question, and no refusal about one of them (:data:`ABOUT_ONE_ITEM`) has come:
    :meth:`Limits.together`'s mark."""
    journaled: bool = False
    """The journal has the row for this call's use of its code."""
    so_far: str | None = field(default=None, repr=False)
    """What came of each request of a change that takes several, for a call that is cut off."""
    journal_busy: bool = False
    """The gate could not get the journal's lock, so no row about the refusal is waited for."""
    may_have_sent: Callable[[], bool] = lambda: False
    """Whether a request of this call may have left."""
    person: bool = False
    """A person is being asked about this call's change, or was."""
    deadline: anyio.CancelScope | None = None
    """The scope that ends this call when its time is over."""
    state: str | None = field(default=None, repr=False)
    """On 2026-07-28, the preview whose question this call answers, from the unsealed state."""
    responses: types.InputResponses | None = field(default=None, repr=False)

    @property
    def confirms(self) -> bool:
        return self.arguments.get("confirm_token") is not None

    @property
    def answers(self) -> bool:
        """Whether this call repeats one that was answered with a question to a person."""
        return self.state is not None


@dataclass(frozen=True)
class Reply:
    """The answer to a call. A refusal or an error has only ``text``; an answer has
    ``structured`` too."""

    outcome: str
    reason: str | None
    text: str
    structured: dict[str, Any] | None = None
    pending: types.InputRequiredResult | None = field(default=None, repr=False)
    """The question for the client, which then stands in place of the rest."""


@dataclass(frozen=True)
class Kept:
    """What a confirmation of a preview needs and the store does not give back."""

    issued: float
    fingerprint: str
    token_id: str
    tier: Tier
    client: str
    address: str | None
    tool: str
    instance: str
    action: ActionSpec = field(repr=False)
    identity: str = field(repr=False)
    # :func:`~mcparr.writes.settings.ends_seen` when it was made.
    ends: int


@dataclass(frozen=True)
class Gate:
    """What one call works with from its gate to its end: one runtime, and what was true of it."""

    runtime: Runtime = field(repr=False)
    tier: Tier
    token_id: str
    principal: str = field(repr=False)
    instance: str
    url: str = field(repr=False)
    credentials: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class ToAsk:
    """A previewed change that a person has to confirm."""

    gate: Gate
    arguments: ToolInput = field(repr=False)
    plan: Plan = field(repr=False)


@dataclass(frozen=True)
class ToSend(ToAsk):
    """A previewed change that the owner lets run without a question."""


class Stop(Exception):
    """The call ends with ``reply``."""

    def __init__(self, reply: Reply) -> None:
        super().__init__(reply.outcome)
        self.reply = reply


class Unmade(Stop):
    """MCParr will not make the change that was asked for, and no row says so yet: whoever
    catches it writes one (:meth:`Previews.recording`, or the end of a call with a code).
    ``why`` is MCParr's own sentence, without any text of the app."""

    def __init__(self, reply: Reply, why: str, *, passing: bool = False) -> None:
        super().__init__(reply)
        self.why = why
        # As :class:`PlanRefused` says it.
        self.passing = passing


def refused(text: str, reason: str = reasons.REFUSED) -> Stop:
    return Stop(Reply("refused", reason, text))


def unmade(text: str, why: str | None = None, *, passing: bool = False) -> Unmade:
    """:func:`refused` for a change that gets a row; ``why`` is the row's sentence where it is
    not the answer's."""
    reply = Reply("refused", reasons.REFUSED, text)
    return Unmade(reply, text if why is None else why, passing=passing)


class PlanContext:
    """What ``plan`` can reach: the reads of its action on the one instance of the preview, and
    of the owner's settings the tags and that instance's restarts alone (PRD rule R7), each only
    where the action names it, from the runtime the gate found. It has no sender, and it keeps
    every client it gave out, to close them."""

    def __init__(
        self,
        inner: ToolContext,
        kind: str,
        instance: str,
        writes: WriteSettings,
        named: frozenset[OwnerSetting],
        *,
        instances: Iterable[Instance] = (),
        media_kinds: Collection[str] = (),
        other_kinds: Collection[str] = (),
    ) -> None:
        # The enabled instances of the other kinds the action reads, by name.
        self._other = {i.name: i.kind for i in instances if i.enabled and i.kind in other_kinds}
        # The configured instances of the kinds whose tied server the action may read.
        self._media = {i.name: i for i in instances if i.kind in media_kinds}
        self._named = named
        self._inner = inner
        self._kind = kind
        self._instance = instance
        self._tags = writes.tags
        self._restarts = writes.docker.get(instance, Restarts())
        self.clients: list[ServiceClient] = []

    def instances(self, kind: str) -> list[str]:
        return [self._instance] if kind == self._kind else []

    def friendly_names(self, kind: str) -> dict[str, str]:
        names = self._inner.friendly_names(kind)
        return {name: value for name, value in names.items() if name in self.instances(kind)}

    def _only(self, instance: str) -> None:
        if instance != self._instance:
            raise ToolError("this preview reads one instance only")

    def client(self, instance: str) -> ServiceClient:
        self._only(instance)
        client = self._inner.client(instance)
        self.clients.append(client)
        return client

    def other_instances(self, kind: str) -> list[str]:
        return [name for name, found in self._other.items() if found == kind]

    def other_client(self, instance: str) -> ServiceClient:
        if instance not in self._other:
            raise ToolError("this action reads no such instance")
        client = self._inner.client(instance)
        self.clients.append(client)
        return client

    def options(self, instance: str) -> BaseModel:
        self._only(instance)
        return self._inner.options(instance)

    def _reads(self, setting: OwnerSetting) -> None:
        if setting not in self._named:
            raise ToolError(
                "this action does not name that setting in owner_settings, so it is not read"
            )

    def tags(self, instance: str) -> Tags:
        self._only(instance)
        self._reads(OwnerSetting.TAGS)
        return self._tags

    def restarts(self, instance: str) -> Restarts:
        self._only(instance)
        self._reads(OwnerSetting.RESTARTS)
        return self._restarts

    def media_server(self, container: str) -> MediaServer:
        """The tie is the previewed instance's own: no caller names the media server."""
        self._reads(OwnerSetting.RESTARTS)
        tied = self._restarts.media.get(container)
        found = None if tied is None else self._media.get(tied)
        if found is None:
            return MediaServer()
        if not found.enabled:
            return MediaServer(found.kind)
        client = self._inner.client(found.name)
        self.clients.append(client)
        return MediaServer(found.kind, client)

    async def close(self) -> None:
        """Close every client that was given out. A cancel does not cut this short."""
        with anyio.CancelScope(shield=True):
            for client in self.clients:
                with anyio.move_on_after(CLOSE_SECONDS):
                    try:
                        await client.aclose()
                    except Exception as error:  # noqa: BLE001 - the others are closed too
                        _log.warning("a client was not closed (%s)", type(error).__name__)


def _twice(items: list[Any]) -> bool:
    """Whether two items of a list are one: texts that differ in letter case, in the form of a
    character or in the space around them alone count as one, as an app may read them."""
    return len({_one_form(item) for item in items}) != len(items)


def _one_form(item: Any) -> Any:
    """A list's item as it is compared: an object by what each of its fields holds."""
    if isinstance(item, str):
        return unicodedata.normalize("NFKC", item).strip().casefold()
    if isinstance(item, dict):
        return tuple((name, _one_form(value)) for name, value in sorted(item.items()))
    return item


async def _nothing(_: Gate) -> None:
    return None


def may_delegate(action: ActionSpec, plan: Plan | None) -> bool:
    """Whether a refusal may say that the owner can give this change to the assistant. Never
    where the plan gives a reason: no setting lifts one."""
    return action.owner_may_delegate and not (plan is not None and person_reasons(action, plan))


def way_out(action: ActionSpec, plan: Plan | None, writes: WriteSettings) -> str | None:
    """What a refusal adds where nobody can be asked: how else the change can be made, and for
    a change of several things that sending them one at a time is no way."""
    if plan is not None and PersonReason.MANY in person_reasons(action, plan):
        return ONE_AT_A_TIME
    if not may_delegate(action, plan):
        return None
    if not action.at_once:
        return OWNER_MAY_DELEGATE
    # Already so where the owner chose it and only the limits hold it back.
    return None if writes.confirmer(action) is Confirmer.MODEL else OWNER_MAY_LET_RUN


def authorization_of(request: HTTPConnection) -> str | None:
    found = request.headers.getlist("authorization")
    return found[0] if len(found) == 1 else None


class Previews:
    """The previews of one server process."""

    def __init__(
        self,
        service: McpService,
        *,
        db: Database,
        health: Health,
        journal: Journal,
        lease: Lease,
        limits: Limits,
        store: PreviewStore,
    ) -> None:
        """It touches no disk."""
        self._service = service
        self.db = db
        self._health = health
        self._journal = journal
        self._lease = lease
        self._limits = limits
        self.store = store
        self.kept: dict[str, Kept] = {}
        self.plan_seconds = PLAN_SECONDS
        self.monotonic: Callable[[], float] = time.monotonic
        # Ends the parked questions that no answer can send, set by whoever asks them.
        self.end_voided: Callable[[Gate], Awaitable[None]] = _nothing
        self.pool = anyio.CapacityLimiter(THREADS)
        self._quiet: dict[str, deque[float]] = {}
        # Keys the digest of an instance's address and credential that a preview is bound to.
        self._origin_key = secrets.token_bytes(32)

    async def _thread[T](self, function: Callable[..., T], *args: object) -> T:
        """``function`` in a worker thread. A cancel does not wait for it."""
        return await anyio.to_thread.run_sync(
            function, *args, abandon_on_cancel=True, limiter=self.pool
        )

    # --- the call --------------------------------------------------------------------------------

    async def answer(self, call: Call) -> Reply | ToAsk:
        """The preview of ``call``, which has no code, what to ask a person about, or what to
        send at once (:class:`ToSend`). It raises only where the call is cancelled."""
        try:
            return await self._answer(call)
        except Stop as stop:
            return stop.reply
        except Exception as error:  # noqa: BLE001 - no exception text reaches a client or the log
            _log.error(
                "%s: a preview failed (%s at %s)",
                call.action.name,
                type(error).__name__,
                where(error),
            )
            return Reply("error", reasons.INTERNAL, INTERNAL)

    async def _answer(self, call: Call) -> Reply | ToAsk:
        arguments = self.typed(call)
        try:
            gate = await self.gate(call, arguments)
        except Exception:
            # A refusal of the gate about the app holds the items too. Before it knows the
            # app there is nothing to name them by.
            if call.instance is not None and call.token_id is not None:
                self._together(call, self._service.runtime, call.token_id, call.instance, arguments)
            raise
        subject = Subject(
            token_id=gate.token_id,
            tool=call.action.name,
            instance=gate.instance,
            action_class=call.action.cls,
            sends=1 if call.action.sends_each is None else call.action.sends_each.wanted(arguments),
        )
        # First of all, so that no refusal of this call from here on comes before it.
        self._together(call, gate.runtime, gate.token_id, gate.instance, arguments)
        # Before the guard: a refusal of the guard is a yes or a no about a guessed value, so it
        # uses up this budget like any preview.
        await self.limit(call, gate, self._limits.preview, subject)
        await self._guard_arguments(call, gate, arguments)
        async with self.recording(call, gate, arguments):
            return await self._previewed(call, gate, arguments)

    @contextlib.asynccontextmanager
    async def recording(self, call: Call, gate: Gate, arguments: ToolInput) -> AsyncIterator[None]:
        """Around a preview after its guard: the one place that writes the row of a change that
        is :class:`Unmade`. No code or question is out yet, so the row counts toward no limit."""
        try:
            yield
        except Unmade as stop:
            said = row_words(stop.why, arguments)
            await self.record(call, Reason.GATE, gate.token_id, gate.tier, said=said)
            raise

    async def _previewed(self, call: Call, gate: Gate, arguments: ToolInput) -> Reply | ToAsk:
        """:meth:`_answer` from the guard on."""
        confirmer = self.confirmer_of(call.action, gate.runtime, plan=None)
        dry_run = arguments.model_dump()["dry_run"]
        # Refused before anything is read, unless the plan may have a reason of its own: then
        # the answer has to give it, and may not offer the owner's way out.
        if confirmer is Confirmer.PERSON and not call.action.may_ask:
            self._askable(call, gate, dry_run=dry_run)
        plan = await self.plan(call, gate, arguments)
        try:
            state = fingerprint(plan)
        except PreviewError:
            raise unmade(UNPREVIEWABLE) from None
        confirmer = self.confirmer_of(call.action, gate.runtime, plan=plan)
        at_once = call.action.at_once and confirmer is Confirmer.MODEL
        if plan.no_change:
            self.still(call, gate)
            # Where nothing is left to send, neither has a code to speak of.
            person = at_once or confirmer is Confirmer.PERSON
            return self._shown(call, gate, plan, status="no_change", person=person)
        self._repeats_whole(call, gate.instance, plan)
        if confirmer is Confirmer.PERSON:
            self._askable(call, gate, dry_run=dry_run, plan=plan)
        identity = plan.target.identity
        if at_once and not dry_run:
            # A question that no answer can send any more does not stand in the way.
            await self.end_voided(gate)
        for one in each_of(call.action, plan):
            await self._guard_request(call, gate, one, state)
        await self.limit(
            call,
            gate,
            self._limits.confirm,
            Subject(
                token_id=gate.token_id,
                tool=call.action.name,
                instance=gate.instance,
                action_class=call.action.cls,
                identity=identity,
                parts=plan.parts,
                sends=len(each_of(call.action, plan)),
                unasked=at_once and not dry_run,
                asked=self._asked(call, gate.instance, arguments),
                **self._apart(call.action, plan),
            ),
            plan=plan,
            state=state,
        )
        # The last look: from here to the answer nothing is waited for, so no code is given for a
        # runtime that is gone.
        self.still(call, gate)
        if dry_run:
            person = confirmer is Confirmer.PERSON
            why = self.why_not_asked(call, gate) if person else None
            if why is not None:
                other = way_out(call.action, plan, gate.runtime.writes)
                if other == ONE_AT_A_TIME and plan.items:
                    # After a list it has a line of its own.
                    why = f"{why}\n{other}"
                else:
                    why = with_way_out(why, other)
            return self._shown(
                call,
                gate,
                plan,
                status="dry_run",
                person=person,
                unasked=why,
                at_once=at_once,
            )
        if confirmer is Confirmer.PERSON:
            return ToAsk(gate, arguments, plan)
        if at_once:
            return ToSend(gate, arguments, plan)
        return self._issue(call, gate, arguments, plan, confirmer)

    def _askable(self, call: Call, gate: Gate, *, dry_run: bool, plan: Plan | None = None) -> None:
        """Refuse a change a person has to confirm where nobody can be asked, with the reasons
        of ``plan`` where it gives any. A dry run asks nobody."""
        why = None if dry_run else self.why_not_asked(call, gate)
        if why is not None:
            said = NOT_LISTED if why == NOT_LISTED_HERE else NEEDS_PERSON
            reasons_of_plan = (
                () if plan is None else reason_sentences(person_reasons(call.action, plan))
            )
            said = " ".join([*reasons_of_plan, said])
            if plan is not None and self.could_run_unasked(call.action, gate.runtime):
                self._limits.unasked(self.subject_of(call, gate, plan))
            raise unmade(with_way_out(said, way_out(call.action, plan, gate.runtime.writes)))

    def why_not_asked(self, call: Call, gate: Gate) -> str | None:
        """Why nobody can be asked through this call's client; None where somebody can."""
        ctx = call.ctx
        if can_ask(ctx, gate.runtime.writes.person_clients):
            return None
        # Whether only the owner's list is in the way: asked as if this client were on it.
        client = ctx.session.client_params
        listed = client is not None and can_ask(ctx, (client.client_info.name,))
        return NOT_LISTED_HERE if listed else NO_FORM_HERE

    # --- the arguments ---------------------------------------------------------------------------

    def typed(self, call: Call) -> ToolInput:
        """The arguments as the action's type, each as it was sent: no value is converted."""
        try:
            parsed = call.action.input_model.model_validate_json(json.dumps(call.arguments))
        except ValidationError as error:
            raise Stop(self._invalid(call, self._service.validation_message(error))) from None
        dumped = parsed.model_dump(mode="json")
        for name, sent in call.arguments.items():
            # As JSON text, so that 5 and 5.0 and true and 1 differ.
            if name not in dumped or json.dumps(dumped[name], sort_keys=True) != json.dumps(
                sent, sort_keys=True
            ):
                what = f"invalid arguments: {name}: send the value in its own type"
                raise Stop(self._invalid(call, what))
        # Before anything is read: no action has to think of an item that is named twice.
        for name, value in dumped.items():
            if isinstance(value, list) and _twice(value):
                what = (
                    f"invalid arguments: {name}: an item is there twice; send each one once "
                    "(items that differ only in letter case count as one here)"
                )
                raise Stop(self._invalid(call, what))
        if call.confirms and dumped["dry_run"]:
            raise Stop(self._invalid(call, "invalid arguments: dry_run takes no confirm_token"))
        return parsed

    def _invalid(self, call: Call, text: str) -> Reply:
        if call.confirms:
            text = f"{text}. {MAY_HAVE_SENT_BEFORE}"
        return Reply("invalid", reasons.BAD_ARGUMENTS, text)

    # --- the gate --------------------------------------------------------------------------------

    def tier(self, call: Call) -> Tier:
        try:
            tier = caller_tier(call.ctx.request)
        except Exception as error:  # noqa: BLE001 - what cannot be told is a no
            _log.error("a caller's level was not read (%s)", type(error).__name__)
            return Tier.READ
        return tier

    def _running(self) -> None:
        if self._service.stopping:
            raise Stop(Reply("error", reasons.STOPPED, STOPPING))

    async def gate(self, call: Call, arguments: ToolInput, *, record: bool = True) -> Gate:
        """Whether anything may be done now, and with what. It reads the runtime once.
        ``record`` writes a refusal to the journal as the gate's."""
        runtime = self._service.runtime
        request = call.ctx.request
        action = call.action
        self._running()
        if not isinstance(request, HTTPConnection) or not (
            runtime.config.server.http_transport.enabled
        ):
            raise refused(NOT_FOR_CALLER, reasons.SWITCHED_OFF)
        tier = self.tier(call)
        user = request.scope.get("user")
        if (
            not allows(tier, action.cls)
            or call.token_id is None
            or not isinstance(user, AuthenticatedUser)
        ):
            raise refused(NOT_FOR_CALLER, reasons.SWITCHED_OFF)
        token_id, principal = call.token_id, user.access_token.client_id

        async def deny(text: str, reason: str) -> Stop:
            if record:
                await self.record(call, Reason.GATE, token_id, tier)
            return refused(text, reason)

        # Before the lease, which is let go at the end: that is not the reason to give.
        if runtime.writes.ended:
            raise await deny(TIME_LIMIT, reasons.SWITCHED_OFF)
        if not self._lease.held:
            raise await deny(NOT_HERE, reasons.SWITCHED_OFF)
        enabled = [i for i in runtime.config.instances if i.kind == action.service and i.enabled]
        wanted = arguments.model_dump()["instance"]
        if wanted is None:
            # Never the only one that is switched on, of several.
            if len(enabled) != 1:
                raise await deny(
                    f"name an instance: there is not exactly one enabled {action.service} "
                    f"instance. {NOTHING}",
                    reasons.UNKNOWN_INSTANCE,
                )
            config = enabled[0]
        else:
            named = [i for i in enabled if i.name == wanted]
            if not named:
                raise await deny(NO_SUCH_INSTANCE, reasons.UNKNOWN_INSTANCE)
            config = named[0]
        call.instance = config.name
        if config.name not in runtime.writes.instances_on(action, runtime.config.instances):
            raise await deny(NOT_ON, reasons.SWITCHED_OFF)
        credentials = await self._thread(runtime.credentials_for, config.name, self.db)
        if credentials is None or config.url is None:
            raise await deny(UNCONFIRMED, reasons.NOT_CONFIRMED)
        refusal = await self._thread(
            functools.partial(self._journal.locked, wait=GATE_LOCK_SECONDS)
        )
        if refusal is not None:
            call.journal_busy = refusal.code is Code.UNWRITABLE
            raise await deny(LOCKED, reasons.SWITCHED_OFF)
        # What the list of tools asks too. Switched on is not offered while the settings that are
        # running are not in the journal.
        if config.name not in self._service.offered_instances(action):
            raise await deny(NOT_HERE, reasons.SWITCHED_OFF)
        gate = Gate(runtime, tier, token_id, principal, config.name, config.url, credentials)
        self.still(call, gate)
        return gate

    def still(self, call: Call, gate: Gate) -> None:
        """Whether what the gate found still holds. It waits for nothing."""
        self._running()
        if self._service.runtime is not gate.runtime:
            raise refused(CHANGED)
        if gate.runtime.writes.ended:
            raise Unmade(Reply("refused", reasons.SWITCHED_OFF, TIME_LIMIT), TIME_LIMIT)
        if not self._lease.held:
            raise refused(NOT_HERE, reasons.SWITCHED_OFF)
        tier = self.tier(call)
        if tier is not gate.tier:
            if allows(tier, call.action.cls):
                raise refused(LEVEL_CHANGED)
            raise refused(NOT_FOR_CALLER, reasons.SWITCHED_OFF)

    def lapsed(self, kept: Kept | None) -> bool:
        """Whether the main switch has turned off at its time limit since the preview of ``kept``
        was made, or has by now: what was previewed or asked before the end is not sent, also
        where the switch is on again."""
        # Asked first: it also sees an end that nothing has looked at yet, which is then
        # counted.
        if self._service.runtime.writes.ended:
            return True
        return kept is not None and kept.ends != ends_seen()

    def confirmer_of(self, action: ActionSpec, runtime: Runtime, *, plan: Plan | None) -> Confirmer:
        """Who confirms: ``plan`` is the change's, or None where there is none yet. For an
        action marked ``at_once``, ``MODEL`` means that nobody is asked, and only where the
        limits that hold it are in force."""
        found = runtime.writes.confirmer(action, plan)
        unasked = action.at_once and found is Confirmer.MODEL
        if unasked and held_back(runtime.writes.limits, action.cls) is not None:
            return Confirmer.PERSON
        return found

    def could_run_unasked(self, action: ActionSpec, runtime: Runtime) -> bool:
        """Whether the owner chose that this action runs without a question, whether or not the
        limits let it now."""
        return action.at_once and runtime.writes.confirmer(action) is Confirmer.MODEL

    def subject_of(
        self,
        call: Call,
        gate: Gate,
        plan: Plan,
        *,
        attempt: str = "",
        unasked: bool | None = None,
    ) -> Subject:
        """What the limits judge. ``unasked`` is whether it is about a send without a question,
        where the call does not say so yet."""
        return Subject(
            token_id=gate.token_id,
            tool=call.action.name,
            instance=gate.instance,
            action_class=call.action.cls,
            attempt=attempt,
            identity=plan.target.identity,
            parts=plan.parts,
            sends=len(each_of(call.action, plan)),
            unasked=call.at_once if unasked is None else unasked,
            asked=self._asked(call, gate.instance, self.typed(call)),
            **self._apart(call.action, plan),
        )

    def _apart(self, action: ActionSpec, plan: Plan) -> dict[str, Any]:
        """The fields of :class:`Subject` for :attr:`~mcparr.writes.spec.ActionSpec.apart`."""
        apart = action.apart
        if apart is None:
            return {}
        found = (apart.key(one) for one in each_of(action, plan))
        return {
            "apart": tuple(
                # No instance: two of them may feed one app, as two Seerrs one Sonarr.
                (target_reference("", one[0]), one[1])
                for one in found
                if one is not None
            ),
            "apart_seconds": apart.seconds,
            "apart_words": apart.words,
        }

    def _together(
        self, call: Call, runtime: Runtime, token_id: str, instance: str, arguments: ToolInput
    ) -> None:
        """Where ``call`` names several items of an action that the owner lets run without a
        question, none of them is sent without one from now on: see :meth:`Limits.together`.
        A dry run holds nothing."""
        asked = self._asked(call, instance, arguments)
        if (
            len(asked) > 1
            and not arguments.model_dump()["dry_run"]
            and self.could_run_unasked(call.action, runtime)
        ):
            call.together = self._limits.together(
                Subject(
                    token_id=token_id,
                    tool=call.action.name,
                    instance=instance,
                    action_class=call.action.cls,
                    asked=asked,
                )
            )

    def end_together(self, call: Call, *, held: bool) -> None:
        """:meth:`Limits.together_over` for this call, once."""
        mark, call.together = call.together, None
        if mark is not None:
            self._limits.together_over(mark, held=held)

    def _asked(self, call: Call, instance: str, arguments: ToolInput) -> tuple[str, ...]:
        """Each item of the action's list as it was named, in one form; none for an action
        whose list is not of the things it changes."""
        if not (call.action.at_once and call.action.items_capped):
            return ()
        return tuple(
            f"{call.action.name} {instance} {_one_form(item)!r}"
            for value in arguments.model_dump(mode="json").values()
            if isinstance(value, list)
            for item in value
        )

    # --- limits and the journal ------------------------------------------------------------------

    async def limit(
        self,
        call: Call,
        gate: Gate,
        ask: Callable[[Subject], Refusal | None],
        subject: Subject,
        *,
        plan: Plan | None = None,
        state: str | None = None,
    ) -> None:
        refusal = await self._thread(ask, subject)
        if refusal is None:
            self._health.clear(HEALTH_LIMITS)
            return
        # About the one thing alone: the others of the call are as free as they were.
        if refusal.limit is Limit.APART:
            self.end_together(call, held=False)
        if refusal.tell_owner:
            _log.error(
                "changes are refused by the limits (%s%s)",
                refusal.limit.value,
                "; some limit settings cannot be read" if refusal.settings_unread else "",
            )
            self._health.set(HEALTH_LIMITS, Severity.ERROR, LIMITS_MESSAGE)
        await self.record(
            call,
            Reason.LIMIT,
            gate.token_id,
            gate.tier,
            plan=plan,
            state=state,
            limit=refusal,
        )
        raise refused(refusal.message)

    def _room(self, token_id: str) -> bool:
        """Whether this token may add one more row that counts for nothing."""
        now = self.monotonic()
        times = self._quiet.setdefault(token_id, deque())
        while times and now - times[0] >= 3600.0:
            times.popleft()
        if len(times) >= QUIET_ROWS_PER_HOUR:
            return False
        times.append(now)
        return True

    def without_replaced(self, call: Call, entry: Entry) -> Entry:
        """``entry`` with each text column withheld that holds a value replaced since the call
        began: the journal looks for the values held now."""

        def replaced(value: str | None) -> bool:
            return value is not None and self._service.replaced_value_in(value, call.began)

        client, tool, instance = (
            replaced(entry.client),
            replaced(entry.tool),
            replaced(entry.instance),
        )
        target, plan, detail = replaced(entry.target), replaced(entry.plan), replaced(entry.detail)
        # An item by itself, and a value split over two of them.
        plan = plan or any(
            replaced(one) for one in (*entry.items, "".join(entry.items), " ".join(entry.items))
        )
        if not (client or tool or instance or target or plan or detail):
            return entry
        # The reason stays first, whatever is withheld: the limits count by it.
        reason = entry.detail.split("; ", 1)[0] if entry.detail is not None else None
        said = WITHHELD if detail else entry.detail
        if detail and reason in (Reason.LIMIT.value, Reason.GATE.value):
            said = reason
        return replace(
            entry,
            client=WITHHELD if client else entry.client,
            tool=WITHHELD if tool else entry.tool,
            instance=WITHHELD if instance else entry.instance,
            target=WITHHELD if target else entry.target,
            plan=WITHHELD if plan else entry.plan,
            items=() if plan else entry.items,
            detail=HELD_REMOVED if said is None else f"{said}; {HELD_REMOVED}",
        )

    async def record(
        self,
        call: Call,
        reason: Reason,
        token_id: str,
        tier: Tier,
        *,
        plan: Plan | None = None,
        state: str | None = None,
        said: str | None = None,
        attempt: str | None = None,
        confirmed_by: str | None = None,
        limit: Refusal | None = None,
    ) -> None:
        """A ``refused`` row of the journal. ``limit`` is the limit that refused it.

        One that counts for nothing is written only within the token's share. Where a row cannot
        be written the call is refused all the same, and none is waited for where the gate has just
        found the journal's lock taken."""
        if call.journal_busy:
            return
        if reason in (Reason.GATE, Reason.LIMIT) and not self._room(token_id):
            return
        instance, target, reference = call.instance, None, None
        if plan is not None and instance is not None:
            reference = target_reference(instance, plan.target.identity)
            # The journal masks it and withholds a value MCParr holds.
            target = journal_target(plan)
        entry = self.without_replaced(
            call,
            Entry(
                token_id=token_id,
                tier=tier.value,
                client=call.client,
                address=call.address,
                tool=call.action.name,
                instance=instance,
                action_class=call.action.cls.value,
                target=target,
                target_ref=reference,
                # A limit's refusal says what was asked. The guard's (``said``) does not: there
                # the request itself was found unsafe.
                plan=plan_words(plan) if reason is Reason.LIMIT and plan is not None else said,
                items=plan.items if reason is Reason.LIMIT and plan is not None else (),
                fingerprint=state,
                detail=reason.value if limit is None else f"{reason.value}; {limit.recorded}",
                confirmed_by=confirmed_by,
                declared=declared_now(plan),
            ),
        )

        def write() -> None:
            self._journal.record("refused", entry, attempt=attempt)
            self._limits.observe()

        try:
            await self._thread(write)
        except Exception as error:  # noqa: BLE001 - the call is refused whether or not it is told
            _log.warning("a refusal was not written to the journal (%s)", type(error).__name__)

    # --- the guard -------------------------------------------------------------------------------

    async def _guarded(
        self,
        call: Call,
        gate: Gate,
        found: GuardRefused,
        *,
        plan: Plan | None = None,
        state: str | None = None,
    ) -> Stop:
        if found.where == CHECK_FAILED:
            _log.error("%s: the guard's own check failed, so it refused", call.action.name)
        await self.record(
            call,
            Reason.GATE,
            gate.token_id,
            gate.tier,
            plan=plan,
            state=state,
            said=f"guard: {found.where}",
        )
        return refused(str(found))

    async def _guard_arguments(self, call: Call, gate: Gate, arguments: ToolInput) -> None:
        request = call.ctx.request
        assert isinstance(request, HTTPConnection)  # noqa: S101 - the gate passed
        try:
            await check_arguments(
                arguments,
                held=self._service.held_now(),
                authorization=authorization_of(request),
            )
        except GuardRefused as found:
            raise await self._guarded(call, gate, found) from None
        call.guard_passed = True

    async def _guard_request(self, call: Call, gate: Gate, plan: Plan, state: str) -> None:
        """Build the one request ``plan`` stands for, as it would be sent, and look at it. It is
        not sent: nothing here can send it."""
        try:
            await self.request_of(call, gate, plan)
        except GuardRefused as found:
            raise await self._guarded(call, gate, found, plan=plan, state=state) from None

    async def request_of(
        self, call: Call, gate: Gate, plan: Plan
    ) -> tuple[ExpectedRequest, WriteList, bytes | None]:
        """The one request ``plan`` stands for, its rules and, for a round trip, the object that
        was read. Raises GuardRefused where the guard refuses it, and :class:`Stop` where it
        cannot be built."""
        action = call.action
        request = call.ctx.request
        assert isinstance(request, HTTPConnection)  # noqa: S101 - the gate passed
        try:
            if action.expected is None:
                raise ValueError("the action does not say what it would send")
            expected = action.expected(plan)
            rules = tuple(r for r in action.write_rules if isinstance(r, WriteRule | RoundTripRule))
            writes = WriteList(action.service, rules)
            round_trip = isinstance(writes.rule(expected.rule), RoundTripRule)
            read = None
            if round_trip:
                if plan.raw is None:
                    raise ValueError("a round trip needs the object that was read")
                read = json.dumps(plan.raw.get(), allow_nan=False).encode()
            built = build_write_request(
                writes,
                expected.rule,
                gate.url,
                path=expected.path,
                query=expected.query,
                body=expected.body,
                read=read,
            )
            body = expected.body
            if round_trip and body is not None:
                # The rest is what the app itself returned, which the rule holds it to.
                body = {change.field: body[change.field] for change in plan.changes}
            bodies: list[object] = [body]
            if built.headers.get("content-type") == "application/x-www-form-urlencoded":
                # As it goes out too: a list of names is one value there, commas and all. The
                # names before they are joined are still read as a list.
                bodies.append(dict(parse_qsl(built.content.decode(), keep_blank_values=True)))
            for one in bodies:
                await check_request(
                    path=built.url.path,
                    query=dict(built.url.params),
                    body=one,
                    held=self._service.held_since(call.began),
                    authorization=authorization_of(request),
                )
        except (ValueError, RequestNotAllowed) as error:
            _log.error(
                "%s: the request of a plan cannot be built (%s at %s)",
                action.name,
                type(error).__name__,
                where(error),
            )
            raise Stop(Reply("error", reasons.INTERNAL, UNSENDABLE)) from None
        return expected, writes, read

    # --- the plan --------------------------------------------------------------------------------

    async def plan(self, call: Call, gate: Gate, arguments: ToolInput) -> Plan:
        action = call.action
        context = PlanContext(
            self._service.plan_context(gate.runtime, action, gate.instance, gate.credentials),
            action.service,
            gate.instance,
            gate.runtime.writes,
            action.owner_settings,
            instances=gate.runtime.config.instances,
            media_kinds=action.media_reads,
            other_kinds=action.other_reads,
        )
        try:
            plan = None
            with anyio.move_on_after(self.plan_seconds):
                plan = await action.plan(context, arguments)
            if plan is None:
                raise Stop(Reply("error", reasons.TIMED_OUT, f"timed out. {NOTHING}"))
            # Before anything of the plan is shown or written down.
            declare_for_call(plan.declared)
            await self.build_maskers(call)
            plan = self._held_to_rules(action, plan)
            count = max(len(plan.parts), len(plan.items) if action.items_capped else 0)
            if count:
                # The owner's cap on the items of one change, recorded as the other limits are.
                subject = Subject(
                    token_id=gate.token_id,
                    tool=action.name,
                    instance=gate.instance,
                    action_class=action.cls,
                )
                await self.limit(call, gate, lambda _: self._limits.bulk(count), subject, plan=plan)
            return plan
        except PlanRefused as found:
            if found.code in ABOUT_ONE_ITEM:
                self.end_together(call, held=False)
            declare_for_call(found.declared)
            await self.build_maskers(call)
            with holding(self._service.held_since(call.began)):
                words = refusal_words(action.service, found)
            said = f"{words} {NOTHING}"
            raise unmade(said, found.message, passing=found.passing) from None
        except (ToolError, ServiceError) as error:
            raise Stop(Reply("error", reasons.of(error), str(error))) from None
        except RequestNotAllowed as error:
            _log.error(
                "%s: its plan sent a request that is not one of its reads (%s)",
                action.name,
                where(error),
            )
            text = f"a request was refused by MCParr's request list. {NOTHING}"
            raise Stop(Reply("error", reasons.INTERNAL, text)) from None
        finally:
            await context.close()

    async def build_maskers(self, call: Call) -> None:
        """Build the maskers of what the call declared in a worker thread, for the assistant's
        texts and for the records: the texts on the event loop then find them built. With
        thousands of tracker values one takes a second or more."""
        if call_declared() is None:
            return
        held = self._service.held_since(call.began)

        def build() -> None:
            with holding(held):
                for declared in (call_declared(), shown.assistant_declared(call.action.service)):
                    if declared is not None:
                        declared.masker(held=held)

        await anyio.to_thread.run_sync(build)

    async def build_replay(self, call: Call, replay: Replay) -> None:
        """:meth:`build_maskers` for a kept answer, which is masked with what its call
        declared."""
        declare_for_call(replay.declared)
        await self.build_maskers(call)

    def _held_to_rules(self, action: ActionSpec, plan: Plan) -> Plan:
        """``plan`` with every reason for a person written into it, so that the fingerprint and
        the store have them. One that names too many items to show each is refused."""
        if plan.privacy is not None and not action.targets_torrent:
            _log.error("%s: its plan speaks of a tracker, and it acts on no torrent", action.name)
            raise Stop(Reply("error", reasons.INTERNAL, INTERNAL))
        if len(plan.items) > MAX_ITEMS or len(plan.parts) > MAX_ITEMS:
            raise unmade(TOO_MANY_ITEMS)
        return replace(plan, person_reasons=person_reasons(action, plan))

    # --- the preview -----------------------------------------------------------------------------

    def origin(self, gate: Gate) -> str:
        return self.origin_of(gate.url, gate.credentials)

    def origin_of(self, url: str, credentials: dict[str, str]) -> str:
        """The address and credential of an instance, as a digest: a preview is for them."""
        return hmac.digest(self._origin_key, canonical([url, credentials]), "sha256").hex()

    def issue(
        self,
        call: Call,
        gate: Gate,
        arguments: ToolInput,
        plan: Plan,
        confirmer: Confirmer,
    ) -> tuple[Issued, Binding, Kept]:
        """Keep the preview of ``plan`` in the store: its code, what a confirmation of it must
        repeat, and what the store does not give back."""
        try:
            binding = Binding(
                tool=call.action.name,
                instance=gate.instance,
                origin=self.origin(gate),
                action_class=call.action.cls,
                token_id=gate.principal,
                tier=gate.tier,
                arguments=arguments.model_dump(mode="json"),
                session=session_of(call.ctx),
            )
            issued = self.store.issue(binding, plan, confirmer=confirmer)
        except PreviewInvalid:
            raise unmade(UNPREVIEWABLE) from None
        except PreviewError as error:
            raise unmade(str(error)) from None
        kept = Kept(
            issued=time.time(),
            fingerprint=issued.fingerprint,
            token_id=gate.token_id,
            tier=gate.tier,
            client=call.client,
            address=call.address,
            tool=call.action.name,
            instance=gate.instance,
            action=call.action,
            identity=plan.target.identity,
            ends=ends_seen(),
        )
        return issued, binding, kept

    def _issue(
        self,
        call: Call,
        gate: Gate,
        arguments: ToolInput,
        plan: Plan,
        confirmer: Confirmer,
    ) -> Reply:
        issued, _, kept = self.issue(call, gate, arguments, plan, confirmer)
        # An entry lives exactly as long as the store's own preview, which bounds their number.
        self.kept = {
            preview_id: found for preview_id, found in self.kept.items() if preview_id in self.store
        }
        self.kept[issued.preview_id] = kept
        # A time shortened since the store was made counts at once.
        allowed = gate.runtime.writes.preview_minutes * 60
        return self._shown(
            call,
            gate,
            plan,
            status="preview",
            token=issued.token,
            seconds=int(min(issued.seconds, allowed)),
        )

    def _repeats_whole(self, call: Call, instance: str, plan: Plan) -> None:
        """Refuse a change whose items would not fit in the answer that is kept for a repeat: it
        holds them twice, fenced and masked, in its text and beside it, and a repeat shows
        every one."""
        if not plan.items:
            return
        said = self.describe(call, instance, plan, reasons="past")
        text = "\n".join([said.heading, said.target, *said.lines, said.meaning or ""])
        shown = {
            "target": {"title": said.title, "path_ending": said.tail},
            "changes": said.changes,
            **said.more(),
        }
        # The changes once more, for the lines that say what was read back.
        kept = plain_markers({"text": text, "shown": shown, "read_back": said.changes})
        room = _KEPT_ROOM + 100 * len(said.changes)
        if len(canonical(kept)) + room > MAX_ANSWER_BYTES:
            raise unmade(TOO_MANY_ITEMS)

    def _items(self, service: str, plan: Plan) -> list[str]:
        """The items as a preview and an answer show them: whole, and one that would not fit
        refuses the change; or, where the plan names each one's two parts apart, each part masked
        and then cut by itself."""

        if len(plan.named) != len(plan.items):
            return [
                app_text(service, "item", item, max_length=MAX_ANSWER_BYTES) or "(no title)"
                for item in plan.items
            ]
        return [self._named(service, "item", one) for one in plan.named]

    def _named(self, service: str, part: str, named: tuple[str, str, str]) -> str:
        """A name with its parent's, each masked and then cut by itself."""
        name, between, parent = named
        said = app_text(service, part, name, max_length=MAX_ITEM_CHARS) or "(no title)"
        if parent:
            found = app_text(service, "parent", parent, max_length=MAX_PARENT_CHARS)
            return said + between + (found or "(no title)")
        return said + between

    def _words(self, action: ActionSpec, sentence: str) -> str:
        """A sentence of the action's (its meaning, one of ``before_send``), masked: without the
        values the call declared where the action says that the sentence is MCParr's own."""
        mask = self._service.mask_own if action.own_words else self._service.mask
        return mask(sentence)

    def describe(
        self,
        call: Call,
        instance: str,
        plan: Plan,
        *,
        meaning: bool = True,
        reasons: Literal["now", "past", "unsaid"] = "now",
    ) -> Described:
        """What ``plan`` says of its change, as it may be shown now: MCParr's words, and the
        app's text masked and fenced. ``meaning`` leaves the action's sentence out for changes
        that are not a plan's. ``reasons`` words why a person is asked, or leaves it out."""
        action = call.action
        held = self._service.held_since(call.began)
        with holding(held):
            shown_instance = held.credentials.scrub(instance)
            title = app_text(action.service, "title", plan.target.title) or "(no title)"
            tail = app_text(action.service, "path", plan.target.path_tail)
            changes: list[dict[str, Any]] = [
                {
                    "field": _field(action.service, change.field),
                    "old": _value(action.service, change.old),
                    "new": _value(action.service, change.new),
                }
                for change in plan.changes
            ]
            items = self._items(action.service, plan)
            if plan.label is not None:
                title = self._named(action.service, "title", plan.label)
            means = (
                self._words(action, action.meaning(plan))
                if meaning and action.meaning is not None and changes
                else None
            )
        target = title if tail is None else f"{title}, path ending {tail}"
        needs = (
            []
            if reasons == "unsaid"
            else reason_sentences(person_reasons(action, plan), past=reasons == "past")
        )
        return Described(
            instance=shown_instance,
            title=title,
            tail=tail,
            changes=changes,
            meaning=means,
            heading=f"{action.title} ({action.name}) on instance {shown_instance}.",
            target=f"Target: {target}.",
            lines=[
                *(
                    _line(one["field"], one["old"], one["new"])
                    for one in changes
                    if not bare(one["field"], one["old"], one["new"])
                ),
                *([f"{action.items_word.capitalize()} ({len(items)}):"] if items else []),
                *(f"- {item}" for item in items),
                *needs,
            ],
            items=items,
            person_needed=needs,
        )

    def _shown(
        self,
        call: Call,
        gate: Gate,
        plan: Plan,
        *,
        status: str,
        token: str | None = None,
        seconds: int = 0,
        person: bool = False,
        unasked: str | None = None,
        at_once: bool = False,
    ) -> Reply:
        """The answer: MCParr's words, the app's text masked and fenced, and the code last, added
        after all masking, which might take it for a secret."""
        # Where nothing is left to confirm, nothing says who would have.
        said = self.describe(
            call, gate.instance, plan, reasons="unsaid" if status == "no_change" else "now"
        )
        first = (
            "No change: it is already as asked." + ("" if person else " There is no code.")
            if status == "no_change"
            else "Preview: nothing has been changed."
        )
        # What holds before a send alone, so no other answer says it.
        before = [self._words(call.action, one) for one in plan.before_send]
        lines = [first, said.heading, said.target, *said.lines, *before]
        if said.meaning is not None:
            lines.append(said.meaning)
        structured: dict[str, Any] = {
            "status": status,
            "tool": call.action.name,
            "instance": said.instance,
            "target": {"title": said.title, "path_ending": said.tail},
            "changes": said.changes,
            "meaning": said.meaning,
            **said.more(),
            **({"before_send": before} if before else {}),
        }
        if status == "no_change":
            structured["next_step"] = NEXT_NO_CHANGE_PERSON if person else NEXT_NO_CHANGE
        else:
            then = NEXT_PREVIEW
            if status == "dry_run":
                then = NEXT_DRY_RUN_PERSON if person else NEXT_DRY_RUN
                if at_once:
                    then = NEXT_DRY_RUN_AT_ONCE
                if unasked is not None:
                    then = f"{NEXT_DRY_RUN_UNASKED} {unasked}"
            lines.append(then)
            structured["next_step"] = then
        if token is not None:
            minutes = max(1, seconds // 60)
            lines.append(
                "After that yes, send the same call again, with the same arguments, within "
                f"{minutes} minute{'' if minutes == 1 else 's'}, with confirm_token set to "
                f'"{token}"'
            )
            structured["confirm_token"] = token
            structured["expires_in_seconds"] = seconds
        return Reply("ok", None, "\n".join(lines), structured)


@dataclass(frozen=True)
class Described:
    instance: str
    title: str
    tail: str | None
    changes: list[dict[str, Any]]
    meaning: str | None
    heading: str
    target: str
    lines: list[str]
    items: list[str]
    person_needed: list[str]

    def more(self) -> dict[str, list[str]]:
        """What a structured answer holds only where there is something to say."""
        found = {"items": self.items, "person_needed": self.person_needed}
        return {key: value for key, value in found.items() if value}


def each_of(action: ActionSpec, plan: Plan) -> tuple[Plan, ...]:
    """The plans that are sent for ``plan``, one request each: itself, or one for each thing of
    an action that sends each by itself."""
    if action.sends_each is None or len(plan.parts) <= 1:
        return (plan,)
    return action.sends_each.split(plan)


def journal_target(plan: Plan) -> str:
    """What a row of the journal calls the target: its title, after the app's name for it."""
    if plan.label is None:
        return plan.target.title
    if plan.target.title.endswith(plan.label[0]):
        return plan.target.title
    return f"{plan.label[0]}: {plan.target.title}"


def plan_words(plan: Plan) -> str:
    """The changes of ``plan`` as the journal's text holds them, for the journal to mask. Its
    items go beside them, in ``Entry.items``, so that each is masked by itself."""
    return "; ".join(_planned(one.field, one.old, one.new) for one in plan.changes)


def _planned(name: str, old: object, new: object) -> str:
    if bare(name, old, new):
        return asked(name, made=False)
    if alone(name, old, new):
        return f"{field_words(name, old)}: {_plain(new)}"
    return f"{field_words(name, old)}: {_plain(old)} to {_plain(new)}"


def _plain(value: object) -> str:
    """A value as the journal holds it, a list item by item: written by ``repr``, a quote or a
    backslash would change a value, and the masker might not know it again."""
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, tuple):
        return ", ".join(_plain(item) for item in value) or "(nothing)"
    if isinstance(value, dict):
        return " ".join(f"{name} {_plain(item)}" for name, item in value.items())
    return str(value)


def row_words(why: str, arguments: ToolInput) -> str:
    """What the journal's row says of an :class:`Unmade` change, for the journal to mask: why,
    and what was asked for, as the caller wrote it. An optional argument that is null, false or
    empty is left out; a required one is kept, false too."""
    sent = arguments.model_dump(mode="json", exclude={"instance", "dry_run", "confirm_token"})
    wanted = "; ".join(
        f"{name}: {_plain(tuple(value) if isinstance(value, list) else value)}"
        for name, value in sent.items()
        if type(arguments).model_fields[name].is_required()
        or not (value is None or value is False or value == "" or value == [])
    )
    why = why.replace(f" {NOTHING}", "")
    return f"{why} Asked for: {wanted}" if wanted else why


def declared_now(plan: Plan | None = None) -> tuple[Sensitive, ...]:
    """What a row of the journal, made now, keeps to be masked with: what this call declared, and
    what ``plan`` did."""
    found = call_declared()
    held = () if found is None else found.literals
    return tuple(dict.fromkeys((*held, *(() if plan is None else plan.declared))))


def _listed(service: str, name: str, held: HeldSecrets) -> str | None:
    """``name`` as a refusal lists it, or None where it is left out: it holds a value MCParr
    stores, or the masker hides some of it. A name with a marker in it would tell which one
    holds such a value, and what stands beside it (#689)."""
    if refused_names([name], held):
        return None
    words = app_text(service, "name", name) or "(no name)"
    hidden = plain_markers(words).count("[REDACTED") > name.count("[REDACTED")
    return None if hidden else words


def refusal_words(service: str, found: PlanRefused) -> str:
    """The sentence of an action's refusal, with the names that it lists, from the owner's lists
    or from the app. Call it after the refusal's declared values are declared, with the call's
    values held. A name that cannot be shown is only counted."""
    if not found.names:
        return found.message
    held = current_held() or HeldSecrets(())
    shown: list[str] = []
    hidden = read = 0
    for name in found.names:
        if len(shown) == MAX_REFUSAL_NAMES:
            break
        read += 1
        if (words := _listed(service, name, held)) is None:
            hidden += 1
        else:
            shown.append(words)
    if not shown:
        if hidden == 1:
            return f"{found.message} There is 1 name, and MCParr can't show it."
        return f"{found.message} There are {hidden} names, and MCParr can't show any of them."
    more = len(found.names) - read
    rest = f", and {more} more" if more else ""
    if hidden:
        rest += f", and {hidden}{'' if more else ' more'} that MCParr can't show"
    return f"{found.message} Names: {', '.join(shown)}{rest}."


def _field(service: str, name: str) -> str:
    """A field's name: MCParr's own. One that does not look like a name is shown as outside
    text."""
    if FIELD_NAME.fullmatch(name):
        return name
    return app_text(service, "field", name) or "(no name)"


type _Said = str | bool | list[_Said] | None


def _value(service: str, value: object) -> _Said:
    """An old or new value: true, false and nothing as they are, anything else as outside
    text."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Collection) and not isinstance(value, str):
        return [_value(service, item) for item in value]
    return app_text(service, "value", str(value)) or "(empty)"


def _line(name: str, old: _Said, new: _Said) -> str:
    """One change as the preview and the answer's text say it."""
    words = field_words(name, old)
    if alone(name, old, new):
        return f"{begun(words)}: {_word(new)}."
    return f"Change: {words} from {_word(old)} to {_word(new)}."


def _word(value: _Said) -> str:
    if value is None:
        return "(nothing)"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(_word(item) for item in value) or "(nothing)"
    return value
