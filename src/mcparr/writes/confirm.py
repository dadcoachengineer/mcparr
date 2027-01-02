"""What a call with a preview's code does: the change that was previewed is sent once, and what
came of it is recorded and answered.

A change that the owner lets run without a question (:meth:`Confirms.at_once`) takes the very
same steps in the call that previewed it: the preview is kept and its code taken by MCParr itself,
so the gate, the fresh plan, the limits, the row, the one send and the read back are the same
ones. Its row says that nobody was asked.

In order: the arguments are typed and the preview of this very call is looked up. A code that was
used gets the answer its first call got, and nothing else runs: the gate is not asked, so that
answer is given while the action is switched off or MCParr is stopping. Otherwise this call holds
the preview's turn. It passes the gate again, the guard and the limits, takes the target's lock,
reads the plan again and compares it with the previewed one, builds the one request and its
client, records the change as ``sending`` in the journal, and only then runs the action. The
client looks once more right before the first byte. What is recorded as the outcome is what the
client did, never what the action says.

At most one request follows from a code: the store gives one call at a time the turn, and no turn
after one that reached the send. One action takes several requests after one yes of a person (an
action with ``sends_each``, :meth:`Confirms._send_each`): one for each thing, each once, by a
client and with a row of its own, and none after the first that does not end as planned. A preview
lives in the memory of the process that made it, so a
restart or another process knows no code.

A refusal before the store answered cannot know what an earlier call with the code did, and says
so. A refusal of the call that holds the turn may say that nothing was sent.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, NoReturn, cast

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_thread
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from starlette.requests import HTTPConnection

from mcparr import reasons
from mcparr.db import DatabaseError
from mcparr.health import Health, Severity
from mcparr.logins import login_gate
from mcparr.outbound.client import Response, ServiceError
from mcparr.outbound.rules import ArgValue, RequestNotAllowed, Scalar
from mcparr.safety.fence import FENCE_CLOSE, MARKS, same_marks
from mcparr.safety.marker_guard import plain_markers
from mcparr.safety.masker import Literal, declare_for_call
from mcparr.safety.redact import holding
from mcparr.tools.registry import ToolContext, ToolInput
from mcparr.writes.classes import Confirmer, Tier, allows, reason_sentences
from mcparr.writes.elicit import ANSWERED_RUN, session_of, with_way_out
from mcparr.writes.guard import GuardRefused, check_arguments
from mcparr.writes.journal import Entry, Journal, Refused, Settler, new_attempt
from mcparr.writes.lease import Lease
from mcparr.writes.limits import Limits, Reason, Refusal, SendCheck, Subject, target_reference
from mcparr.writes.preview import (
    CHANGED,
    HEALTH_LIMITS,
    LIMITS_MESSAGE,
    MAY_HAVE_SENT_BEFORE,
    NOTHING,
    STOPPING,
    TIME_LIMIT,
    UNSENDABLE,
    Call,
    Gate,
    Kept,
    PlanContext,
    Previews,
    Reply,
    Stop,
    ToSend,
    Unmade,
    authorization_of,
    declared_now,
    each_of,
    journal_target,
    plan_words,
    refusal_words,
    row_words,
    way_out,
)
from mcparr.writes.settings import NOT_SENT_AT_LIMIT, NOTHING_TRIED, WriteSettings
from mcparr.writes.spec import (
    ApplyResult,
    Arrival,
    Change,
    ExpectedRequest,
    Outcome,
    OwnerSetting,
    Plan,
    PlanRefused,
    Watch,
    person_reasons,
)
from mcparr.writes.spec import PlanContext as Reads
from mcparr.writes.token import (
    MAX_ANSWER_BYTES,
    MIN_PERSON_SECONDS,
    Binding,
    PreviewError,
    PreviewInvalid,
    PreviewStore,
    Replay,
    Turn,
    canonical,
    fingerprint,
)
from mcparr.writes.wclient import SendState, WriteClient, WriteRefused, WriteUnknown
from mcparr.writes.where import where
from mcparr.writes.words import alone, asked, bare, done_words, field_words, read
from mcparr.writes.wrules import WriteList

if TYPE_CHECKING:
    from mcparr.service import McpService

_log = logging.getLogger("mcparr.writes.confirm")

# How long the action may take once its change is recorded: the send and the read back.
APPLY_SECONDS: Final = 60.0
CONFIRMED_BY: Final = "model-token"
# What the row says where a person answered the question (writes/person.py).
BY_A_PERSON: Final = "person-elicitation"
# And where nobody was asked and nobody sent a code: the owner lets the action run.
BY_NOBODY: Final = "not-asked"
# How long the look before the send waits for the journal's lock. It is on the event loop, and a
# call that another process's lock holds up has waited for it already. Rows get the full wait.
LOCK_LOOK_SECONDS: Final = 0.5
# How long a confirmation may take before its change is recorded as about to be sent: a call that
# is still queued then is refused, well before the call's own deadline.
PREPARE_SECONDS: Final = 60.0
# How long a call that is over waits for the row that says so.
ROW_SECONDS: Final = 10.0
BUSY: Final = "MCParr is busy, so preview again."
# The time of the call that has to be left for one more of several requests to be begun.
SEND_ROOM_SECONDS: Final = 30.0
# The threads that confirmations wait for locks in: their own, so that a held lock takes none of
# those the tools read in.
THREADS: Final = 4
# The same for the look's read of the lease, which another writer of the database holds up. A
# thread waits for the database just before, so that a short pause of the disk refuses nothing.
LEASE_LOOK_SECONDS: Final = 0.5
# Between two looks at whether an app is done with a request that another of several follows, how
# long one request is waited for, and how long one look may take. The call's own time bounds the
# wait too.
HANDOFF_POLL_SECONDS: Final = 1.0
HANDOFF_WAIT_SECONDS: Final = 60.0
HANDOFF_LOOK_SECONDS: Final = 10.0

NOT_VALID: Final = "This preview is no longer valid."
ENDED: Final = f"This preview ended; preview again. {NOTHING}"
# Where a person confirms, what was shown is a question.
QUESTION_ENDED: Final = f"This question has ended; call again. {NOTHING}"
TARGET_CHANGED: Final = f"The target changed since the preview; preview again. {NOTHING}"
_CODE_IS_OVER: Final = (
    "MCParr's settings now ask a person to confirm this change, so this code can no longer be used."
)
_ASK_AGAIN: Final = "To have a person asked, call again without confirm_token."
NOW_A_PERSON: Final = f"{_CODE_IS_OVER} {_ASK_AGAIN} {NOTHING}"
# The same where what the app shows now asks a person, and no setting does.
_CODE_IS_NOT_ENOUGH: Final = "So this code can no longer be used."
# What answers a question that no answer can send any longer.
VOIDED: Final = f"MCParr's settings changed after this question was asked; call again. {NOTHING}"
LEVEL_CHANGED: Final = (
    f"The level of this token changed after this question was asked; call again. {NOTHING}"
)
# What a call that asked a person says instead of UNCERTAIN: the assistant holds no code.
PERSON_UNCERTAIN: Final = (
    "The change may have been made. Look in {app} and in the journal before doing anything else."
    f" {ANSWERED_RUN}"
)
# For a call that answers a person's question: an earlier answer may have sent the change.
LOOK_IF_ANSWERED: Final = (
    "If this question was answered before, look in the journal before doing anything else."
)
PERSON_SENT_BEFORE: Final = f"This call sent nothing. {LOOK_IF_ANSWERED}"
ANSWER_ENDED: Final = f"This question has ended; call again. {PERSON_SENT_BEFORE}"
# Every end of a change that goes without a question has words of its own: nobody holds a code
# or saw a preview, and the same call again is a new one.
UNASKED_CHANGED: Final = f"The target changed while MCParr read it. {NOTHING}"
NOW_ASK: Final = "Now a person has to confirm this."
_CALL_AND_ASK: Final = "Call again and MCParr asks."
TOOK_TOO_LONG: Final = f"This call took too long; call again. {NOTHING}"
UNASKED_BUSY: Final = f"MCParr is busy; call again. {NOTHING}"
UNASKED_UNSENDABLE: Final = f"This change cannot be sent safely. {NOTHING}"
NOT_ONE: Final = f"This change holds more than one item, so it is not sent unasked. {NOTHING}"
# It may be one that a change of settings voided, whose answer only closes it.
QUESTION_OPEN: Final = (
    "A question about this is still open. Answer it first; if the settings changed since, its "
    f"answer sends nothing. {NOTHING}"
)
UNASKED_UNCERTAIN: Final = (
    "The change may have been made. Look in {app} and in the journal before doing anything else."
)
UNCERTAIN: Final = (
    "The change may have been made. Ask again with the same code, or look in the journal."
)
INTERNAL: Final = f"internal error. {NOTHING}"
FIRST_ANSWER: Final = "This is the answer kept from the first call with this code."
FIRST_ANSWERED: Final = "This is the answer kept from the first answer to this question."
# In place of a kept answer's details, where masking them again broke a fence.
LEFT_OUT: Final = "The details are left out here: they could not be shown safely."


def own_line(text: str) -> tuple[str, str, str]:
    """``text`` of a reply as the heading of a kept answer (or nothing), the first line under it,
    and the rest. The first line is MCParr's own words. The lines after it can hold names from the
    app, so no word there is read or changed as one of MCParr's."""
    heading = next(
        (f"{h}\n" for h in (FIRST_ANSWER, FIRST_ANSWERED) if text.startswith(f"{h}\n")), ""
    )
    first, newline, rest = text.removeprefix(heading).partition("\n")
    return heading, first, f"{newline}{rest}"


UNANSWERED_DRIFT: Final = "the app did not answer, and the read back differs"
UNTOLD: Final = "the read back could not tell"
# For an action that says its own words for an unclear answer: nothing was read again.
UNCLEAR: Final = "the app's answer did not show what happened"
ANSWERED_WITH_ERROR: Final = "the app answered with an error, which does not say what it did"
ERROR_DRIFT: Final = "the app answered with an error, and the read back differs"
PENDING: Final = "The journal does not hold the end of this change yet."
LOOK: Final = "It will not be sent again. Look in {app} before doing anything else."
_NOT_HERE_FOR_CALLER: Final = "this action is not available to this caller."
_NO_INSTANCE: Final = "there is no one enabled instance of that name for this action."
_UNCONFIRMED: Final = "the instance's credential is not confirmed for its URL."


class _Sender:
    """The one client of a change, as ``apply`` is given it. It keeps what the send said."""

    def __init__(
        self,
        client: WriteClient,
        ready: Callable[[], Awaitable[None]],
        answered: Callable[[], None],
        unknown_statuses: frozenset[int],
    ) -> None:
        self._client = client
        self._unknown_statuses = unknown_statuses
        self._ready = ready
        self._answered = answered
        self.wait = client.wait
        self.status: int | None = None
        self.why: str | None = None
        # The sentence of a refusal by the action itself, before its request, and its code.
        self.refusal: str | None = None
        self.refusal_code: str | None = None
        # The same with the app's names it lists, for the answer alone.
        self.refusal_words: str | None = None
        self.code = reasons.INTERNAL

    async def send(
        self,
        rule_name: str,
        *,
        path: Mapping[str, ArgValue] | None = None,
        query: Mapping[str, Scalar] | None = None,
        body: Mapping[str, object] | None = None,
    ) -> Response:
        await self._ready()
        try:
            response = await self._client.send(rule_name, path=path, query=query, body=body)
        except ServiceError as error:
            self.status, self.why, self.code = error.status, error.reason, error.code
            if isinstance(error, WriteUnknown) or (
                isinstance(error, WriteRefused) and error.status in self._unknown_statuses
            ):
                # What follows is a read back, which a stop may end.
                self._answered()
            raise
        except RequestNotAllowed:
            self.why, self.code = "the request was not the previewed one", reasons.REFUSED
            raise
        self.status = response.status
        self._answered()
        return response


class _ApplyContext(PlanContext):
    """The reads of the plan's context and one sender, for the previewed instance."""

    def __init__(
        self,
        inner: ToolContext,
        kind: str,
        instance: str,
        writes: WriteSettings,
        named: frozenset[OwnerSetting],
        sender: _Sender,
    ) -> None:
        super().__init__(inner, kind, instance, writes, named)
        self._sender = sender

    def writer(self, instance: str) -> _Sender:
        self._only(instance)
        return self._sender


class _Look:
    """The look right before the request leaves, as :class:`~mcparr.writes.wclient.WriteClient`
    runs it: before the send, and again as the first bytes are about to be written. It does not
    wait for anything on the loop; it reads the token files, the lease and, at this moment alone,
    the database. Once it allows, a cancel no longer cuts the action off."""

    def __init__(self, why: Callable[[], str | None]) -> None:
        self._why = why
        self.why: str | None = None
        self.scope = anyio.CancelScope()

    def __call__(self) -> str | None:
        self.why = self._why()
        if self.why is None:
            self.scope.shield = True
        return self.why


@dataclass
class _Change:
    """One change from its turn to its end."""

    call: Call
    gate: Gate
    turn: Turn
    plan: Plan
    kept: Kept
    started: float
    confirmed_by: str
    latency_ms: int | None
    """How long the confirmation took, or None for the time from the turn to the row."""
    attempt: str = ""
    """The journal's id of this request's rows: the preview's, but for a later one of several."""
    sends: int = 1
    """The requests that have to fit the limits before this one is sent."""
    first: bool = True
    """Whether no request of the preview has been recorded as sent yet."""
    epoch: int = 0

    def __post_init__(self) -> None:
        self.attempt = self.attempt or self.turn.preview_id


@dataclass(frozen=True)
class _Came:
    """What came of one of several requests: ``word`` is ``done``, ``skipped``, ``unverified``,
    ``drift``, ``unknown``, ``refused`` or ``unsent``, ``why`` what is said beside its name."""

    word: str
    why: str = ""
    notes: tuple[str, ...] = ()
    written: bool = True
    reason: str | None = None
    status: int | None = None


@dataclass(frozen=True)
class _Ended:
    outcome: str
    detail: str | None = None
    status: int | None = None
    # Goes beside the detail in the journal, and into no answer.
    mark: str | None = None


async def _blind(_: Reads) -> Arrival:
    """The look where the one that should read it could not."""
    return Arrival.BLIND


class Confirms:
    """The confirmations of one server process."""

    def __init__(
        self,
        service: McpService,
        previews: Previews,
        *,
        health: Health,
        journal: Journal,
        lease: Lease,
        limits: Limits,
        store: PreviewStore,
        settler: Settler,
        ending: anyio.CapacityLimiter,
        applying: Callable[[], AbstractContextManager[None]],
        tell_pending: Callable[[], None],
    ) -> None:
        """It touches no disk."""
        self._service = service
        self._previews = previews
        self._health = health
        self._journal = journal
        self._lease = lease
        self._limits = limits
        self._store = store
        self._settler = settler
        self._applying = applying
        self._tell_pending = tell_pending
        self.apply_seconds = APPLY_SECONDS
        self.send_room = SEND_ROOM_SECONDS
        self.handoff_poll = HANDOFF_POLL_SECONDS
        self.handoff_wait = HANDOFF_WAIT_SECONDS
        self.prepare_seconds = PREPARE_SECONDS
        self.pool = anyio.CapacityLimiter(THREADS)
        self._ending = ending
        self._locks: dict[tuple[str, str], tuple[anyio.Lock, int]] = {}
        # The changes the app has answered that are still being read back.
        self._reading: set[anyio.CancelScope] = set()

    async def _thread[T](self, function: Callable[..., T], *args: object) -> T:
        """``function`` in a worker thread, waited for: a cancel does not leave it unknown
        whether it ran."""
        return await anyio.to_thread.run_sync(function, *args, limiter=self.pool)

    async def _after[T](self, function: Callable[..., T], *args: object) -> T:
        """As :meth:`_thread`, for what follows the end of a change or a refusal to record it."""
        return await anyio.to_thread.run_sync(function, *args, limiter=self._ending)

    def stopping(self) -> None:
        """A stop began: end the read backs under way, so that each change is recorded as not
        verified and answered in the time a stop has. A send is never cut off."""
        for scope in self._reading:
            scope.cancel()

    def _read_back(self, look: _Look) -> None:
        self._reading.add(look.scope)
        if self._service.stopping:
            look.scope.cancel()

    # --- the call --------------------------------------------------------------------------------

    async def answer(self, call: Call) -> Reply:
        """The answer to a call with a code. It raises only where the call is cancelled."""
        try:
            with anyio.move_on_after(self.prepare_seconds) as patience:
                return await self._confirm(call, patience)
            # Only the wait before the send ends this way: from the row on it has no end.
            said = f"{BUSY} {NOTHING}" if call.in_turn else f"{BUSY} {MAY_HAVE_SENT_BEFORE}"
            return Reply("error", reasons.TIMED_OUT, said)
        except Stop as stop:
            return stop.reply
        except Exception as error:  # noqa: BLE001 - no exception text reaches a client or the log
            _log.error(
                "%s: a confirmation failed (%s at %s)",
                call.action.name,
                type(error).__name__,
                where(error),
            )
            if call.may_have_sent():
                text = UNCERTAIN
            elif call.in_turn:
                text = INTERNAL
            else:
                text = f"internal error. {MAY_HAVE_SENT_BEFORE}"
            return Reply("error", reasons.INTERNAL, text)

    async def at_once(self, call: Call, ready: ToSend) -> Reply:
        """Send a change that the owner lets run without a question. It raises only where the
        call is cancelled."""
        call.at_once = True
        try:
            with anyio.move_on_after(self.prepare_seconds) as patience:
                return await self._unasked(call, ready, patience)
            return Reply("error", reasons.TIMED_OUT, UNASKED_BUSY)
        except Stop as stop:
            return stop.reply
        except Exception as error:  # noqa: BLE001 - no exception text reaches a client or the log
            _log.error(
                "%s: a change without a question failed (%s at %s)",
                call.action.name,
                type(error).__name__,
                where(error),
            )
            text = INTERNAL
            if call.may_have_sent():
                text = UNASKED_UNCERTAIN.format(app=call.action.app)
            return Reply("error", reasons.INTERNAL, text)

    async def _unasked(self, call: Call, ready: ToSend, patience: anyio.CancelScope) -> Reply:
        """Keep the preview of ``ready`` and take its turn at once, as a call with its code
        would: nobody is given the code."""
        arguments = ready.arguments
        async with self._previews.recording(call, ready.gate, arguments):
            issued, binding, kept = self._previews.issue(
                call, ready.gate, arguments, ready.plan, Confirmer.MODEL
            )
        async with self._store.confirming(issued.token, binding) as turn:
            assert isinstance(turn, Turn)  # noqa: S101 - a new code has no earlier answer
            call.in_turn = True
            return await self._turn(
                call, arguments, binding, turn, patience, kept=kept, confirmed_by=BY_NOBODY
            )

    def cut_off(self, call: Call, *, stopping: bool) -> Reply:
        """The answer to a call whose deadline or a stop cancelled it."""
        cause = STOPPING if stopping else "timed out"
        reason = reasons.STOPPED if stopping else reasons.TIMED_OUT
        # What came of each of several requests says more than any sentence for the whole.
        if call.so_far is not None:
            return Reply("error", reason, f"{cause}. {call.so_far}")
        if call.at_once:
            said = NOTHING
            if call.may_have_sent():
                said = UNASKED_UNCERTAIN.format(app=call.action.app)
        elif call.may_have_sent():
            said = UNCERTAIN
            if call.person:
                said = PERSON_UNCERTAIN.format(app=call.action.app)
        elif call.in_turn or (call.person and not call.answers):
            said = NOTHING
        elif call.answers:
            said = PERSON_SENT_BEFORE
        else:
            said = MAY_HAVE_SENT_BEFORE
        return Reply("error", reason, f"{cause}. {said}")

    async def _confirm(self, call: Call, patience: anyio.CancelScope) -> Reply:
        arguments = self._previews.typed(call)
        token = arguments.model_dump()["confirm_token"]
        binding = await self._binding(call, arguments)
        try:
            async with self._store.confirming(token, binding) as found:
                if isinstance(found, Replay):
                    await self._previews.build_replay(call, found)
                    return self.replay(found)
                call.in_turn = True
                return await self._turn(call, arguments, binding, found, patience)
        except PreviewInvalid:
            if call.in_turn:
                raise
        await self._record_gate(call, binding.tier)
        raise _early(NOT_VALID)

    def may_see(self, call: Call) -> bool:
        """Whether the caller may be told of a code of this action at all."""
        request = call.ctx.request
        return (
            isinstance(request, HTTPConnection)
            and self._service.runtime.config.server.http_transport.enabled
            and isinstance(request.scope.get("user"), AuthenticatedUser)
            and call.token_id is not None
            and allows(self._previews.tier(call), call.action.cls)
        )

    async def kept_answer(self, call: Call) -> Reply | None:
        """For an action the caller is not offered now: the answer the first call with this code
        got, or None. Nothing is run and nothing is sent."""
        try:
            arguments = self._previews.typed(call)
            binding = await self._binding(call, arguments, record=False)
            token = arguments.model_dump()["confirm_token"]
            async with self._store.confirming(token, binding) as found:
                if isinstance(found, Replay):
                    await self._previews.build_replay(call, found)
                    return self.replay(found)
                if self._previews.lapsed(self._previews.kept.get(found.preview_id)):
                    return await self._refuse_lapsed(call, binding, found)
                # Left as it was: the code is not used by asking.
                found.give_back()
        except (Stop, PreviewError):
            pass
        except Exception as error:  # noqa: BLE001 - no exception text reaches a client or the log
            _log.error(
                "%s: a repeat failed (%s at %s)",
                call.action.name,
                type(error).__name__,
                where(error),
            )
            return Reply("error", reasons.INTERNAL, f"internal error. {MAY_HAVE_SENT_BEFORE}")
        return None

    async def _refuse_lapsed(self, call: Call, binding: Binding, turn: Turn) -> Reply:
        """A code from before the time limit, for an action that is no longer offered: it is used
        up, nothing is sent and the journal says so."""
        assert call.token_id is not None  # noqa: S101 - may_see
        reply = Reply("refused", reasons.SWITCHED_OFF, TIME_LIMIT)
        plan, attempt = turn.plan, turn.preview_id  # not to be read once the turn is over
        turn.settle(_encoded(reply, "failed"))
        with anyio.move_on_after(ROW_SECONDS, shield=True):
            await self._previews.record(
                call,
                Reason.VOIDED,
                call.token_id,
                binding.tier,
                plan=plan,
                state=fingerprint(plan),
                attempt=attempt,
            )
        return reply

    async def _binding(self, call: Call, arguments: ToolInput, *, record: bool = True) -> Binding:
        """What this call says it confirms. A refusal here says nothing of an earlier call.
        ``record`` writes it to the journal as the gate's."""
        if not self.may_see(call):
            raise _early(_NOT_HERE_FOR_CALLER, reasons.SWITCHED_OFF)
        request = call.ctx.request
        assert isinstance(request, HTTPConnection)  # noqa: S101 - may_see
        runtime = self._service.runtime
        tier = self._previews.tier(call)
        action = call.action
        enabled = [i for i in runtime.config.instances if i.kind == action.service and i.enabled]
        wanted = arguments.model_dump()["instance"]
        named = enabled if wanted is None else [i for i in enabled if i.name == wanted]
        if len(named) != 1 or named[0].url is None:
            if record:
                await self._record_gate(call, tier)
            raise _early(_NO_INSTANCE, reasons.UNKNOWN_INSTANCE)
        instance = named[0]
        credentials = await self._thread(runtime.credentials_for, instance.name, self._previews.db)
        if credentials is None:
            if record:
                await self._record_gate(call, tier)
            raise _early(_UNCONFIRMED, reasons.NOT_CONFIRMED)
        call.instance = instance.name
        assert instance.url is not None  # noqa: S101 - seen above
        return Binding(
            tool=action.name,
            instance=instance.name,
            origin=self._previews.origin_of(instance.url, credentials),
            action_class=action.cls,
            token_id=request.scope["user"].access_token.client_id,
            tier=tier,
            arguments=arguments.model_dump(mode="json"),
            session=session_of(call.ctx),
        )

    async def _record_gate(self, call: Call, tier: Tier) -> None:
        assert call.token_id is not None  # noqa: S101 - may_see
        await self._previews.record(call, Reason.GATE, call.token_id, tier)

    # --- the turn --------------------------------------------------------------------------------

    async def _turn(
        self,
        call: Call,
        arguments: ToolInput,
        binding: Binding,
        turn: Turn,
        patience: anyio.CancelScope,
        *,
        kept: Kept | None = None,
        confirmed_by: str = CONFIRMED_BY,
    ) -> Reply:
        """The call that holds the preview. It sent nothing yet, and no earlier one did.
        ``kept`` is given by a call that made the preview itself."""
        started = time.monotonic()
        gate = await self._first_gate(call, arguments, binding, turn)
        # From here a refusal uses the code up.
        async with self.recording_cut_off(call, gate, turn):
            if kept is None:
                kept = self._previews.kept.get(turn.preview_id)
            kept = await self.checked(call, arguments, gate, turn, kept, person=False)
            return await self.send_previewed(
                call,
                arguments,
                binding,
                gate,
                turn,
                kept,
                started,
                patience,
                confirmed_by=confirmed_by,
                latency_ms=None,
            )

    @asynccontextmanager
    async def recording_cut_off(self, call: Call, gate: Gate, turn: Turn) -> AsyncIterator[None]:
        """Around what uses a preview up: where it is left early and nothing recorded the use,
        this does."""
        plan = turn.plan
        # What the preview declared holds for every text of the call that uses its code.
        declare_for_call(plan.declared)
        try:
            yield
        except BaseException:
            # Cut off, by a deadline or a stop: the code is gone, and the journal says so.
            if not call.journaled:
                with anyio.move_on_after(ROW_SECONDS, shield=True):
                    await self._previews.record(
                        call,
                        Reason.AFTER_TOKEN,
                        gate.token_id,
                        gate.tier,
                        plan=plan,
                        state=fingerprint(plan),
                        attempt=turn.preview_id,
                    )
            raise

    async def checked(
        self,
        call: Call,
        arguments: ToolInput,
        gate: Gate,
        turn: Turn,
        kept: Kept | None,
        *,
        person: bool,
    ) -> Kept:
        """What is looked at before the target's lock: the guard, the preview's age, who confirms
        and the limits. ``person`` says a person's yes is what confirms; a code confirms nothing
        a person has to. A refusal uses the preview up."""
        if self._previews.lapsed(kept):
            await self._end(
                call,
                gate,
                turn,
                TIME_LIMIT,
                reason=reasons.SWITCHED_OFF,
                detail=Reason.VOIDED,
                plan=turn.plan,
            )
        await self._guard(call, gate, arguments, turn)
        if kept is None or _expired(gate, kept, person=person):
            ended = TOOK_TOO_LONG if call.at_once else ENDED
            await self._end(call, gate, turn, QUESTION_ENDED if person else ended)
        confirmer = self._previews.confirmer_of(call.action, gate.runtime, plan=turn.plan)
        if not person and (turn.needs_person or confirmer is Confirmer.PERSON):
            why = self._previews.why_not_asked(call, gate)
            said = NOW_A_PERSON
            if why is not None:
                why = with_way_out(why, way_out(call.action, turn.plan, gate.runtime.writes))
                said = f"{_CODE_IS_OVER} {why} {NOTHING}"
            if call.at_once:
                if why is not None:
                    self._limits.unasked(self._subject(call, gate, turn, turn.plan))
                said = f"{NOW_ASK} {why or _CALL_AND_ASK} {NOTHING}"
            await self._end(call, gate, turn, said)
        subject = self._subject(call, gate, turn, turn.plan)
        refusal = await self._thread(self._limits.confirm, subject)
        if refusal is not None:
            self.tell_owner(refusal)
            await self._end(
                call,
                gate,
                turn,
                refusal.message,
                detail=Reason.LIMIT,
                plan=turn.plan,
                limit=refusal,
            )
        self._health.clear(HEALTH_LIMITS)
        return kept

    async def send_previewed(
        self,
        call: Call,
        arguments: ToolInput,
        binding: Binding,
        gate: Gate,
        turn: Turn,
        kept: Kept,
        started: float,
        patience: anyio.CancelScope,
        *,
        confirmed_by: str,
        latency_ms: int | None,
    ) -> Reply:
        """Send the confirmed change of ``turn``, under its target's lock. This is the one way a
        change is sent, whoever confirmed it. ``patience`` bounds the wait before the row that
        says it is being sent."""
        identities = {turn.plan.target.identity}
        if call.action.sends_each is not None:
            # Also each thing's own, which a call for it alone holds.
            identities |= set(turn.plan.parts)
        async with contextlib.AsyncExitStack() as held:
            for identity in sorted(identities):
                await held.enter_async_context(self._target(gate.instance, identity))
            return await self._locked(
                call,
                arguments,
                binding,
                gate,
                turn,
                kept,
                started,
                confirmed_by,
                latency_ms,
                patience,
            )

    async def _first_gate(
        self, call: Call, arguments: ToolInput, binding: Binding, turn: Turn
    ) -> Gate:
        """The gate, before anything is used up: where it says no, the preview is left as it
        was."""
        try:
            gate = await self._gate(call, arguments, binding)
        except Stop as stop:
            turn.give_back()
            await self._record_gate(call, binding.tier)
            raise Stop(_proved(stop.reply)) from None
        except BaseException:
            turn.give_back()
            raise
        return gate

    async def _gate(self, call: Call, arguments: ToolInput, binding: Binding) -> Gate:
        """The gate, for what ``binding`` says."""
        gate = await self._previews.gate(call, arguments, record=False)
        found = (self._previews.origin(gate), gate.principal, gate.tier)
        if found != (binding.origin, binding.token_id, binding.tier):
            raise Stop(Reply("refused", reasons.REFUSED, CHANGED))
        return gate

    async def _guard(self, call: Call, gate: Gate, arguments: ToolInput, turn: Turn) -> None:
        request = call.ctx.request
        assert isinstance(request, HTTPConnection)  # noqa: S101 - the gate passed
        try:
            await check_arguments(
                arguments,
                held=self._service.held_now(),
                authorization=authorization_of(request),
            )
        except GuardRefused as found:
            await self._end(call, gate, turn, str(found))
        call.guard_passed = True

    async def _locked(
        self,
        call: Call,
        arguments: ToolInput,
        binding: Binding,
        gate: Gate,
        turn: Turn,
        kept: Kept,
        started: float,
        confirmed_by: str,
        latency_ms: int | None,
        patience: anyio.CancelScope,
    ) -> Reply:
        """Under the target's lock: what may have changed while it was waited for is looked at
        again, the plan is read again, and the change is sent."""
        try:
            again = await self._gate(call, arguments, binding)
            if again.runtime is not gate.runtime:
                raise Stop(Reply("refused", reasons.REFUSED, CHANGED))
            fresh = await self._previews.plan(call, gate, arguments)
        except Stop as stop:
            reply = _proved(stop.reply)
            detail = Reason.AFTER_TOKEN
            planned = row_words(stop.why, arguments) if isinstance(stop, Unmade) else None
            if isinstance(stop, Unmade) and stop.passing:
                detail = Reason.PLAYING
            # A yes to a question that a reload or another level has overtaken: nothing failed,
            # and it is answered as any other voided question.
            if turn.needs_person:
                why = None
                if self._service.runtime is not gate.runtime:
                    why = VOIDED
                elif self._previews.tier(call) is not gate.tier:
                    why = LEVEL_CHANGED
                if why is not None:
                    reply, detail = Reply("refused", reasons.REFUSED, why), Reason.VOIDED
                    planned = None
            # The end of the time limit is the reason to give, whoever confirmed, and no failure.
            if self._previews.lapsed(kept):
                reply = Reply("refused", reasons.SWITCHED_OFF, TIME_LIMIT)
                detail, planned = Reason.VOIDED, None
            await self._end(
                call,
                gate,
                turn,
                reply.text,
                outcome=reply.outcome,
                reason=reply.reason,
                detail=detail,
                said=planned,
            )
        # The time limit can have run out while the app was read.
        if self._previews.lapsed(kept):
            await self._end(
                call,
                gate,
                turn,
                TIME_LIMIT,
                reason=reasons.SWITCHED_OFF,
                detail=Reason.VOIDED,
                plan=turn.plan,
            )
        # A code never confirms a plan that needs a person, also where this one is the first to.
        needs = person_reasons(call.action, fresh)
        if needs and not turn.needs_person:
            why = self._previews.why_not_asked(call, gate)
            said = [*reason_sentences(needs), _CODE_IS_NOT_ENOUGH, why or _ASK_AGAIN, NOTHING]
            if call.at_once:
                if why is not None:
                    self._limits.unasked(self._subject(call, gate, turn, fresh))
                said = [*reason_sentences(needs), why or _CALL_AND_ASK, NOTHING]
            await self._end(
                call, gate, turn, " ".join(said), plan=turn.plan, confirmed_by=confirmed_by
            )
        try:
            same = turn.check_state(fresh)
        except PreviewError:
            same = False
        if not same:
            changed = UNASKED_CHANGED if call.at_once else TARGET_CHANGED
            await self._end(call, gate, turn, changed, plan=turn.plan, confirmed_by=confirmed_by)
        change = _Change(call, gate, turn, fresh, kept, started, confirmed_by, latency_ms)
        singles = each_of(call.action, fresh)
        if len(singles) > 1:
            # A plan of more than one thing gives the reason MANY, so a person said the yes.
            return await self._send_each(change, singles, patience)
        try:
            expected, writes, read = await self._previews.request_of(call, gate, fresh)
        except GuardRefused as found:
            await self._end(call, gate, turn, str(found))
        except Stop as stop:
            await self._end(call, gate, turn, stop.reply.text, outcome="error")
        if call.at_once and not _one_item(expected):
            await self._end(call, gate, turn, NOT_ONE, plan=fresh, confirmed_by=confirmed_by)
        look = _Look(lambda: self._why_not(change))
        try:
            client = self._client(gate, writes, expected, read, look)
        except (ValueError, TypeError, RequestNotAllowed) as error:
            _log.error(
                "%s: the client of a change cannot be built (%s)",
                call.action.name,
                type(error).__name__,
            )
            unsendable = UNASKED_UNSENDABLE if call.at_once else UNSENDABLE
            await self._end(call, gate, turn, unsendable, outcome="error")
        call.may_have_sent = lambda: client.state not in (SendState.UNUSED, SendState.NOT_SENT)
        try:
            return await self._send(change, client, look, patience)
        finally:
            with anyio.CancelScope(shield=True):
                await client.aclose()

    def _client(
        self,
        gate: Gate,
        writes: WriteList,
        expected: Any,
        read: bytes | None,
        look: _Look,
    ) -> WriteClient:
        """The client that can send the one expected request, built before ``apply`` sees the
        plan."""
        service = self._service
        kind = service.kind(writes.kind)
        return WriteClient(
            gate.instance,
            gate.url,
            writes,
            check=look,
            read=None if read is None else json.loads(read),
            expected=expected,
            headers=kind.headers(gate.credentials),
            request_list=kind.request_list,
            login=login_gate(
                kind,
                gate.instance,
                gate.credentials,
                self._previews.db,
                gate.runtime.credentials,
                service.login_locks,
            ),
            sessions=service.login_locks.sessions,
            max_response_bytes=kind.max_response_bytes,
            transport=service.transport,
        )

    async def _database_free(self, change: _Change) -> None:
        """Wait in a thread, with the usual wait, until the lease can be read: the look right
        after waits only briefly. It decides nothing."""
        with contextlib.suppress(DatabaseError):
            await self._thread(lambda: self._lease.still_held(change.epoch))

    def _why_not(self, change: _Change) -> str | None:
        """Why the request may not leave now, or None. It runs on the loop, right before the
        send, and reads the disk: the settings' record, the tokens, the lease."""
        why = self._why_ended(change)
        if why is not None:
            return why
        # The settings' look reads the journal's lock only where it reads the disk at all.
        if self._journal.locked(wait=LOCK_LOOK_SECONDS) is not None:
            return "the journal takes no change, so preview again"
        try:
            held = self._journal.fence(
                change.attempt,
                self._lease,
                change.epoch,
                wait=LEASE_LOOK_SECONDS,
                record=False,
            )
        except Refused:
            return "the journal was busy, so preview again"
        if not held:
            return "this server no longer holds the write lease"
        return None

    def _why_ended(self, change: _Change) -> str | None:
        """Why the change is over for a request not yet sent, or None: what :meth:`_why_not`
        looks at without the journal."""
        call, gate = change.call, change.gate
        service = self._service
        if service.stopping:
            return "MCParr is stopping"
        # By the clock, right before the request leaves: a send already under way is finished.
        if self._previews.lapsed(change.kept):
            return NOT_SENT_AT_LIMIT.removeprefix("not sent: ")
        if (
            service.runtime is not gate.runtime
            or service.change_log is None
            or not service.change_log.holds(gate.runtime.writes)
        ):
            return "MCParr's settings changed"
        tier = self._previews.tier(call)
        if (
            not allows(tier, call.action.cls)
            or not gate.runtime.config.server.http_transport.enabled
        ):
            return "this caller may no longer make this change"
        if tier is not gate.tier:
            return "this caller's level changed, so preview again"
        # It may have run out while the call waited for its turn.
        person = change.confirmed_by == BY_A_PERSON
        if _expired(gate, change.kept, person=person):
            if person:
                return "this question has ended, so call again"
            if change.call.at_once:
                return "this call took too long, so call again"
            return "this preview ended, so preview again"
        if not self._lease.held:
            return "this server no longer holds the write lease"
        return None

    # --- the send --------------------------------------------------------------------------------

    async def _send(
        self, change: _Change, client: WriteClient, look: _Look, patience: anyio.CancelScope
    ) -> Reply:
        """Record the change as ``sending``, run the action, and record how it ended."""
        replies: list[Reply] = []

        def done(ended: _Ended, sender: _Sender, result: ApplyResult | None, written: bool) -> None:
            reply = self._said(change, ended, sender, result, written)
            change.turn.settle(_encoded(reply, ended.outcome))
            replies.append(reply)

        def keep(reply: Reply) -> None:
            change.turn.settle(_encoded(reply, "failed"))

        refused = await self._sent(change, client, look, patience, done=done, keep=keep)
        return replies[0] if refused is None else refused

    async def _sent(
        self,
        change: _Change,
        client: WriteClient,
        look: _Look,
        patience: anyio.CancelScope,
        *,
        done: Callable[[_Ended, _Sender, ApplyResult | None, bool], None],
        keep: Callable[[Reply], None],
    ) -> Reply | None:
        """One request, from its row to the row of its end, which ``done`` is told whatever
        happened. Where no row could be made, nothing is sent: the refusal is given to ``keep``
        at once and returned."""
        call, gate, turn = change.call, change.gate, change.turn
        subject = self._previews.subject_of(call, gate, change.plan, attempt=change.attempt)
        # The place of this one request, and before the first of several the room for all.
        check = self._limits.check(replace(subject, sends=change.sends))
        latency_ms = change.latency_ms
        if latency_ms is None:
            latency_ms = round((time.monotonic() - change.started) * 1000)
        entry = self.entry(
            call,
            gate,
            plan=change.plan,
            state=change.kept.fingerprint,
            confirmed_by=change.confirmed_by,
            latency_ms=latency_ms,
        )
        sender = _Sender(
            client,
            lambda: self._database_free(change),
            lambda: self._read_back(look),
            call.action.unknown_statuses,
        )
        # Counted from before the row to after its end, so that no stop gives the lease up
        # meanwhile.
        with self._applying():
            try:
                # The thread is waited for, a cancel or not: whether the row is there is known.

                def append() -> int:
                    # A thread was free in time. From here the row may be stored.
                    anyio.from_thread.run_sync(setattr, patience, "deadline", math.inf)
                    return self._journal.append_sending(
                        change.attempt, entry, self._lease, check=check
                    )

                change.epoch = await self._thread(append)
                call.journaled = True
            except Exception as error:  # noqa: BLE001 - nothing was sent, whatever failed
                with anyio.CancelScope(shield=True):
                    return await self._not_recorded(change, check, error, keep)
            result: ApplyResult | None = None
            try:
                if change.first:
                    turn.sending()
                await anyio.lowlevel.checkpoint_if_cancelled()
                result = await self._apply(change, sender, look)
            finally:
                # The end is recorded whatever happened, a cancel included.
                with anyio.CancelScope(shield=True):
                    ended = self._judge(change, client.state, sender, look, result)
                    written = await self._record_end(change, ended, result=result)
                    done(ended, sender, result, written)
        return None

    # --- several requests after one yes -----------------------------------------------------------

    async def _send_each(
        self, change: _Change, singles: tuple[Plan, ...], patience: anyio.CancelScope
    ) -> Reply:
        """Send the requests of ``singles`` in order, each as a change of one is sent: its row,
        its own client for its one request, the action's read right before it, and the row of its
        end. One that is no longer as it was asked about is left unsent and the next goes on; any
        other end that is not the planned one stops the rest, which get a row that says so.
        One that shares its group with one already sent waits until the app is seen to be done
        with that one, after the others; where that is not seen, it is left unsent.
        The answer says what came of each, also where the call is cut off."""
        call, gate, turn = change.call, change.gate, change.turn
        each = call.action.sends_each
        assert each is not None  # noqa: S101 - each_of gave several
        came: dict[int, _Came] = {}
        queued = list(range(len(singles)))
        groups = [each.group(one) for one in singles]
        # By group, the look for the last of it that was sent, and when it is given up.
        watches: dict[str, tuple[Watch, float]] = {}
        reads = PlanContext(
            self._service.plan_context(gate.runtime, call.action, gate.instance, gate.credentials),
            call.action.service,
            gate.instance,
            gate.runtime.writes,
            call.action.owner_settings,
            instances=gate.runtime.config.instances,
            other_kinds=call.action.other_reads,
        )
        sent = False
        sending: list[WriteClient] = []
        stopped: str | None = None
        reply: Reply | None = None
        call.may_have_sent = lambda: (
            sent or any(c.state not in (SendState.UNUSED, SendState.NOT_SENT) for c in sending)
        )
        with self._applying():
            try:
                while queued:
                    stopped = self._no_more(call)
                    if stopped is not None:
                        # Those that were waiting say that, not that the call was out of time.
                        for index in [i for i in queued if groups[i] in watches]:
                            await self._hold(change, singles, index, Arrival.WAITING, came)
                            queued.remove(index)
                        break
                    await anyio.lowlevel.checkpoint_if_cancelled()
                    found = await self._next(change, reads, singles, groups, watches, queued, came)
                    if found is None:
                        if queued:
                            stopped = self._why_ended(change)
                            if stopped is not None:
                                break
                            await anyio.sleep(self.handoff_poll)
                        continue
                    single, group = singles[found], groups[found]
                    part = replace(
                        change,
                        plan=single,
                        attempt="" if not came else new_attempt(),
                        sends=1 if sent else len(queued),
                        first=not came,
                        epoch=0,
                    )
                    try:
                        expected, writes, read = await self._previews.request_of(call, gate, single)
                        look = _Look(functools.partial(self._why_not, part))
                        client = self._client(gate, writes, expected, read, look)
                    except (GuardRefused, Stop, ValueError, TypeError, RequestNotAllowed) as error:
                        _log.error(
                            "%s: one of several requests cannot be built (%s)",
                            call.action.name,
                            type(error).__name__,
                        )
                        stopped = "it could not be sent safely"
                        break
                    watch = None
                    if group is not None and any(groups[i] == group for i in queued if i != found):
                        with anyio.move_on_after(HANDOFF_LOOK_SECONDS):
                            watch = await each.watch(reads, single)
                        watch = watch or _blind
                    sending.append(client)
                    out: list[_Came] = []
                    try:
                        await self._send_one(part, client, look, patience, out)
                    finally:
                        if out:
                            came[found] = out[0]
                            queued.remove(found)
                        sent = sent or client.state not in (SendState.UNUSED, SendState.NOT_SENT)
                        with anyio.CancelScope(shield=True):
                            await client.aclose()
                    if came[found].word not in ("done", "skipped"):
                        stopped = "an earlier one did not end as planned"
                        break
                    if watch is not None and came[found].word == "done":
                        until = anyio.current_time() + self.handoff_wait
                        watches[cast(str, group)] = (watch, until)
            except BaseException:
                stopped = "the call ended first"
                raise
            finally:
                with anyio.CancelScope(shield=True):
                    await self._leave_unsent(change, singles, came, stopped)
                    ended = [came[index] for index in range(len(singles))]
                    reply = self._said_of_each(change, singles, ended)
                    call.so_far = reply.text
                    word = "applied" if _all_done(singles, ended) else "partly_applied"
                    turn.settle(_encoded(reply, word))
        assert reply is not None  # noqa: S101 - the finally block made it, or raised
        return reply

    async def _next(
        self,
        change: _Change,
        reads: PlanContext,
        singles: tuple[Plan, ...],
        groups: list[str | None],
        watches: dict[str, tuple[Watch, float]],
        queued: list[int],
        came: dict[int, _Came],
    ) -> int | None:
        """Which of ``queued`` is sent now, or None while each waits for the app. One with no
        other of its group sent yet goes first. A group whose wait can come to nothing is left
        unsent here, and taken out of ``queued``."""
        for index in queued:
            if groups[index] is None or groups[index] not in watches:
                return index
        looked: set[str] = set()
        for index in list(queued):
            group = cast(str, groups[index])
            if group in looked:
                continue
            looked.add(group)
            look, until = watches[group]
            found = Arrival.WAITING
            with anyio.move_on_after(HANDOFF_LOOK_SECONDS):
                found = await look(reads)
            if found is Arrival.ARRIVED:
                return index
            if found is not Arrival.WAITING or anyio.current_time() >= until:
                for other in [i for i in queued if groups[i] == group]:
                    await self._hold(change, singles, other, found, came)
                    queued.remove(other)
        return None

    async def _hold(
        self,
        change: _Change,
        singles: tuple[Plan, ...],
        index: int,
        why: Arrival,
        came: dict[int, _Came],
    ) -> None:
        """Leave one unsent for the wait before it. Its row counts toward no limit or pause."""
        call, gate = change.call, change.gate
        each = call.action.sends_each
        assert each is not None  # noqa: S101 - _send_each
        came[index] = _Came("held", each.held[why], reason=reasons.REFUSED)
        with anyio.move_on_after(ROW_SECONDS, shield=True):
            await self._previews.record(
                call,
                Reason.UNSENT,
                gate.token_id,
                gate.tier,
                plan=singles[index],
                state=fingerprint(singles[index]),
                said=f"not sent: {each.held[why]}",
                confirmed_by=change.confirmed_by,
            )

    def _no_more(self, call: Call) -> str | None:
        """Why no further request of several is begun, or None."""
        if self._service.stopping:
            return "MCParr is stopping"
        deadline = call.deadline
        if deadline is not None and deadline.deadline - anyio.current_time() < self.send_room:
            return "the call had too little time left"
        return None

    async def _send_one(
        self,
        change: _Change,
        client: WriteClient,
        look: _Look,
        patience: anyio.CancelScope,
        came: list[_Came],
    ) -> None:
        """:meth:`_sent` for one of several, with what came of it added to ``came``."""
        call = change.call
        each = call.action.sends_each
        assert each is not None  # noqa: S101 - _send_each

        def done(ended: _Ended, sender: _Sender, result: ApplyResult | None, written: bool) -> None:
            notes = () if result is None else result.notes
            left = not (ended.detail or "").startswith("not sent")
            word, why = "drift", ""
            reason: str | None = reasons.APP_ERROR
            if ended.outcome == "applied":
                word, reason = "done", None
            elif ended.outcome == "applied_unverified":
                word = "unverified"
            elif ended.outcome == "unknown":
                word, reason = "unknown", sender.code
            elif ended.outcome == "drift":
                found = () if result is None else result.observed
                why = "; ".join(_differs(one) for one in self._found(change, found))
            elif not left:
                word, reason = "unsent", reasons.REFUSED
                if sender.refusal is not None and ended.detail == f"not sent: {sender.refusal}":
                    why = sender.refusal
                    if sender.refusal_code in each.skips:
                        word = "skipped"
                else:
                    why = (ended.detail or "").removeprefix("not sent: ")
            else:
                word, reason = "refused", sender.code
                why = call.action.refusal_notes.get(sender.status or 0, "")
            status = sender.status if word in ("refused", "unknown") else None
            came.append(_Came(word, why, notes if left else (), written, reason, status))

        def keep(reply: Reply) -> None:
            came.append(
                _Came("unsent", reply.text.removesuffix(NOTHING).strip(), reason=reply.reason)
            )

        await self._sent(change, client, look, patience, done=done, keep=keep)

    async def _leave_unsent(
        self,
        change: _Change,
        singles: tuple[Plan, ...],
        came: dict[int, _Came],
        stopped: str | None,
    ) -> None:
        """A row for each request that was not begun, so that the journal shows every one."""
        call, gate, turn = change.call, change.gate, change.turn
        for index, single in enumerate(singles):
            if index in came:
                continue
            # The question's own attempt gets an end, also where nothing was begun.
            attempt = None if came else turn.preview_id
            came[index] = _Came("unsent", stopped or "the call ended first", reason=reasons.REFUSED)
            call.journaled = True
            with anyio.move_on_after(ROW_SECONDS):
                await self._previews.record(
                    call,
                    Reason.UNSENT,
                    gate.token_id,
                    gate.tier,
                    plan=single,
                    state=fingerprint(single),
                    said=f"not sent: {stopped}",
                    attempt=attempt,
                    confirmed_by=change.confirmed_by,
                )

    def _said_of_each(self, change: _Change, singles: tuple[Plan, ...], came: list[_Came]) -> Reply:
        """The answer of a change that took several requests."""
        action = change.call.action
        each = action.sends_each
        assert each is not None  # noqa: S101 - _send_each
        app, word = action.app, each.done
        said = self._previews.describe(
            change.call, change.gate.instance, change.plan, reasons="unsaid"
        )
        headings = {
            "done": word.capitalize(),
            "unverified": f"{word.capitalize()} by {app}'s answer, but not read back",
            "drift": f"Sent, but {app} shows something else",
            "unknown": f"Unclear: MCParr cannot tell whether {app} {word} it",
            "refused": f"Refused by {app}",
            "skipped": "Not sent",
            "held": "Not sent",
            "unsent": "Not sent",
        }
        groups: dict[str, list[str]] = {}
        for label, one in zip(said.items, came, strict=True):
            beside = one.why.rstrip(".")
            if one.status is not None:
                beside = f"{beside} (HTTP {one.status})".strip()
            line = f"- {label}: {beside}" if beside else f"- {label}"
            groups.setdefault(headings[one.word], []).append(line)
        words = [one.word for one in came]
        done = words.count("done")
        head = f"{done} of {len(singles)} {action.items_word} {word}."
        left = any(one not in ("skipped", "held", "unsent") for one in words)
        if not left:
            head = f"{head} {NOTHING}"
        elif any(one not in ("done", "skipped", "held") for one in words):
            head = f"{head} {LOOK.format(app=app)}"
        if left and change.confirmed_by == BY_A_PERSON:
            head = f"{head} {ANSWERED_RUN}"
        lines: list[str] = []
        for heading, found in groups.items():
            lines += [f"{heading} ({len(found)}):", *found]
        lines += list(dict.fromkeys(self._service.mask(n) for one in came for n in one.notes))
        if not all(one.written for one in came):
            lines.append(PENDING)
        text = "\n".join([head, said.heading, *lines])
        # Some left unsent because they changed is no failure: everything else went as asked.
        if done and all(one in ("done", "skipped", "held") for one in words):
            status = "applied" if done == len(singles) else "partly_applied"
            structured: dict[str, Any] = {
                "status": status,
                "tool": action.name,
                "instance": said.instance,
                "replayed": False,
                "already_applied": False,
                "message": " ".join([head, *lines]),
                "target": {"title": said.title, "path_ending": said.tail},
                "changes": said.changes,
                "items": said.items,
                "notes": lines,
            }
            return Reply("ok", None, text, structured)
        # The one that went wrong: the others can stand before it in the list.
        left_out = ("done", "skipped", "held", "unsent")
        reason = next((one.reason for one in came if one.word not in left_out), None)
        outcome = "error" if left else "refused"
        return Reply(outcome, reason or reasons.REFUSED, text)

    async def _apply(self, change: _Change, sender: _Sender, look: _Look) -> ApplyResult | None:
        action, gate = change.call.action, change.gate
        context = _ApplyContext(
            self._service.plan_context(gate.runtime, action, gate.instance, gate.credentials),
            action.service,
            gate.instance,
            gate.runtime.writes,
            action.owner_settings,
            sender,
        )
        result = None
        look.scope.deadline = anyio.current_time() + self.apply_seconds + sender.wait
        try:
            with look.scope:
                try:
                    result = await action.apply(context, change.plan)
                    if result is not None:
                        declare_for_call(result.declared)
                except PlanRefused as found:
                    declare_for_call(found.declared)
                    sender.refusal = found.message
                    sender.refusal_code = found.code
                    with holding(self._service.held_since(change.call.began)):
                        sender.refusal_words = refusal_words(action.service, found)
                except Exception as error:  # noqa: BLE001 - the client says what was sent
                    _log.warning(
                        "%s: its apply ended with an error (%s at %s)",
                        action.name,
                        type(error).__name__,
                        where(error),
                    )
        finally:
            self._reading.discard(look.scope)
            # A stop has cancelled the call by now, and the answer is still to be given.
            with anyio.CancelScope(shield=True):
                await context.close()
        return result

    async def _not_recorded(
        self,
        change: _Change,
        check: SendCheck,
        error: Exception,
        keep: Callable[[Reply], None],
    ) -> Reply:
        """The row ``sending`` was not stored, so nothing is sent."""
        call, gate, turn = change.call, change.gate, change.turn
        if isinstance(error, Refused):
            why = str(error)
        else:
            _log.error(
                "%s: a change was not recorded (%s at %s)",
                call.action.name,
                type(error).__name__,
                where(error),
            )
            why = "not sent: MCParr's journal could not be written"
        refusal = check.refusal
        if refusal is not None:
            self.tell_owner(refusal)
            text = QUESTION_OPEN if refusal.own_question else refusal.message
        else:
            text = f"{why[:1].upper()}{why[1:].rstrip('.')}. {NOTHING}"
        reply = Reply("refused", reasons.REFUSED, text)
        keep(reply)
        try:
            await self._after(check.release)
        except Exception as failed:  # noqa: BLE001 - nothing was sent either way
            _log.warning("a refused change was not tidied up (%s)", type(failed).__name__)
        # A failure after the row was stored would leave it open for this process's life.
        stored: bool | None = None
        try:
            rows = await self._after(self._journal.rows, change.attempt)
            stored = any(row["event"] == "sending" for row in rows)
        except Exception as failed:  # noqa: BLE001 - nothing was sent either way
            _log.warning("the journal was not read after a refusal (%s)", type(failed).__name__)
        if stored is not False:
            ended = _Ended("failed", "not sent: the row was not read")
            await self._record_end(change, ended, row_known=stored is True)
        if refusal is not None:
            call.journaled = True
            await self._previews.record(
                call,
                Reason.LIMIT,
                gate.token_id,
                gate.tier,
                plan=change.plan,
                state=change.kept.fingerprint,
                attempt=change.attempt
                if turn.needs_person and change.attempt == turn.preview_id
                else None,
                limit=refusal,
            )
        return reply

    def _judge(
        self,
        change: _Change,
        state: SendState,
        sender: _Sender,
        look: _Look,
        result: ApplyResult | None,
    ) -> _Ended:
        """The outcome, from what the client did."""
        if state in (SendState.UNUSED, SendState.NOT_SENT):
            why = look.why or sender.why
            if why is None and sender.refusal is not None:
                each = change.call.action.sends_each
                left_out = each is not None and sender.refusal_code in each.skips
                mark = NOTHING_TRIED if left_out else None
                return _Ended("failed", f"not sent: {sender.refusal}", sender.status, mark)
            if why is None and self._service.stopping:
                why = "MCParr is stopping"
            if why is None:
                why = "the change ended before its request was sent"
            return _Ended("failed", f"not sent: {why}", sender.status)
        # An error that does not say what the app did is no refusal.
        unsure = state is SendState.REFUSED and sender.status in change.call.action.unknown_statuses
        if state is SendState.REFUSED and not unsure:
            return _Ended("failed", "the app refused the change", sender.status)
        if state is not SendState.ANSWERED:
            _log.warning(
                "%s: its request got no answer that says what was done (HTTP %s)",
                change.call.action.name,
                sender.status,
            )
            if isinstance(result, ApplyResult) and result.proven:
                # The read back shows the change, whatever became of the answer.
                if result.outcome is Outcome.APPLIED:
                    return _Ended("applied", None, sender.status)
                if result.outcome is Outcome.DRIFT:
                    detail = ERROR_DRIFT if unsure else UNANSWERED_DRIFT
                    return _Ended("drift", detail, sender.status)
            if unsure:
                # Not the sender's words: they say that the app refused it.
                return _Ended("unknown", ANSWERED_WITH_ERROR, sender.status)
            return _Ended("unknown", sender.why or "cut off while it was sent", sender.status)
        outcome = result.outcome if isinstance(result, ApplyResult) else None
        if outcome is Outcome.APPLIED:
            return _Ended("applied", None, sender.status)
        if outcome in (Outcome.DRIFT, Outcome.FAILED):
            words = change.call.action.outcome_words
            detail = "the read back differs" if words is None else words.drift_detail
            return _Ended("drift", detail, sender.status)
        if outcome is Outcome.UNKNOWN:
            words = change.call.action.outcome_words
            detail = UNTOLD if words is None or words.unclear is None else UNCLEAR
            return _Ended("unknown", detail, sender.status)
        return _Ended("applied_unverified", "the read back failed", sender.status)

    async def _record_end(
        self,
        change: _Change,
        ended: _Ended,
        *,
        row_known: bool = True,
        result: ApplyResult | None = None,
    ) -> bool:
        """Write the outcome, with the journal's full waits; False where it still waits."""
        # What else the read back found goes beside the outcome, for the owner to see later.
        noted = result.notes if result is not None and result.keep_notes else ()
        words = "; ".join(one for one in (ended.detail, ended.mark, *noted) if one) or None
        detail = self._previews.without_replaced(change.call, Entry(detail=words)).detail
        try:
            written = await self._settler.settle(
                change.attempt,
                ended.outcome,
                status=ended.status,
                latency_ms=round((time.monotonic() - change.started) * 1000),
                detail=detail,
                # A row that waits is written after the call: it takes the values with it.
                declared=declared_now(change.plan),
                row_known=row_known,
            )
        except Exception as error:  # noqa: BLE001 - what was sent is still answered
            _log.error("the end of a change was not recorded (%s)", type(error).__name__)
            written = False
        if not written:
            self._tell_pending()
        try:
            if ended.outcome == "unknown":
                await self._after(self._journal.tell_unknown)
            await self._after(self._limits.observe)
        except Exception as error:  # noqa: BLE001 - the outcome is recorded all the same
            _log.warning("the journal was not looked at after a change (%s)", type(error).__name__)
        return written

    def _said(
        self,
        change: _Change,
        ended: _Ended,
        sender: _Sender,
        result: ApplyResult | None,
        written: bool,
    ) -> Reply:
        """The answer of the call that sent, or did not."""
        action = change.call.action
        app = action.app
        # Described only now: what the apply and its read back declared, by any way, is hidden.
        said = self._previews.describe(
            change.call, change.gate.instance, change.plan, reasons="past"
        )
        status = "" if ended.status is None else f" (HTTP {ended.status})"
        look = LOOK.format(app=app)
        outcome = "error"
        reason: str | None = reasons.APP_ERROR
        extra: list[str] = []
        observed = () if result is None else result.observed
        # Whether the read back read every planned change, as planned.
        read_all = _read_all(change.plan.changes, observed)
        if ended.outcome == "applied":
            first, outcome, reason = "The change was made.", "ok", None
            after = f"Read back from {app} after the change:"
            extra = [
                f"{after} {read(one['field'], one['old'], one['new'], _shown(one['new']))}."
                for one in self._found(change, observed)
            ] or [f"{after} it was found as asked."]
        elif ended.outcome == "applied_unverified":
            first = (
                f"The change was sent and {app} accepted it, but MCParr could not read it back, "
                f"so it is not verified. {look}"
            )
            outcome, reason = "ok", None
        elif ended.outcome == "drift":
            accepted = f"and {app} accepted it, but"
            if ended.detail in (UNANSWERED_DRIFT, ERROR_DRIFT):
                accepted = f"but {app} did not say that it did it, and"
            first = f"The change was sent {accepted} reading it back shows something else. {look}"
            extra = [
                f"Read back from {app}: {_differs(one)}." for one in self._found(change, observed)
            ]
        elif ended.outcome == "unknown":
            first = (
                f"MCParr cannot tell whether {app} made the change: the request may have reached "
                f"it{status}. {look}"
            )
            reason = sender.code
            # What it looks like, without a word on who made it so.
            found = self._found(change, observed)
            if found:
                extra = [
                    f"Read back from {app}: "
                    f"{read(one['field'], one['old'], one['new'], _shown(one['new']))}."
                    for one in found
                ]
                extra.append("That does not show whether this change did it.")
        elif ended.detail == "the app refused the change" and action.outcome_words is None:
            first = f"{app} refused the change{status}. It was sent once and will not be again."
            reason = sender.code
        elif sender.refusal is not None and ended.detail == f"not sent: {sender.refusal}":
            first = f"Nothing was sent. {sender.refusal_words or sender.refusal}"
            reason = reasons.REFUSED
        else:
            why = (ended.detail or "").removeprefix("not sent: ")
            first = f"Nothing was sent: {why}{status}."
            reason = sender.code if sender.why is not None else reasons.REFUSED
            if ended.detail == NOT_SENT_AT_LIMIT:
                reason = reasons.SWITCHED_OFF
            if self._service.stopping:
                reason = reasons.STOPPED
        if (words := action.outcome_words) is not None:
            # In the action's own words, which claim no more than the app's answer shows.
            said_as = {
                "applied": words.applied,
                "applied_unverified": words.unverified,
                "drift": words.drift,
                "unknown": words.unknown,
            }.get(ended.outcome)
            if ended.detail == UNCLEAR:
                said_as = words.unclear
            if ended.detail == "the app refused the change":
                said_as, reason = words.refused, sender.code
            if said_as is not None:
                first, extra = said_as.format(app=app, status=status), []
        # The action's own sentence for this status, where the change was not simply made.
        refused_as = sender.status is not None and ended.detail in (
            "the app refused the change",
            ANSWERED_WITH_ERROR,
            ERROR_DRIFT,
        )
        if refused_as and (note := action.refusal_notes.get(sender.status or 0)):
            first = f"{first} {note}"
        left = not (ended.detail or "").startswith("not sent")
        # A change that was asked about left only after a Run. A code's change had no question.
        if left and change.confirmed_by == BY_A_PERSON:
            first = f"{first} {ANSWERED_RUN}"
        lines = [first, said.heading, said.target, *said.lines]
        # What the change means holds only where it was read back.
        # Nor with an action whose words say how it ended: its meaning says what is to come.
        if said.meaning is not None and ended.outcome == "applied" and action.outcome_words is None:
            lines.append(said.meaning)
        lines += extra
        # What the read back found, in MCParr's words, for a change that may have left.
        notes = (
            tuple(self._service.mask(note) for note in result.notes)
            if result is not None and left
            else ()
        )
        # Nobody saw a preview, so the answer says what one would have. Not where the app refused
        # the change: then nothing follows from it.
        if change.call.at_once and left and ended.detail != "the app refused the change":
            plan = change.plan
            told = (self._previews._words(action, one) for one in plan.unasked_notes)
            notes = (*told, *notes)
        lines += notes
        if not written:
            lines.append(PENDING)
        structured = None
        if outcome == "ok":
            structured = {
                "status": ended.outcome,
                "tool": action.name,
                "instance": said.instance,
                "replayed": False,
                "already_applied": False,
                "message": " ".join(
                    [
                        _message(
                            first,
                            said.title,
                            said.changes,
                            made=ended.outcome == "applied" and read_all,
                        ),
                        *notes,
                    ]
                ),
                "target": {"title": said.title, "path_ending": said.tail},
                "changes": said.changes,
                **said.more(),
            }
            if notes:
                structured["notes"] = list(notes)
            if ended.outcome == "applied" and not read_all:
                structured["read_narrower"] = True
        return Reply(outcome, reason, "\n".join(lines), structured)

    def _found(self, change: _Change, found: tuple[Change, ...]) -> list[dict[str, Any]]:
        """What the read back found, as it may be shown."""
        return self._previews.describe(
            change.call,
            change.gate.instance,
            Plan(target=change.plan.target, changes=found, facts={}),
            meaning=False,
        ).changes

    # --- a repeat --------------------------------------------------------------------------------

    def keep(self, turn: Turn, reply: Reply, declared: tuple[Literal, ...] | None = None) -> None:
        """End the turn with ``reply``, a refusal, as the answer a repeat of the call gets. Where
        it is about a question, ``declared`` are the question's values, kept with it in place of
        what the call that runs declared."""
        turn.settle(_encoded(reply, "failed"), declared)

    def replay(self, replay: Replay, first: str = FIRST_ANSWER) -> Reply:
        """The first call's answer, masked by what is held and set now."""
        declare_for_call(replay.declared)
        found = _decoded(replay.answer)
        sentence, stored, broken = "", None, False
        if found is None:
            # The store's own words, for a call that ended without an answer of its own.
            outcome, word = "error" if replay.sent else "refused", ""
            reason: str | None = reasons.REFUSED
            text = self._service.mask(replay.answer, lines=True)
        else:
            outcome, reason, word, kept, stored = found
            masked = self._service.mask(kept, lines=True)
            sentence = masked.partition("\n")[0]
            # Masking fenced text again can take a fence's end for part of a secret, which
            # would leave MCParr's own words inside the fence (R5). Then only the first line,
            # MCParr's own, is shown.
            broken = not same_marks(kept, masked)
            if broken:
                line = kept.partition("\n")[0]
                sentence = self._service.mask(line, lines=True)
                if not same_marks(line, sentence):
                    sentence = ""
                sentence = f"{sentence}\n{LEFT_OUT}".lstrip("\n")
                # MCParr's own sentence too, and it holds for the kept answer whatever it was.
                if _says_pending(kept):
                    sentence = f"{sentence}\n{PENDING}"
            text = f"{first}\n{sentence if broken else masked}"
        structured = None
        if outcome == "ok":
            structured = {
                "status": word,
                "replayed": True,
                # Accepted is not applied: only a change that was read back counts.
                "already_applied": word == "applied",
                "message": f"{first} {' '.join(sentence.splitlines())}",
            }
            shown = None if broken else self._shown_again(stored, text)
            if shown is not None:
                title, changes = shown["target"]["title"], shown["changes"]
                made = word == "applied" and not shown.get("read_narrower")
                told = _message(sentence, title, changes, made=made)
                again = " ".join([f"{first} {told}", *shown.get("notes", ())])
                structured.update(shown, message=again)
        return Reply(outcome, reason, text, structured)

    def _shown_again(self, stored: Any, text: str) -> dict[str, Any] | None:
        """The target and changes kept from the first call, each value masked by what is held and
        set now. ``text`` is the text part of the same answer, masked as a whole: None where a
        value is not in it as masked alone, so that the structured part never shows what the text
        part hides, and where masking a value again broke a fence."""

        def named(value: str) -> str:
            """A change's ``field``: MCParr's own name, which the text says in words. One that
            would be masked leaves the structured part out."""
            if self._service.mask(value, lines=True) != value:
                raise LookupError
            return value

        def again(value: Any) -> Any:
            if isinstance(value, dict):
                return {
                    key: named(item) if key == "field" else again(item)
                    for key, item in value.items()
                }
            if isinstance(value, list):
                return [again(item) for item in value]
            if not isinstance(value, str):
                return value
            masked = self._service.mask(value, lines=True)
            if masked not in text or not same_marks(value, masked):
                raise LookupError
            return masked

        try:
            return None if stored is None else dict(again(stored))
        except LookupError:
            return None

    # --- what they share -------------------------------------------------------------------------

    @asynccontextmanager
    async def _target(self, instance: str, identity: str) -> AsyncIterator[None]:
        """One change of a target at a time."""
        key = (instance, identity)
        lock, users = self._locks.get(key, (anyio.Lock(), 0))
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks[key]
            if users == 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)

    def _subject(self, call: Call, gate: Gate, turn: Turn, plan: Plan) -> Subject:
        return self._previews.subject_of(call, gate, plan, attempt=turn.preview_id)

    def tell_owner(self, refusal: Refusal) -> None:
        if not refusal.tell_owner:
            return
        _log.error("changes are refused by the limits (%s)", refusal.limit.value)
        self._health.set(HEALTH_LIMITS, Severity.ERROR, LIMITS_MESSAGE)

    def entry(
        self,
        call: Call,
        gate: Gate,
        *,
        plan: Plan,
        state: str,
        confirmed_by: str | None,
        latency_ms: int | None,
    ) -> Entry:
        """A row of the journal about the change of ``plan``."""
        return self._previews.without_replaced(
            call,
            Entry(
                token_id=gate.token_id,
                tier=gate.tier.value,
                client=call.client,
                address=call.address,
                tool=call.action.name,
                instance=gate.instance,
                action_class=call.action.cls.value,
                target=journal_target(plan),
                target_ref=target_reference(gate.instance, plan.target.identity),
                plan=plan_words(plan),
                items=plan.items,
                fingerprint=state,
                confirmed_by=confirmed_by,
                latency_ms=latency_ms,
                declared=declared_now(plan),
            ),
        )

    async def _end(
        self,
        call: Call,
        gate: Gate,
        turn: Turn,
        text: str,
        *,
        outcome: str = "refused",
        reason: str | None = reasons.REFUSED,
        detail: Reason = Reason.AFTER_TOKEN,
        plan: Plan | None = None,
        confirmed_by: str | None = None,
        said: str | None = None,
        limit: Refusal | None = None,
    ) -> NoReturn:
        """Refuse the call that holds the turn: the code is used up, nothing was sent."""
        reply = Reply(outcome, reason, text)
        # First, and at once: a cancel while the row is written must not lose the answer.
        turn.settle(_encoded(reply, "failed"))
        call.journaled = True
        with anyio.move_on_after(ROW_SECONDS, shield=True):
            await self._previews.record(
                call,
                detail,
                gate.token_id,
                gate.tier,
                plan=plan,
                state=None if plan is None else fingerprint(plan),
                said=said,
                # A question to a person has its end under its own attempt, a limit's too.
                attempt=turn.preview_id
                if detail is Reason.AFTER_TOKEN or turn.needs_person
                else None,
                confirmed_by=confirmed_by,
                limit=limit,
            )
        raise Stop(reply)


def _all_done(singles: tuple[Plan, ...], came: list[_Came]) -> bool:
    return len(came) == len(singles) and all(one.word == "done" for one in came)


def _expired(gate: Gate, kept: Kept, *, person: bool) -> bool:
    """Whether the preview ran out. A person has at least :data:`MIN_PERSON_SECONDS`."""
    lifetime = gate.runtime.writes.preview_minutes * 60
    if person:
        lifetime = max(lifetime, MIN_PERSON_SECONDS)
    return time.time() - kept.issued > lifetime


def _one_item(expected: ExpectedRequest) -> bool:
    """Whether each list in the request's path, query and body has one entry, which catches a
    plan that did not say it takes more. It sees lists alone: several things written into one
    text or number of an app's field it does not see."""

    def one(value: object) -> bool:
        if isinstance(value, Mapping):
            return all(one(item) for item in value.values())
        if isinstance(value, list | tuple):
            return len(value) == 1 and one(value[0])
        return True

    return one(expected.path) and one(expected.query) and one(expected.body)


def _early(why: str, reason: str = reasons.REFUSED) -> Stop:
    """A refusal before the store answered: it cannot know what an earlier call did."""
    return Stop(Reply("refused", reason, f"{why} {MAY_HAVE_SENT_BEFORE}"))


def _proved(reply: Reply) -> Reply:
    """``reply``, of the call that holds the turn, saying that nothing was sent."""
    if reply.text.endswith(NOTHING):
        return reply
    return Reply(reply.outcome, reply.reason, f"{reply.text.rstrip('.')}. {NOTHING}")


def _says_pending(text: str) -> bool:
    """Whether :data:`PENDING` is a whole line of ``text`` outside every fence: MCParr's own, not
    a name from the app that reads like it."""
    fenced = False
    for line in text.split("\n"):
        if not fenced and line == PENDING:
            return True
        for mark in MARKS.findall(line):
            fenced = mark != FENCE_CLOSE
    return False


def _message(sentence: str, title: str, changes: list[dict[str, Any]], *, made: bool) -> str:
    """A success for a program that shows the structured answer only. ``sentence`` is the first
    line of the text part. Unless the change was read back (``made``), it says what was asked for,
    not that it happened. It never says "now": a repeat gives it later."""
    said = ", ".join(_of(one["field"], one["old"], one["new"], made=made) for one in changes)
    return f"{sentence} {title}: {said}." if made else f"{sentence} Asked for {title}: {said}."


def _differs(one: dict[str, Any]) -> str:
    """What a read back found, where that is not as asked."""
    asked_for, found = one["old"], one["new"]
    return read(one["field"], asked_for, found, _shown(found), _shown(asked_for))


def _of(name: str, old: object, new: object, *, made: bool) -> str:
    """One change in a success's message."""
    if bare(name, old, new):
        return asked(name, made)
    if alone(name, old, new):
        words = done_words(name, old) if made else field_words(name, old)
        return f"{words}: {_shown(new)}"
    verb = " changed" if made else ""
    return f"{field_words(name, old)}{verb} from {_shown(old)} to {_shown(new)}"


def _shown(value: object) -> str:
    """A described value in a sentence."""
    if value is None:
        return "(nothing)"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(_shown(item) for item in value) or "(nothing)"
    return str(value)


# Planned fields that a read back names otherwise: it reads which of the asked tags are there.
_READ_AS: Final = {
    "tags_to_add": "asked_tags_on_the_item",
    "tags_to_remove": "asked_tags_off_the_item",
}


def _read_all(planned: tuple[Change, ...], observed: tuple[Change, ...]) -> bool:
    return all(
        any(
            one.field == _READ_AS.get(change.field, change.field) and one.new == change.new
            for one in observed
        )
        for change in planned
    )


# What of a success's structured answer a repeat gets again.
_KEPT: Final = ("target", "changes", "items", "person_needed", "read_narrower", "notes")


def _encoded(reply: Reply, word: str) -> str:
    """``reply`` as the store keeps it, within its size: the text is cut where it is too long."""
    text = plain_markers(reply.text)
    # The target and the changes of a success, masked as in the text, for a repeat's answer.
    shown = None
    if reply.structured is not None:
        shown = plain_markers(
            {key: reply.structured[key] for key in _KEPT if key in reply.structured}
        )

    def written(body: str, more: Any) -> bytes:
        answer = {"outcome": reply.outcome, "reason": reply.reason, "word": word, "text": body}
        if more is not None:
            answer["shown"] = more
        return canonical(answer)

    for more in (shown, None):  # the text matters more than what a repeat adds
        found = written(text, more)
        if len(found) <= MAX_ANSWER_BYTES:
            return found.decode("utf-8")
    # ``keep`` only gets smaller, so this ends whatever is passed in.
    keep = len(text)
    while keep > 0 and len(found) > MAX_ANSWER_BYTES:
        keep = max(0, min(keep - 1, keep * MAX_ANSWER_BYTES // len(found) - 100))
        found = written(f"{text[:keep]}\n(cut)", None)
    return found.decode("utf-8")


def _decoded(answer: str) -> tuple[str, str | None, str, str, Any] | None:
    try:
        found = json.loads(answer)
        return (
            found["outcome"],
            found["reason"],
            str(found["word"]),
            str(found["text"]),
            found.get("shown"),
        )
    except (ValueError, KeyError, TypeError):
        return None
