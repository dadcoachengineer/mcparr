"""The one-time code that confirms a previewed change, and the store of previews.

A preview gets a token: a random preview id and an HMAC, under a key made when the store is made
and held only in memory, of what the confirming call has to repeat (:class:`Binding`). The HMAC is
compared in constant time before the store is read. What only the preview knows (the state it
read, when it was made and which session made it) is held in memory with a second HMAC over every
claim. A restart drops the key and the store, so it voids every preview.

The store lets one call confirm a preview. A later call with the same token waits for that one and
gets its answer, and is never told to send. The life of a preview::

    PREVIEWED -> CONFIRMING -> SENDING -> SETTLED
                  CONFIRMING -> AWAITING (a person is asked) -> CONFIRMING
                  CONFIRMING -> PREVIEWED (given back: nothing may be done now)

Use it so::

    async with store.confirming(token, binding) as turn:
        if isinstance(turn, Replay):
            return turn.answer
        ...                              # ask a person where turn.needs_person
        if not turn.check_state(plan):   # the plan read again
            ...
        turn.sending()                   # last thing before the one request
        turn.settle(answer)

Leaving the block without :meth:`Turn.settle`, :meth:`Turn.park` or :meth:`Turn.give_back` uses
the token up, and whoever waits is told whether anything may have been sent.

Every method but the waiting is synchronous and belongs to one event loop: that is what makes the
change of state one compare-and-set.

No error, ``repr`` or log line here holds a token, the key or an argument.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Final

import anyio

from mcparr.safety.masker import Literal, call_declared
from mcparr.writes.classes import ActionClass, Confirmer, Tier, allows
from mcparr.writes.spec import Plan

_LOGGER: Final = logging.getLogger(__name__)

PREVIEW_SECONDS: Final = 300
"""How long a preview can be confirmed, unless the owner sets another time."""
MIN_PREVIEW_SECONDS: Final = 60
MAX_PREVIEW_SECONDS: Final = 1800
MIN_PERSON_SECONDS: Final = 240
"""The least time a preview that a person confirms can be answered."""
KEEP_SECONDS: Final = 900
"""How long the answer to a confirmed preview is kept, for a call that is sent again."""

MAX_LIVE_PER_CALLER: Final = 256
MAX_HELD_PER_CALLER: Final = 384
"""Live previews and kept answers of one caller."""
MAX_HELD: Final = 1536
"""Live previews and kept answers in all."""
MAX_ARGUMENT_BYTES: Final = 8 * 1024
MAX_PLAN_BYTES: Final = 32 * 1024
MAX_PROMPT_CHARS: Final = 4000
MAX_ANSWER_BYTES: Final = 16 * 1024
MAX_NAME_CHARS: Final = 1024
"""The longest name, origin or session that is taken: each is kept with its preview."""
_MAX_DEPTH: Final = 16

INVALID: Final = "This preview is no longer valid; preview again."
TOO_MANY: Final = (
    "Too many changes are waiting or were just answered. Wait until one is confirmed or runs out, "
    "then preview again. Nothing was sent."
)


def prompt_open(seconds: float) -> str:
    """What a second change is told while a question waits that runs out in ``seconds``."""
    minutes = max(1, math.ceil(seconds / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return (
        "Nothing was sent. A question with this token is still waiting, here or in another "
        f"conversation: answer it there, or call again when it has run out, in up to {minutes} "
        f"{unit}."
    )


CHANGED: Final = "What this preview showed has changed. Nothing was sent."
NOTHING_SENT: Final = "This confirmation ended early and nothing was sent; preview again."
MAY_HAVE_SENT: Final = (
    "It cannot be told whether the change was made: this confirmation ended early. It will not be "
    "sent again. Look in the app before doing anything else."
)
ANSWER_NOT_KEPT: Final = (
    "This preview was already confirmed, and the answer was too long to keep. It will not be sent "
    "again. Look in the app for the result."
)

_ID_BYTES: Final = 16
_TAG_BYTES: Final = 32
# 48 bytes are exactly 64 characters, so one token has one spelling.
_TOKEN: Final = re.compile(r"[A-Za-z0-9_-]{64}")


class PreviewError(Exception):
    """The store refused. The message is fixed text that may be shown to the caller."""


class PreviewInvalid(PreviewError):
    def __init__(self) -> None:
        super().__init__(INVALID)


class TooManyPreviews(PreviewError):
    def __init__(self) -> None:
        super().__init__(TOO_MANY)


class PromptOpen(PreviewError):
    def __init__(self, seconds: float) -> None:
        super().__init__(prompt_open(seconds))


class Unencodable(PreviewError):
    """A value has no one way to be written, or is too large. It is not named."""

    def __init__(self) -> None:
        super().__init__("This change cannot be previewed safely. Nothing was sent.")


def _text(value: str) -> str:
    """A lone surrogate is refused: written as ASCII escapes, a pair of them would read as the
    one character they stand for in UTF-16."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise Unencodable from None
    return value


def _plain(value: object, depth: int = 0) -> object:
    """``value`` as JSON's own types. Only those types are taken, exactly: a subclass, such as an
    enumeration that is also a ``str``, would be written as the thing it is not."""
    if depth > _MAX_DEPTH:
        raise Unencodable
    if value is None or type(value) is bool or type(value) is int or type(value) is float:
        return value  # a float that is not finite is refused where it is written
    if type(value) is str:
        return _text(value)
    if type(value) is list or type(value) is tuple:
        return [_plain(item, depth + 1) for item in value]
    if isinstance(value, Mapping):
        plain: dict[str, object] = {}
        for key, item in value.items():
            if type(key) is not str or key in plain:
                raise Unencodable
            plain[_text(key)] = _plain(item, depth + 1)
        return plain
    raise Unencodable


def canonical(value: object) -> bytes:
    """The one spelling of ``value`` as JSON: keys sorted, no spaces, UTF-8 as it is. Two values
    that differ in JSON's terms give different bytes (``1``, ``1.0``, ``true`` and ``"1"`` all
    differ, and text is not normalized). A list and a tuple are the same array."""
    try:
        written = json.dumps(
            _plain(value),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except ValueError:  # an integer too long to write; its message is not passed on
        raise Unencodable from None
    return written.encode("utf-8")


def _plan_bytes(plan: Plan) -> bytes:
    """Everything a later plan must find unchanged: the facts, and also the target and the changes,
    so that a plan that would now do something else never matches."""
    return canonical(
        {
            "target": [plan.target.identity, plan.target.title, plan.target.path_tail],
            "changes": [[change.field, change.old, change.new] for change in plan.changes],
            "no_change": plan.no_change,
            "facts": plan.facts,
            "reasons": sorted(reason.name for reason in plan.person_reasons),
            "privacy": None if plan.privacy is None else plan.privacy.name,
            "items": plan.items,
            "parts": plan.parts,
        }
    )


def fingerprint(plan: Plan) -> str:
    """The SHA-256 of the state a plan read."""
    return hashlib.sha256(_plan_bytes(plan)).hexdigest()


def _same(one: str, other: str) -> bool:
    return hmac.compare_digest(
        one.encode("utf-8", "surrogatepass"), other.encode("utf-8", "surrogatepass")
    )


@dataclass(frozen=True, kw_only=True)
class Binding:
    """What a preview is made for, and what the call that confirms it must repeat.

    ``arguments`` are the validated arguments with every default, without ``confirm_token``.
    ``token_id`` names the caller's bearer token (never its secret). ``session`` names the session
    or client that asks; it matters only for a preview that a person confirms."""

    tool: str
    instance: str
    origin: str = field(repr=False)
    action_class: ActionClass
    token_id: str
    tier: Tier
    arguments: Mapping[str, object] = field(repr=False)
    session: str = field(default="", repr=False)

    def _claims(self) -> dict[str, object]:
        if not allows(self.tier, self.action_class):
            raise PreviewInvalid
        names = (self.tool, self.instance, self.origin, self.token_id)
        if not all(type(name) is str and name for name in names) or type(self.session) is not str:
            raise PreviewInvalid
        if any(len(name) > MAX_NAME_CHARS for name in (*names, self.session)):
            raise PreviewInvalid
        arguments = {
            name: value for name, value in self.arguments.items() if name != "confirm_token"
        }
        if len(canonical(arguments)) > MAX_ARGUMENT_BYTES:
            raise Unencodable
        return {
            "version": 1,
            "tool": self.tool,
            "instance": self.instance,
            "origin": self.origin,
            "class": self.action_class.value,
            "token_id": self.token_id,
            "tier": self.tier.value,
            "arguments": arguments,
        }


@dataclass(frozen=True)
class Issued:
    preview_id: str
    token: str = field(repr=False)
    seconds: float
    """How long the preview can be confirmed."""
    fingerprint: str


@dataclass(frozen=True)
class Replay:
    """The answer an earlier call with this token got. ``sent`` says a request may have gone to
    the app for it."""

    answer: str = field(repr=False)
    sent: bool
    declared: tuple[Literal, ...] = field(default=(), repr=False)
    """What that call had declared sensitive, so that the answer can be masked again by the
    setting as it is now. Kept in memory with the answer, and nowhere else."""


@dataclass(frozen=True)
class Expired:
    """A preview whose time ran out while a person was being asked."""

    preview_id: str
    token_id: str
    tool: str
    instance: str
    action_class: ActionClass
    target: str = field(repr=False)


class _State(Enum):
    PREVIEWED = "previewed"
    CONFIRMING = "confirming"
    AWAITING = "awaiting_person"
    SENDING = "sending"
    SETTLED = "settled"


@dataclass(eq=False, repr=False)
class _Entry:
    preview_id: str
    binding: Binding
    """Without its arguments, which are not kept."""
    plan: Plan | None
    issued_at: float
    seal: bytes
    deadline: float
    wall_deadline: float
    needs_person: bool
    state: _State = _State.PREVIEWED
    holder: Turn | None = None
    released: anyio.Event | None = None
    prompt: str | None = None
    answer_by: float | None = None
    """Until when the call that asked waits, where that ends before the preview does."""
    accepted: bool = False
    answer: str = ""
    sent: bool = False
    forget_at: float = math.inf
    declared: tuple[Literal, ...] = field(default=(), repr=False)


class Turn:
    """The one call that may act on a preview, for as long as its ``confirming`` block runs.
    Every method raises :class:`PreviewInvalid` once the turn has ended."""

    def __init__(
        self, store: PreviewStore, entry: _Entry, claims: dict[str, object], session: str
    ) -> None:
        self._store = store
        self._entry = entry
        self._claims = claims
        self._session = session
        self._matched = False

    def __repr__(self) -> str:
        return f"<turn of preview {self._entry.preview_id}>"

    def _live(self, *states: _State) -> _Entry:
        entry = self._entry
        if entry.holder is not self or entry.state not in states:
            raise PreviewInvalid
        return entry

    def _in_time(self, *states: _State) -> _Entry:
        self._store._expire()
        entry = self._live(*states)
        if self._store._left(entry) <= 0:
            raise PreviewInvalid
        return entry

    @property
    def preview_id(self) -> str:
        return self._entry.preview_id

    @property
    def plan(self) -> Plan:
        """The plan the preview was made from, without the app's own object."""
        plan = self._live(_State.CONFIRMING, _State.AWAITING).plan
        if plan is None:
            raise PreviewInvalid
        return plan

    @property
    def needs_person(self) -> bool:
        return self._entry.needs_person

    @property
    def prompt(self) -> str | None:
        """What a person was already asked, where this preview is waiting for the answer."""
        entry = self._entry
        return entry.prompt if entry.state is _State.AWAITING else None

    @property
    def seconds_left(self) -> float:
        return max(0.0, self._store._left(self._entry))

    def ask(self, prompt: str, *, within: float | None = None) -> None:
        """A person is about to be asked. The call asking must come from the session that made
        the preview. A preview made for the model keeps its deadline, which is not made longer for
        the person: see :attr:`seconds_left` before asking. A state checked before the question
        counts for nothing after it. ``within`` says for how long the call that asks waits for
        the answer, where that is less than the preview has.

        One caller has one question open at a time: a second one raises :class:`PromptOpen`, ends
        the turn and leaves this preview unused."""
        entry = self._in_time(_State.CONFIRMING)
        if len(prompt) > MAX_PROMPT_CHARS or entry.accepted:
            raise PreviewInvalid
        if not entry.binding.session or not _same(self._session, entry.binding.session):
            raise PreviewInvalid
        waits = self._store._asking(entry.binding.token_id)
        if waits is not None:
            entry.state = _State.PREVIEWED
            self._store._release(entry)
            raise PromptOpen(waits)
        entry.answer_by = None if within is None else self._store._clock() + within
        self._matched = False
        entry.needs_person = True
        entry.prompt = prompt
        entry.state = _State.AWAITING

    def park(self) -> None:
        """End the turn and keep waiting: the person's answer comes with a later call."""
        entry = self._in_time(_State.AWAITING)
        self._store._release(entry)

    def give_back(self) -> None:
        """End the turn and leave the preview as it was, so that the same token can be confirmed
        again: for a check that says nothing may be done now. The preview's life is not made
        longer, and where it is over, whoever comes next is told so. A state checked in this turn
        counts for nothing.

        Only for a turn in which nobody was asked and nothing was sent. It raises after
        :meth:`ask`, :meth:`accept`, :meth:`sending` or :meth:`settle`, and in a later call that
        takes up a parked question: there :meth:`park` is the way to keep the question open."""
        entry = self._live(_State.CONFIRMING)
        if entry.accepted:
            raise PreviewInvalid
        self._matched = False
        entry.state = _State.PREVIEWED
        self._store._release(entry)

    def accept(self) -> None:
        """The person said yes, and in time. The state has to be checked again after this."""
        entry = self._in_time(_State.AWAITING)
        self._matched = False
        entry.accepted = True
        entry.state = _State.CONFIRMING

    def check_state(self, plan: Plan) -> bool:
        """Whether the plan read now is the one that was previewed. Where it is not, nothing can
        be sent in this turn."""
        entry = self._live(_State.CONFIRMING)
        seal = self._store._seal(
            entry.preview_id,
            self._claims,
            entry.binding.session,
            fingerprint(plan),
            entry.issued_at,
        )
        self._matched = hmac.compare_digest(seal, entry.seal)
        return self._matched

    def sending(self) -> None:
        """The request is about to go. It passes once, after :meth:`check_state` found the state
        unchanged and, where a person confirms, after :meth:`accept`."""
        entry = self._live(_State.CONFIRMING)
        if not self._matched or (entry.needs_person and not entry.accepted):
            raise PreviewInvalid
        entry.state = _State.SENDING
        entry.sent = True

    def settle(self, answer: str, declared: tuple[Literal, ...] | None = None) -> None:
        """Keep the answer and end the turn. Whoever waits or calls again gets it. Too late for
        an unanswered question, it raises, and the question is handed to the sweeper.
        ``declared`` are the values kept with the answer; with none given, the running call's."""
        self._store._expire()
        entry = self._live(_State.CONFIRMING, _State.AWAITING, _State.SENDING)
        self._store._settle(entry, answer, declared)

    def _abandon(self) -> None:
        """The block was left. A turn that did not settle, park or give back uses the token
        up."""
        self._store._expire()
        entry = self._entry
        if entry.holder is self:
            self._store._settle(entry, MAY_HAVE_SENT if entry.sent else NOTHING_SENT)


class PreviewStore:
    """The previews of this process. ``clock`` is monotonic, ``wall`` is the time of day. A preview
    ends when either says its life is over, so neither can make it longer: the monotonic clock
    may stand still while a machine sleeps, and the time of day can be set back."""

    def __init__(
        self,
        *,
        preview_seconds: int = PREVIEW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        if type(preview_seconds) is not int or not (
            MIN_PREVIEW_SECONDS <= preview_seconds <= MAX_PREVIEW_SECONDS
        ):
            raise ValueError("a preview lives from 1 to 30 minutes")
        self.preview_seconds: Final = preview_seconds
        self.person_seconds: Final = max(preview_seconds, MIN_PERSON_SECONDS)
        self._clock = clock
        self._wall = wall
        self._key: Final = secrets.token_bytes(32)
        self._entries: dict[str, _Entry] = {}
        self._expired: deque[Expired] = deque(maxlen=MAX_HELD)

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, preview_id: object) -> bool:
        """Whether this preview, or its answer, is still held. It drops nothing."""
        return preview_id in self._entries

    def shared(self, declared: tuple[Literal, ...]) -> tuple[Literal, ...]:
        """``declared``, or the equal tuple that a preview or an answer holds already. The changes
        on one app's torrent list each declare its thousands of values: without this every one of
        them would be held once more, for as long as its answer is kept."""
        seen: set[int] = set()
        for entry in self._entries.values():
            held = (entry.declared, () if entry.plan is None else entry.plan.declared)
            for other in held:
                if other and id(other) not in seen:
                    if other == declared:
                        return other
                    seen.add(id(other))
        return declared

    def issue(self, binding: Binding, plan: Plan, *, confirmer: Confirmer) -> Issued:
        """Keep a preview and give its token. Refuses, and keeps nothing, where a limit is reached:
        no preview and no kept answer is ever dropped to make room."""
        claims = binding._claims()
        if plan.no_change:
            raise PreviewInvalid
        # A person for anything but a plain "model", and whatever is said for a destructive
        # action and for a plan that gives a reason.
        person = (
            confirmer is not Confirmer.MODEL
            or binding.action_class is ActionClass.DESTRUCTIVE
            or bool(plan.person_reasons)
        )
        if person and not binding.session:
            raise PreviewInvalid
        written = _plan_bytes(plan)
        if len(written) > MAX_PLAN_BYTES:
            raise Unencodable
        self._expire()
        mine = [e for e in self._entries.values() if e.binding.token_id == binding.token_id]
        live = sum(1 for e in mine if e.state is not _State.SETTLED)
        if (
            live >= MAX_LIVE_PER_CALLER
            or len(mine) >= MAX_HELD_PER_CALLER
            or len(self._entries) >= MAX_HELD
        ):
            raise TooManyPreviews

        raw_id = secrets.token_bytes(_ID_BYTES)
        preview_id = raw_id.hex()
        state = hashlib.sha256(written).hexdigest()
        issued_at = self._wall()
        seconds = self.person_seconds if person else self.preview_seconds
        self._entries[preview_id] = _Entry(
            preview_id=preview_id,
            binding=replace(binding, arguments={}),
            # A copy of the facts, so that the caller's own cannot change what was previewed.
            plan=replace(
                plan,
                facts=json.loads(written)["facts"],
                raw=None,
                declared=self.shared(plan.declared),
            ),
            issued_at=issued_at,
            seal=self._seal(preview_id, claims, binding.session, state, issued_at),
            deadline=self._clock() + seconds,
            wall_deadline=issued_at + seconds,
            needs_person=person,
        )
        token = base64.urlsafe_b64encode(raw_id + self._tag(preview_id, claims)).decode("ascii")
        return Issued(preview_id=preview_id, token=token, seconds=seconds, fingerprint=state)

    @contextlib.asynccontextmanager
    async def confirming(self, token: str, binding: Binding) -> AsyncIterator[Turn | Replay]:
        """The turn to act on the preview of ``token``, or the answer it already got. Waits while
        another call has the turn. Raises :class:`PreviewInvalid` for anything else."""
        preview_id, claims = self._verify(token, binding)
        while True:
            self._expire()
            entry = self._entries.get(preview_id)
            if entry is None or (
                entry.needs_person and not _same(binding.session, entry.binding.session)
            ):
                raise PreviewInvalid
            if entry.state is _State.SETTLED:
                yield Replay(entry.answer, entry.sent, entry.declared)
                return
            if entry.released is None:
                break
            await entry.released.wait()

        turn = Turn(self, entry, claims, binding.session)
        entry.holder = turn
        entry.released = anyio.Event()
        if entry.state is _State.PREVIEWED:
            entry.state = _State.CONFIRMING
        try:
            yield turn
        finally:
            turn._abandon()

    def sweep(self, on_expired: Callable[[Expired], None]) -> None:
        """Drop what is over, and hand each preview that ran out while a person was asked to
        ``on_expired``, once. One that it raises on is handed over again by the next sweep. Call
        it from a loop: nothing here runs by itself."""
        self._expire()
        for _ in range(len(self._expired)):
            if not self._expired:  # a sweep from inside the callback took the rest
                break
            expired = self._expired.popleft()
            try:
                on_expired(expired)
            except Exception as error:  # noqa: BLE001 - the others must still be handed over
                self._expired.append(expired)
                _LOGGER.error("an expired confirmation was not recorded: %s", type(error).__name__)

    def _verify(self, token: str, binding: Binding) -> tuple[str, dict[str, object]]:
        """The preview id of a token made here for exactly this call. Reads no entry."""
        if type(token) is not str or _TOKEN.fullmatch(token) is None:
            raise PreviewInvalid
        data = base64.urlsafe_b64decode(token)
        preview_id = data[:_ID_BYTES].hex()
        try:
            claims = binding._claims()
            tag = self._tag(preview_id, claims)  # nests the arguments deeper than they were
        except Unencodable:
            raise PreviewInvalid from None
        if not hmac.compare_digest(data[_ID_BYTES:], tag):
            raise PreviewInvalid
        return preview_id, claims

    def _mac(self, message: object) -> bytes:
        return hmac.digest(self._key, canonical(message), "sha256")

    def _tag(self, preview_id: str, claims: dict[str, object]) -> bytes:
        return self._mac(["call", preview_id, claims])

    def _seal(
        self,
        preview_id: str,
        claims: dict[str, object],
        session: str,
        state: str,
        issued_at: float,
    ) -> bytes:
        return self._mac(["preview", preview_id, claims, session, state, issued_at])

    def _left(self, entry: _Entry) -> float:
        """The seconds a preview still has, by whichever clock gives it fewer."""
        return min(entry.deadline - self._clock(), entry.wall_deadline - self._wall())

    def _asking(self, token_id: str) -> float | None:
        """The seconds the question of ``token_id`` that waits for its answer still has; None
        where it has none."""
        for e in self._entries.values():
            if e.state is _State.AWAITING and e.binding.token_id == token_id:
                left = self._left(e)
                return left if e.answer_by is None else min(left, e.answer_by - self._clock())
        return None

    def _release(self, entry: _Entry) -> None:
        released, entry.released, entry.holder = entry.released, None, None
        if released is not None:
            released.set()

    def _settle(
        self, entry: _Entry, answer: str, declared: tuple[Literal, ...] | None = None
    ) -> None:
        kept = len(answer.encode("utf-8", "surrogatepass")) <= MAX_ANSWER_BYTES
        entry.answer = answer if kept else ANSWER_NOT_KEPT
        entry.state = _State.SETTLED
        if declared is None:
            found = call_declared()
            declared = () if found is None else found.literals
        entry.declared = self.shared(declared)
        entry.plan = entry.prompt = None
        entry.forget_at = self._clock() + KEEP_SECONDS
        self._release(entry)

    def _expire(self) -> None:
        """Drop previews whose time is over. One being confirmed stays, however late it is."""
        now = self._clock()
        for preview_id, entry in list(self._entries.items()):
            if entry.state is _State.SETTLED:
                if now >= entry.forget_at:
                    del self._entries[preview_id]
            elif self._left(entry) <= 0:
                if entry.state is _State.PREVIEWED:
                    del self._entries[preview_id]
                elif entry.state is _State.AWAITING:
                    del self._entries[preview_id]
                    self._expired.append(
                        Expired(
                            preview_id=preview_id,
                            token_id=entry.binding.token_id,
                            tool=entry.binding.tool,
                            instance=entry.binding.instance,
                            action_class=entry.binding.action_class,
                            target=entry.plan.target.identity if entry.plan else "",
                        )
                    )
                    self._release(entry)
