"""A change that a person has to confirm: the person is asked through the assistant's program,
and a yes sends it by the one path a confirmed code takes
(:meth:`~mcparr.writes.confirm.Confirms.send_previewed`).

The assistant gets no code. MCParr keeps the code of the preview and takes its turn itself, so the
preview's rules hold: one open question for each token, one send at most, and a yes counts for
what was shown, which is read and compared again before it is sent.

A handshake-era client is asked inside the call, which waits. A 2026-07-28 client gets the question
as the result, with the preview's id sealed as state (:class:`~mcparr.writes.elicit.StateSeal`),
and calls again with the answer: the preview waits in the store, and MCParr keeps what the answer
needs. Nothing is read or planned again before the answer is judged, and no preview limit is
counted for it. A reload of the settings voids the question, and a repeat of an answered one gets
the first answer.

In the journal a question is one attempt: ``asked`` before it is shown, then one end. A yes ends
as the change does (``sending`` and what follows, or ``refused``). Anything else ends ``declined``,
``cancelled``, ``timed_out`` or ``refused``. Whoever takes the question from the open ones decides
its end. An end that cannot be written is kept and tried again, and a process that is killed
leaves ``asked`` alone.

A client's answer proves no person: a client can answer by itself.
"""

from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final

import anyio
import anyio.to_thread
import mcp_types as types
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from starlette.requests import HTTPConnection

from mcparr import reasons
from mcparr.safety.marker_guard import plain_markers
from mcparr.safety.masker import Literal
from mcparr.safety.redact import holding
from mcparr.writes.classes import Confirmer, Tier
from mcparr.writes.confirm import (
    ANSWER_ENDED,
    BUSY,
    BY_A_PERSON,
    FIRST_ANSWERED,
    INTERNAL,
    LEVEL_CHANGED,
    LOOK_IF_ANSWERED,
    PERSON_SENT_BEFORE,
    PERSON_UNCERTAIN,
    QUESTION_ENDED,
    ROW_SECONDS,
    VOIDED,
    Confirms,
    own_line,
)
from mcparr.writes.elicit import (
    CLOSED,
    NO_FIT,
    PAUSE_NOTE,
    TIMED_OUT,
    Approved,
    Busy,
    Pending,
    PersonAsker,
    PersonSettings,
    PromptTooLong,
    Refused,
    Veto,
    build_prompt,
    session_of,
)
from mcparr.writes.journal import LOCK_SECONDS, Entry, Journal
from mcparr.writes.limits import SERVER_STOPPED, Limit, Limits, Reason
from mcparr.writes.preview import (
    NOTHING,
    TIME_LIMIT,
    Call,
    Gate,
    Kept,
    Previews,
    Reply,
    Stop,
    ToAsk,
    declared_now,
    unmade,
    way_out,
)
from mcparr.writes.spec import PLAYING_BEGINS
from mcparr.writes.token import (
    Binding,
    Expired,
    PreviewInvalid,
    PreviewStore,
    Replay,
    Turn,
)
from mcparr.writes.where import where

if TYPE_CHECKING:
    from mcparr.service import McpService

_log = logging.getLogger("mcparr.writes.person")

CONFIRMED_BY: Final = BY_A_PERSON
NOT_ASKED: Final = f"MCParr's journal could not be written, so nobody was asked. {NOTHING}"
STOPPED: Final = SERVER_STOPPED
CUT_OFF: Final = "the call was cut off"
# The detail of the row for an answer that came after its question had closed. Its reason is the
# quiet one of the gate, so it counts toward no limit or pause.
LATE_ANSWER: Final = f"{Reason.GATE.value}; late answer"
# How long the ends of a closing server's questions go on waiting for the journal's locks while
# none of them is written: what one row waits. Past it each end still gets one short try, so that
# a lock which came free is used.
LAST_WRITES_SECONDS: Final = LOCK_SECONDS
LAST_TRY_SECONDS: Final = 0.02
# Between two ends, so that the end of a change which waits for the journal goes first.
BETWEEN_ENDS_SECONDS: Final = 0.005


def _noted(reply: Reply, *, after_yes: bool = False) -> Reply:
    """``reply`` to a call about a person's question, with :data:`PAUSE_NOTE` where a pause can
    follow: where it says to call again, and wherever the change did not go through,
    ``after_yes`` or in the answer kept from then, since each such end counts. A change that was
    made starts no pause. Nor does a question voided before its answer was judged, the one still
    waiting says its own time, and a refusal by a limit says its own, also where it is the answer
    kept.

    What the reply says is read from its first line alone (:func:`~mcparr.writes.confirm.own_line`),
    so no name of the app's counts. The note ends that line, so that it stays by what it is about
    and not after the change's lines."""
    if reply.outcome == "ok":
        return reply
    heading, first, rest = own_line(reply.text)
    kept = heading == f"{FIRST_ANSWERED}\n"
    again = "call again." in first or "preview again" in first
    if (
        PAUSE_NOTE in first
        or not (again or after_yes or kept)
        or first.endswith((VOIDED, LEVEL_CHANGED, TIME_LIMIT))
        or first.startswith(("Refused by a limit", PLAYING_BEGINS))
    ):
        return reply
    return replace(reply, text=f"{heading}{first} {PAUSE_NOTE}{rest}")


@dataclass(frozen=True)
class _Question:
    """What a question's answer needs, and what a later call with the answer finds it by."""

    token: str = field(repr=False)
    """The code of the preview, which only MCParr holds."""
    binding: Binding
    ask: ToAsk
    kept: Kept
    settings: PersonSettings
    declared: tuple[Literal, ...] = field(default=(), repr=False)
    """What the call that asked declared: every answer about this question is kept with it."""


class PersonConfirms:
    """The questions of one server process. Every method but the writing belongs to the event
    loop."""

    def __init__(
        self,
        service: McpService,
        previews: Previews,
        confirms: Confirms,
        *,
        journal: Journal,
        limits: Limits,
        store: PreviewStore,
        tell_pending: Callable[[], None],
    ) -> None:
        """It touches no disk."""
        self._service = service
        self._previews = previews
        self._confirms = confirms
        self._journal = journal
        self._limits = limits
        self._store = store
        # Threads of its own, with no limit: the end of a question waits for no other write's
        # turn. A wait that is given up leaves its thread to finish, so there can be more of
        # them than calls under way; each waits for one row at a time, and a bounded while.
        self._threads = anyio.CapacityLimiter(math.inf)
        # Once the server is closing: until when the ends wait for a lock, all of them together.
        self._last_until: float | None = None
        self._tell_pending = tell_pending
        self.asker = PersonAsker()
        # Set at the first question, so that a server that asks nobody sweeps nothing.
        self.asked = anyio.Event()
        # The questions that have no end yet, each with the row its end is written from.
        self._open: dict[str, Entry] = {}
        # What each question is about, each thing of a change of several by itself.
        self._about: dict[str, frozenset[str]] = {}
        # Those whose ``asked`` row is being written: an end waits for it.
        self._storing: set[str] = set()
        # For 2026-07-28: the questions by preview id, for as long as the store holds them.
        self._legs: dict[str, _Question] = {}
        # The ends still to be written.
        self._ends: dict[str, tuple[str, Entry]] = {}
        # Held by a thread from its look at an attempt to its row, so that one end is written.
        self._writing = threading.Lock()
        # The calls that wait for an end to be written.
        self._waiting: set[anyio.CancelScope] = set()

    async def answer(self, call: Call, ask: ToAsk) -> Reply:
        """Ask a person about the previewed change and, on a handshake-era connection, send it on
        a yes. It raises only where the call is cancelled."""
        call.person = True
        return await self._guarded(call, lambda: self._answer(call, ask))

    async def resume(self, call: Call) -> Reply:
        """Take the answer a 2026-07-28 client came back with. It raises only where the call is
        cancelled."""
        call.person = True
        return await self._guarded(call, lambda: self._resume(call))

    async def _guarded(self, call: Call, run: Callable[[], Awaitable[Reply]]) -> Reply:
        try:
            return _noted(await run(), after_yes=call.approved)
        except Stop as stop:
            return _noted(stop.reply, after_yes=call.approved)
        except Exception as error:  # noqa: BLE001 - no exception text reaches a client or the log
            _log.error(
                "%s: asking a person failed (%s at %s)",
                call.action.name,
                type(error).__name__,
                where(error),
            )
            text = INTERNAL
            if call.may_have_sent():
                text = PERSON_UNCERTAIN.format(app=call.action.app)
            elif call.answers and not call.in_turn:
                text = f"internal error. {PERSON_SENT_BEFORE}"
            return Reply("error", reasons.INTERNAL, text)
        finally:
            await self._ends_of_a_call()

    async def _ends_of_a_call(self) -> None:
        """Wait for the ends to be written before the call is answered. A stop ends the wait,
        or leaves it out: for a journal that does not answer it would outlast the time a stop
        has for answers, and close() writes what is left."""
        with anyio.move_on_after(ROW_SECONDS, shield=True) as scope:
            self._waiting.add(scope)
            try:
                if self._service.stopping:
                    scope.cancel()
                await self.write_ends()
            finally:
                self._waiting.discard(scope)

    def stopping(self) -> None:
        """A stop has begun: no call waits for the journal any longer."""
        for scope in self._waiting:
            scope.cancel()

    async def _answer(self, call: Call, ask: ToAsk) -> Reply:
        writes = ask.gate.runtime.writes
        settings = PersonSettings(
            elicit_seconds=writes.elicit_seconds,
            min_person_ms=writes.min_person_ms,
            person_clients=writes.person_clients,
            way_out=way_out(call.action, ask.plan, writes),
        )
        # Where the owner lets this action run without a question and this change needs one all
        # the same, a question that never went out leaves what it takes waiting too.
        try:
            return await self._ask(call, ask, settings)
        finally:
            if not call.asked_out and self._previews.could_run_unasked(
                call.action, ask.gate.runtime
            ):
                self._limits.unasked(self._previews.subject_of(call, ask.gate, ask.plan))

    def asks_about(self, references: frozenset[str]) -> bool:
        """Whether an open question takes any of ``references``."""
        return any(
            not references.isdisjoint(self._about.get(preview_id, frozenset()))
            for preview_id in self._open
        )

    async def _ask(self, call: Call, ask: ToAsk, settings: PersonSettings) -> Reply:
        async with self._previews.recording(call, ask.gate, ask.arguments):
            prompt = self._question(call, ask)
        await self._end_voided(ask.gate.principal, ask.gate.tier)
        async with self._previews.recording(call, ask.gate, ask.arguments):
            issued, binding, kept = self._previews.issue(
                call, ask.gate, ask.arguments, ask.plan, Confirmer.PERSON
            )
        about = self._previews.subject_of(call, ask.gate, ask.plan, attempt=issued.preview_id)
        self._limits.remember(about)
        self._about = {
            preview_id: found
            for preview_id, found in self._about.items()
            if preview_id in self._store
        }
        self._about[issued.preview_id] = about.references
        # The tuples that the store holds already: a question is kept as long as its preview.
        ask = replace(ask, plan=replace(ask.plan, declared=self._store.shared(ask.plan.declared)))
        declared = self._store.shared(declared_now(ask.plan))
        question = _Question(issued.token, binding, ask, kept, settings, declared)
        if call.ctx.session.protocol_version in MODERN_PROTOCOL_VERSIONS:
            self._legs = {
                preview_id: found
                for preview_id, found in self._legs.items()
                if preview_id in self._store
            }
            self._legs[issued.preview_id] = question
        async with self._store.confirming(issued.token, binding) as turn:
            assert isinstance(turn, Turn)  # noqa: S101 - a new code has no earlier answer
            call.in_turn = True
            return await self._turn(call, question, turn, prompt)

    # --- a later call, on 2026-07-28 --------------------------------------------------------------

    def _again(self, call: Call, question: _Question) -> Binding:
        """What this call says it answers, for the store to hold against what was asked: its
        token, its level, its arguments and what its client says of itself. The instance's address
        and credential are the question's, and a reload is looked for on its own."""
        request = call.ctx.request
        assert isinstance(request, HTTPConnection)  # noqa: S101 - may_see
        return replace(
            question.binding,
            tool=call.action.name,
            token_id=request.scope["user"].access_token.client_id,
            tier=self._previews.tier(call),
            arguments=self._previews.typed(call).model_dump(mode="json"),
            session=session_of(call.ctx),
        )

    async def _resume(self, call: Call) -> Reply:
        ended = Reply("refused", reasons.REFUSED, ANSWER_ENDED)
        # The same words as where the state does not pass: the journal's only after an answer.
        said = NO_FIT if call.responses is None else f"{NO_FIT} {LOOK_IF_ANSWERED}"
        no_fit = Reply("refused", reasons.REFUSED, said)
        preview_id = call.state
        assert preview_id is not None  # noqa: S101 - the harness routes by it
        question = self._legs.get(preview_id)
        if question is None:
            return await self._late(call, preview_id) or ended
        if (declined := await self._no(call, question)) is not None:
            return declined
        if not self._confirms.may_see(call):
            return no_fit
        # Held against the level it was asked at: a changed one is told as such, not as an end.
        level = self._previews.tier(call)
        binding = replace(self._again(call, question), tier=question.binding.tier)
        try:
            async with self._store.confirming(question.token, binding) as found:
                if isinstance(found, Replay):
                    await self._previews.build_replay(call, found)
                    return self._confirms.replay(found, FIRST_ANSWERED)
                call.in_turn = True
                call.instance = question.binding.instance
                return await self._take(call, question, found, level)
        except PreviewInvalid:
            if call.in_turn:
                raise
        # Gone from the store while the question was open: it ran out.
        if preview_id not in self._store:
            self._end(preview_id, "timed_out")
            return await self._late(call, preview_id) or ended
        # The question is there, and this is not the call it was asked for.
        return no_fit

    async def _late(self, call: Call, preview_id: str) -> Reply | None:
        said = await self.closed(call, preview_id)
        return None if said is None else Reply("refused", reasons.REFUSED, said)

    async def closed(self, call: Call, preview_id: str) -> str | None:
        """What to say to a call about a question that closed without an answer, or None where
        the journal does not show just that. ``preview_id`` is from a state that passed as this
        caller's own. An answer that comes with the call gets one row for the question, ever."""
        # What the sweeper does each second, done now, so that a question that ran out just now
        # has its end.
        self._store.sweep(self.expired)
        await self._ends_of_a_call()
        answered = call.responses is not None
        try:
            return await anyio.to_thread.run_sync(
                self._closed, call, preview_id, answered, limiter=self._confirms.pool
            )
        except Exception as error:  # noqa: BLE001 - then the vague words stand
            _log.warning("a closed question was not looked at (%s)", type(error).__name__)
            return None

    def _closed(self, call: Call, preview_id: str, answered: bool) -> str | None:
        with self._writing:
            rows = self._journal.rows(preview_id)
            late = [str(row["detail"]).startswith(LATE_ANSWER) for row in rows]
            ends = [row["event"] for row, one in zip(rows, late, strict=True) if not one]
            if ends != ["asked", "timed_out"]:
                return None
            if answered and not any(late):
                self._record_late(call, preview_id, rows[0])
        pause = self._limits.after_unanswered(preview_id)
        if pause is None:
            return f"{CLOSED} Call again."
        if pause.limit not in (Limit.COOLDOWN, Limit.BREAKER) or pause.lasts is None:
            return f"{CLOSED} {PAUSE_NOTE}"
        what = pause.limit.value
        return f"{CLOSED} {what[:1].upper()}{what[1:]} {pause.lasts}."

    def _record_late(self, call: Call, preview_id: str, asked: dict[str, object]) -> None:
        def text(column: str) -> str | None:
            value = asked[column]
            return value if isinstance(value, str) else None

        entry = Entry(
            token_id=text("token_id"),
            tier=text("tier"),
            client=call.client,
            address=call.address,
            tool=text("tool"),
            instance=text("instance"),
            action_class=text("class"),
            target=text("target"),
            target_ref=text("target_ref"),
            detail=LATE_ANSWER,
            # The target is read from the row, where it was masked already.
            declared=(),
        )
        try:
            self._journal.record("refused", entry, attempt=preview_id)
            self._limits.observe()
        except Exception as error:  # noqa: BLE001 - the answer is the same without the row
            _log.warning("a late answer was not recorded (%s)", type(error).__name__)

    async def _take(self, call: Call, question: _Question, turn: Turn, level: Tier) -> Reply:
        """The turn of a question that waits."""
        prompt = turn.prompt
        if prompt is None or turn.preview_id not in self._open:
            return Reply("refused", reasons.REFUSED, ANSWER_ENDED)
        if (why := self._why_void(question, level)) is not None:
            return self._void(turn.preview_id, turn, why, question.declared)
        return await self._turn(call, question, turn, prompt)

    def waits_for(self, call: Call) -> bool:
        """Whether a question of this call's token has no end yet and could be answered by a
        later call."""
        request = call.ctx.request
        if not isinstance(request, HTTPConnection):
            return False
        user = request.scope.get("user")
        return isinstance(user, AuthenticatedUser) and any(
            question.binding.token_id == user.access_token.client_id and preview_id in self._open
            for preview_id, question in self._legs.items()
        )

    def says_no(self, call: Call) -> bool:
        """Whether this call brings a no to a question that waits."""
        preview_id = call.state or ""
        return preview_id in self._legs and self._said_no(call, preview_id) is not None

    def _said_no(self, call: Call, preview_id: str) -> Refused | None:
        if preview_id not in self._open:
            return None
        params = types.CallToolRequestParams(
            name=call.action.name, input_responses=call.responses, request_state=call.state
        )
        return self.asker.said_no(params, preview_id)

    async def _no(self, call: Call, question: _Question) -> Reply | None:
        """End the question where this call says no to it, whatever is offered now: after a
        reload, with the caller's level lowered, the action switched off or the lease away. A
        person who said no is not overtaken by a later yes. The token, the tool, the arguments and
        the client have to be the question's. None for every other call."""
        preview_id = call.state or ""
        answer = self._said_no(call, preview_id)
        if answer is None:
            return None
        try:
            # The level is left out: a lowered one takes no right to say no.
            binding = replace(self._again(call, question), tier=question.binding.tier)
            async with self._store.confirming(question.token, binding) as found:
                if isinstance(found, Replay):
                    await self._previews.build_replay(call, found)
                    return self._confirms.replay(found, FIRST_ANSWERED)
                if found.prompt is None:
                    return None
                call.in_turn = True
                call.instance = question.binding.instance
                if not self._end(
                    preview_id,
                    answer.event.value,
                    detail=answer.reason,
                    confirmed_by=CONFIRMED_BY,
                    latency_ms=answer.latency_ms,
                ):
                    return None
                reply = Reply("refused", reasons.REFUSED, answer.message)
                self._confirms.keep(found, reply, question.declared)
                return reply
        except PreviewInvalid:
            return None

    async def _end_voided(self, principal: str, level: Tier) -> None:
        """End the parked questions of the token of ``principal`` that a reload or a change of its
        level voided: no answer to one can send, and it would keep the next question from being
        asked until its preview ran out."""
        voided = [
            (preview_id, question, why)
            for preview_id, question in self._legs.items()
            if question.binding.token_id == principal
            and preview_id in self._open
            and (why := self._why_void(question, level)) is not None
        ]
        for preview_id, question, why in voided:
            with contextlib.suppress(PreviewInvalid):  # over already: the sweeper's
                async with self._store.confirming(question.token, question.binding) as found:
                    if not isinstance(found, Replay) and preview_id in self._open:
                        self._void(preview_id, found, why, question.declared)
        if voided:  # written before the next question's own row
            await self._ends_of_a_call()

    def _why_void(self, question: _Question, level: Tier) -> str | None:
        """Why no answer to ``question`` can send from a caller of ``level``, or None."""
        if self._previews.lapsed(question.kept):
            return TIME_LIMIT
        if self._service.runtime is not question.ask.gate.runtime:
            return VOIDED
        return LEVEL_CHANGED if level is not question.binding.tier else None

    def _void(self, preview_id: str, turn: Turn, why: str, declared: tuple[Literal, ...]) -> Reply:
        reason = reasons.SWITCHED_OFF if why == TIME_LIMIT else reasons.REFUSED
        reply = Reply("refused", reason, why)
        self._end(preview_id, "refused", detail=Reason.VOIDED.value)
        self._confirms.keep(turn, reply, declared)
        return reply

    async def kept_answer(self, call: Call) -> Reply | None:
        """For an action the caller is not offered now: the answer the first answer to this
        question got, a no to it, or None. Nothing is run or sent."""
        question = self._legs.get(call.state or "")
        if question is None:
            return None
        if (declined := await self._no(call, question)) is not None:
            await self._ends_of_a_call()
            return declined
        if not self._confirms.may_see(call):
            return None
        try:
            async with self._store.confirming(question.token, self._again(call, question)) as found:
                if isinstance(found, Replay):
                    await self._previews.build_replay(call, found)
                    return _noted(self._confirms.replay(found, FIRST_ANSWERED))
                preview_id = found.preview_id
                if preview_id in self._open and self._previews.lapsed(question.kept):
                    # No yes can send any longer: the question ends, and the call is told why.
                    call.instance = question.binding.instance
                    reply = self._void(preview_id, found, TIME_LIMIT, question.declared)
                    await self._ends_of_a_call()
                    return reply
                found.park()  # the question stays as it was
        except (Stop, PreviewInvalid):
            pass
        return None

    def _question(self, call: Call, ask: ToAsk) -> str:
        """What the person reads, with nothing in it that the assistant would not be shown, and
        no numbered marker."""
        held = self._service.held_since(call.began)
        app = call.action.service
        peers = [one.name for one in ask.gate.runtime.config.instances if one.kind == app]
        # The app's own name tells nothing apart where there is one of its kind. A second one
        # added later needs a reload, which voids the question.
        alone = peers == [app]  # both are lowercase: a name cannot be anything else
        with holding(held):
            try:
                return build_prompt(
                    instance=None if alone else held.credentials.scrub(ask.gate.instance),
                    action=call.action,
                    plan=ask.plan,
                    mask=lambda text: plain_markers(self._service.mask(text)),
                    own=lambda text: plain_markers(self._service.mask_own(text)),
                )
            except PromptTooLong as error:
                raise unmade(str(error)) from None

    async def _turn(self, call: Call, question: _Question, turn: Turn, prompt: str) -> Reply:
        """Ask, or judge the answer that came, and act on it."""
        preview_id = turn.preview_id

        async def before_ask() -> Veto | None:
            return await self._record_asked(call, question, preview_id)

        try:
            answer = await self.asker.ask(
                call.ctx,
                types.CallToolRequestParams(
                    name=call.action.name,
                    arguments=call.arguments,
                    input_responses=call.responses,
                    request_state=call.state,
                ),
                turn,
                prompt,
                question.settings,
                before_ask,
            )
        except PreviewInvalid:
            # The preview ran out: before the question, or while it waited.
            shown = self._end(preview_id, "timed_out")
            return Reply("refused", reasons.REFUSED, TIMED_OUT if shown else QUESTION_ENDED)
        except anyio.get_cancelled_exc_class():
            detail = STOPPED if self._service.stopping else CUT_OFF
            self._end(preview_id, "cancelled", detail=detail)
            raise
        except Exception:
            self._end(preview_id, "refused", detail=Reason.ELICIT_ERROR.value)
            raise
        if isinstance(answer, Pending):
            return Reply("ok", None, "", pending=answer.result)
        if isinstance(answer, Busy):
            return Reply("refused", reasons.REFUSED, answer.message)
        if isinstance(answer, Refused):
            reply = Reply("refused", reasons.REFUSED, answer.message)
            if answer.parked:  # nothing was judged: the question waits on
                return reply
            ended = self._end(
                preview_id,
                answer.event.value,
                detail=answer.reason,
                confirmed_by=CONFIRMED_BY if answer.shown or call.answers else None,
                latency_ms=answer.latency_ms,
            )
            # The sweeper or close() ended a question that was out: the answer says what the
            # journal holds, not what came too late.
            if answer.shown and not ended:
                reply = Reply("refused", reasons.REFUSED, QUESTION_ENDED)
            with contextlib.suppress(PreviewInvalid):
                self._confirms.keep(turn, reply, question.declared)
            return reply
        assert isinstance(answer, Approved)  # noqa: S101 - the last of the four
        call.approved = True
        return await self._yes(call, question, turn, answer)

    async def _yes(self, call: Call, question: _Question, turn: Turn, answer: Approved) -> Reply:
        ask, binding, kept = question.ask, question.binding, question.kept
        entry = self._open.pop(turn.preview_id, None)
        if entry is None:  # its end is decided already, so nothing may be sent
            return Reply("refused", reasons.REFUSED, QUESTION_ENDED)
        try:
            # As for a code: the wait before the row ends, well before the call's own time.
            with anyio.move_on_after(self._confirms.prepare_seconds) as patience:
                async with self._confirms.recording_cut_off(call, ask.gate, turn):
                    kept = await self._confirms.checked(
                        call, ask.arguments, ask.gate, turn, kept, person=True
                    )
                    return await self._confirms.send_previewed(
                        call,
                        ask.arguments,
                        binding,
                        ask.gate,
                        turn,
                        kept,
                        time.monotonic(),
                        patience,
                        confirmed_by=CONFIRMED_BY,
                        latency_ms=answer.latency_ms,
                    )
            return Reply("error", reasons.TIMED_OUT, f"{BUSY} {NOTHING}")
        finally:
            # Written only where the change's own path left the attempt without an end, as where
            # its row could not be stored.
            self._decide(
                turn.preview_id,
                "refused",
                entry,
                detail=Reason.AFTER_TOKEN.value,
                confirmed_by=CONFIRMED_BY,
                latency_ms=answer.latency_ms,
            )

    async def _record_asked(self, call: Call, question: _Question, preview_id: str) -> Veto | None:
        """Count the question against the limits and record it, right before it goes out."""
        ask, kept = question.ask, question.kept
        gate: Gate = ask.gate
        if self._previews.lapsed(kept):
            await self._previews.record(
                call, Reason.GATE, gate.token_id, gate.tier, plan=ask.plan, attempt=preview_id
            )
            return Veto(TIME_LIMIT, Reason.GATE.value)
        subject = self._previews.subject_of(call, gate, ask.plan, attempt=preview_id)
        refusal = await anyio.to_thread.run_sync(
            self._limits.prompt, subject, limiter=self._confirms.pool
        )
        if refusal is not None:
            self._confirms.tell_owner(refusal)
            await self._previews.record(
                call,
                Reason.LIMIT,
                gate.token_id,
                gate.tier,
                plan=ask.plan,
                state=kept.fingerprint,
                attempt=preview_id,
                limit=refusal,
            )
            return Veto(refusal.message, Reason.LIMIT.value)
        entry = self._confirms.entry(
            call,
            gate,
            plan=ask.plan,
            state=kept.fingerprint,
            confirmed_by=None,
            latency_ms=None,
        )
        # Open from before the row: a cancel while it is written still ends the question.
        self._open[preview_id] = entry
        self._storing.add(preview_id)
        try:
            await anyio.to_thread.run_sync(
                self._store_asked, preview_id, entry, limiter=self._confirms.pool
            )
        except Exception as error:  # noqa: BLE001 - then nobody is asked
            _log.warning("a question was not recorded (%s)", type(error).__name__)
            return Veto(NOT_ASKED, Reason.ELICIT_ERROR.value)
        finally:
            self._storing.discard(preview_id)
        call.asked_out = True
        self.asked.set()
        if preview_id not in self._open:
            return Veto(QUESTION_ENDED, Reason.ELICIT_ERROR.value)
        modern = call.ctx.session.protocol_version in MODERN_PROTOCOL_VERSIONS
        if call.deadline is not None and not modern:
            # This call alone may wait for the person on top of its own time.
            call.deadline.deadline += question.settings.elicit_seconds
        return None

    def _store_asked(self, preview_id: str, entry: Entry) -> None:
        self._journal.record("asked", entry, attempt=preview_id)

    def _end(
        self,
        preview_id: str,
        event: str,
        *,
        detail: str | None = None,
        confirmed_by: str | None = None,
        latency_ms: int | None = None,
    ) -> bool:
        """Decide the end of an open question; False where there is none."""
        entry = self._open.pop(preview_id, None)
        if entry is None:
            return False
        self._decide(
            preview_id,
            event,
            entry,
            detail=detail,
            confirmed_by=confirmed_by,
            latency_ms=latency_ms,
        )
        return True

    def _decide(
        self,
        preview_id: str,
        event: str,
        asked: Entry,
        *,
        detail: str | None,
        confirmed_by: str | None,
        latency_ms: int | None,
    ) -> None:
        # What the row of the question says of a value that was withheld is kept.
        held = asked.detail
        if held is not None:
            detail = held if detail is None else f"{detail}; {held}"
        entry = replace(asked, detail=detail, confirmed_by=confirmed_by, latency_ms=latency_ms)
        self._ends[preview_id] = (event, entry)

    def expired(self, expired: Expired) -> None:
        """The sweeper's: a preview ran out while a person was asked about it."""
        self._end(expired.preview_id, "timed_out")

    def end_all(self) -> None:
        """End every question that is still open, for a server that is closing. Nothing is sent
        on a yes that comes after this. From now the ends wait :data:`LAST_WRITES_SECONDS` in
        all for the journal, so that a lock that is never given holds the stop that long, and
        not that long for each."""
        self._last_until = time.monotonic() + LAST_WRITES_SECONDS
        for preview_id in list(self._open):
            self._end(preview_id, "cancelled", detail=STOPPED)

    @property
    def pending(self) -> bool:
        """Whether the end of a question waits to be written."""
        return bool(self._ends)

    async def write_ends(self) -> None:
        """Write the ends that wait, all of them in one worker thread: whoever stops waiting for
        it, as close() does, the thread goes on to the last one. One that cannot be written is
        kept for the next time."""
        waiting = [
            (preview_id, event, entry)
            for preview_id, (event, entry) in list(self._ends.items())
            if preview_id not in self._storing
        ]
        if not waiting:
            return
        await anyio.to_thread.run_sync(
            self._write_all, waiting, abandon_on_cancel=True, limiter=self._threads
        )
        self._tell_pending()

    def _write_all(self, waiting: list[tuple[str, str, Entry]]) -> None:
        for preview_id, event, entry in waiting:
            try:
                self._write_end(preview_id, event, entry)
            except Exception as error:  # noqa: BLE001 - tried again later
                _log.warning("the end of a question is not recorded yet (%s)", type(error).__name__)
                continue
            self._ends.pop(preview_id, None)
            if self._last_until is not None:
                self._last_until = time.monotonic() + LAST_WRITES_SECONDS
            # This process's lock is not given in turn: without a pause the next end takes it
            # back before a writer that waits for it has woken.
            time.sleep(BETWEEN_ENDS_SECONDS)

    def _write_end(self, preview_id: str, event: str, entry: Entry) -> None:
        with self._writing:
            # Only an attempt that was asked about and has no end yet gets one: a row may have
            # been stored by a write that then failed.
            if {row["event"] for row in self._journal.rows(preview_id)} != {"asked"}:
                return
            wait = None
            if self._last_until is not None:
                wait = max(self._last_until - time.monotonic(), LAST_TRY_SECONDS)
            self._journal.record(event, entry, attempt=preview_id, wait=wait)
        self._limits.observe()
