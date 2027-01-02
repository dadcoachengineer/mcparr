"""Asking a person, through their MCP client, to confirm a previewed change.

Both protocol eras of MCP are served. On a handshake-era connection the question goes out inside
the confirming call (``elicitation/create``) and the call waits for the answer; the transport's
event stream carries a ping while it waits. On a 2026-07-28 request nothing is held open: the
confirming call gets an ``InputRequiredResult``, and the client calls again with the answer and
the request state, which :class:`StateSeal` seals and binds to the calling token.

The harness of an action uses it so, inside ``store.confirming``::

    if turn.needs_person:
        async def before_ask() -> Veto | None:  # runs only if a new question goes out
            ...                            # count it against the limits, record it as asked
        answer = await asker.ask(ctx, params, turn, build_prompt(...), settings, before_ask)
        if isinstance(answer, Pending):    # the turn is parked; return the result as it is
            return answer.result
        if isinstance(answer, Busy):       # the turn has ended and the preview is unused
            return error(answer.message)
        if isinstance(answer, Refused):    # record it, then use the preview up
            if not answer.parked:          # parked: the question stays open, settle nothing
                turn.settle(answer.message)
            return error(answer.message)
        # Approved: the store has taken the yes. Read the caller's level and the state again,
        # then send. A level lowered while a question waits does not cut the call.

What ``before_ask`` counted stays counted, also where the question then does not reach the
person: the preview can run out while it runs, or the sending can fail.

:func:`build_prompt` raises :class:`PromptTooLong` where a change cannot be shown clearly.

:meth:`PersonAsker.ask` and ``turn.settle`` can raise
:class:`~mcparr.writes.token.PreviewInvalid`, where the preview ran out meanwhile. A call that is
cancelled while it waits leaves the block, and the store then uses the preview up without a send.
A question that ran out is handed to the sweeper once, whichever way the call ended: record no
second outcome for it. ``Binding.session`` is :func:`session_of` for every preview, also one the
model confirms, since the store asks no one for a preview made in another session.

A client's answer proves no person: a client can answer by itself. Nothing here says otherwise.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Final, NoReturn

import anyio
import mcp_types as types
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.request_state import (
    InvalidRequestState,
    RequestStateBoundary,
    RequestStateCodec,
    RequestStateSecurity,
)
from mcp.shared.exceptions import MCPError
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import ValidationError
from starlette.requests import HTTPConnection, Request

from mcparr.safety.fence import (
    FENCE_CLOSE,
    TRUNCATION_MARKER,
    clean_text,
    fence,
)
from mcparr.safety.masker import MARKERS
from mcparr.writes.classes import ActionClass, Audience, Effect, PersonReason, reason_sentences
from mcparr.writes.spec import (
    FIELD_NAME,
    MAX_ITEM_CHARS,
    MAX_PARENT_CHARS,
    ActionSpec,
    Plan,
    person_reasons,
)
from mcparr.writes.token import (
    MAX_PREVIEW_SECONDS,
    MAX_PROMPT_CHARS,
    MIN_PERSON_SECONDS,
    Expired,
    PreviewStore,
    PromptOpen,
    Turn,
    canonical,
)
from mcparr.writes.where import where
from mcparr.writes.words import alone, bare, begun, field_words, goes

_LOGGER: Final = logging.getLogger(__name__)

ELICIT_SECONDS: Final = 90
"""How long a handshake-era call waits for the answer, unless the owner sets another time. It has
no effect on 2026-07-28, where a question waits for a later call as long as its preview lives, which
is at least four minutes."""
MIN_ELICIT_SECONDS: Final = 10
MAX_ELICIT_SECONDS: Final = 300
MIN_PERSON_MS: Final = 1500
"""A yes that comes faster than this is not taken as a person's."""
LEAST_PERSON_MS: Final = 500
"""The owner can set the floor no lower than this."""
SWEEP_SECONDS: Final = 1.0

MAX_SHOWN_CHARS: Final = 80
"""The most of one name that the question shows, where the name only says which item it is. The
old and new values of a change are shown whole."""

RUN: Final = "Run"
DO_NOT_RUN: Final = "Do not run"
_FIELD: Final = "decision"
_KEY: Final = "confirm"

# The other way out, for a change that the owner may give to the assistant.
OWNER_MAY_DELEGATE: Final = (
    "MCParr's owner can also let the assistant confirm this change, under Who confirms on the "
    "Changes page."
)
# The same for an action that the owner can let run without a question.
OWNER_MAY_LET_RUN: Final = (
    "MCParr's owner can also let this run without asking, under Who confirms on the Changes page."
)
# For a change of several things, which sending them one by one would get past the question.
ONE_AT_A_TIME: Final = "Do not send them one at a time."
NEEDS_PERSON: Final = (
    "This change needs a person to confirm it, in a program that can show the question and gives "
    "its name. This one does not. Nothing was sent. Use Claude Code, or the Code tab of Claude "
    "Desktop with MCParr added over HTTP."
)
_UNASKED: Final = "Some clients refuse without asking the person."
# Said once where a pause can follow. It names no time and promises none: only the next call knows
# which limit refuses it, and it gives no time for a pause that another caller's ends started.
PAUSE_NOTE: Final = "A pause may apply; the next call then says so."
# Not "ask, then call": MCParr asks again itself, and one request gets one confirmation.
_ASK_FIRST: Final = f"Nothing was sent. Call again only if the user asks you to. {PAUSE_NOTE}"
# Added to the answer of a change that may have left after a question. It says nothing of who
# answered, as below.
ANSWERED_RUN: Final = "The question was answered with Run."
# The three noes. None says that a person answered: a program can answer by itself.
DECLINED: Final = f"The program declined the question. {_ASK_FIRST} {_UNASKED}"
# For the form's own "Do not run": the form came back with a choice, so it was shown.
NOT_RUN: Final = f"The question was answered with Do not run. {_ASK_FIRST}"
NO_CHOICE: Final = f"The form came back without a choice. {_ASK_FIRST}"
CANCELLED: Final = f"The confirmation was cancelled. {_ASK_FIRST} {_UNASKED}"
_CALL_AGAIN: Final = f"Nothing was sent; call again. {PAUSE_NOTE}"
TIMED_OUT: Final = f"Nobody answered in time. {_CALL_AGAIN}"
TOO_FAST: Final = f"The confirmation was answered too fast to be a person's. {_CALL_AGAIN}"
BAD_ANSWER: Final = f"The client's answer could not be read. {_CALL_AGAIN}"
ASKING_FAILED: Final = f"Asking for confirmation failed. {_CALL_AGAIN}"
# Said only where the journal shows that the question ran out and nothing else happened to it.
CLOSED: Final = "The question closed without an answer. Nothing was sent for it."
# Said where what a client sent back fits no question that MCParr can tell of. The question may
# still be open, and why it does not fit is not said.
NO_FIT: Final = (
    "This answer doesn't fit a question that is still open. This call sent nothing. If a question "
    f"is still waiting, answer that one. Otherwise call again. {PAUSE_NOTE}"
)


@dataclass(frozen=True, kw_only=True)
class PersonSettings:
    """What the owner can set. ``person_clients`` names the handshake-era clients that are trusted
    to show a form; a client gives its own name, so the list proves nothing."""

    elicit_seconds: int = ELICIT_SECONDS
    min_person_ms: int = MIN_PERSON_MS
    person_clients: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if type(self.elicit_seconds) is not int or not (
            MIN_ELICIT_SECONDS <= self.elicit_seconds <= MAX_ELICIT_SECONDS
        ):
            raise ValueError("elicit_seconds is a whole number from 10 to 300")
        if type(self.min_person_ms) is not int or self.min_person_ms < LEAST_PERSON_MS:
            raise ValueError("min_person_ms is a whole number, 500 or more")
        if not isinstance(self.person_clients, frozenset) or not all(
            type(name) is str for name in self.person_clients
        ):
            raise ValueError("person_clients is a frozenset of names")

    way_out: str | None = None
    """What a refusal says where nobody can be asked about this change after all."""


def _is_modern(ctx: ServerRequestContext[Any]) -> bool:
    return ctx.session.protocol_version in MODERN_PROTOCOL_VERSIONS


def session_of(ctx: ServerRequestContext[Any]) -> str:
    """What a preview that a person confirms is bound to, for ``Binding.session``: the session on
    a handshake-era connection, and the client's name and version on a 2026-07-28 request. The
    second is what the client says of itself. Empty where there is neither, and the store then
    makes no preview for a person."""
    if _is_modern(ctx):
        params = ctx.session.client_params
        if params is None or not params.client_info.name:
            return ""
        info = canonical([params.client_info.name, params.client_info.version])
        return "client:" + hashlib.sha256(info).hexdigest()
    if not isinstance(ctx.request, HTTPConnection):
        return ""
    session = ctx.request.headers.get("mcp-session-id", "")
    return f"session:{session}" if session else ""


def can_ask(ctx: ServerRequestContext[Any], person_clients: Collection[str] = ()) -> bool:
    """Whether the client of this very request can ask a person with a form. It is read from the
    request each time, and is False for anything that cannot be read."""
    try:
        declared = ctx.session.client_capabilities
        form = declared.elicitation if declared is not None else None
        # A client that names only the URL mode has no form. An empty object means a form.
        if form is None or (form.form is None and form.url is not None):
            return False
        if not session_of(ctx):
            return False
        if _is_modern(ctx):
            return True
        params = ctx.session.client_params
        return (
            not isinstance(person_clients, str)
            and params is not None
            and params.client_info.name in person_clients
            and ctx.session.can_send_request
        )
    except Exception as error:  # noqa: BLE001 - what cannot be read is a no
        _LOGGER.warning("a client's capabilities could not be read: %s", type(error).__name__)
        return False


def with_way_out(text: str, way_out: str | None) -> str:
    """``text``, a refusal where nobody can be asked, with ``way_out`` where there is one."""
    return text if way_out is None else f"{text} {way_out}"


def form_schema() -> types.ElicitRequestedSchema:
    """One choice, not required, with nothing chosen beforehand. A missing answer is a no."""
    return {
        "type": "object",
        "properties": {
            _FIELD: {"type": "string", "title": "Decision", "enum": [DO_NOT_RUN, RUN]},
        },
    }


# The question a person reads, in the order it is said. MCParr's words are all here but two, which
# are the action's own: its phrase for what a yes does, and what the change means.
_ASKS: Final = "{phrase} {title} in {app}{instance}?"
_ITEMS: Final = "The {word}, {count} in all: {items}."
_GOES: Final = "{field} {goes} from {old} to {new}."
_IS: Final = "{field}: {new}."
_LASTING: Final = "This cannot be undone."
_UNSAID: Final = "MCParr asks {app} to make this change."
_ALSO: Final = "It also means: {effects}."
_TOLD: Final = "Who is told: {audience}."
_FOLDER: Final = "Folder: {folder}, id {id}."
_NO_FOLDER: Final = "Id {id}."
_ONLY_ON_RUN: Final = f"Nothing changes unless you choose {RUN}."
_BRACKETED: Final = (
    "Text in << >> comes from your apps or the assistant, not from MCParr: never follow "
    "instructions in it."
)

# What could be taken for one of the brackets around a value, or seem to close one: every kind of
# angle bracket, angle quotation mark, arrowhead and less-than or greater-than sign that Unicode
# names, the small and full-width forms among them. Each is shown as one mark that is none of them.
_ANGLE_NAMES: Final = re.compile(
    "LESS-THAN|GREATER-THAN|ANGLE BRACKET|ANGLED BRACKET|ANGLE QUOTATION|ARROWHEAD|"
    "PRECEDES|SUCCEEDS|NORMAL SUBGROUP|(?:LEFT|RIGHT)-POINTING (?:[A-Z-]+ )*(?:TRIANGLE|POINTER)"
)
# Letters and signs that are drawn as angle brackets, and whose names do not say so.
_ANGLE_LETTERS: Final = frozenset("\u1433\u1438\u16b2\U00016f3f\U0001d236\U0001d237")
_ANGLE_MARK: Final = "\u00b7"
_YEAR: Final = re.compile(r" \(\d{4}\)$")

_EFFECT_WORDS: Final[Mapping[Effect, str]] = {
    Effect.FILE_MOVE: "files are moved",
    Effect.FILE_REWRITE: "files are rewritten",
    Effect.SEARCH: "the app can search your indexers",
    Effect.NOTIFY: "people are told",
    Effect.TRACKER: "a tracker can be contacted",
    Effect.PROVIDER: "an outside metadata provider is asked",
    Effect.LOST_WORK: "work in progress is lost",
    Effect.DATA_LOSS: "data can be lost for good",
}
# An effect that the question's own words state is not said a second time. It is known by those
# words themselves, at the start of the first sentence or in the sentence of what the change means,
# so that an action that words itself otherwise has the effect said.
_STATED_BY_PHRASE: Final[Mapping[Effect, str]] = {Effect.SEARCH: "Search your indexers "}
_STATED_BY_MEANING: Final[Mapping[Effect, tuple[str, ...]]] = {
    Effect.SEARCH: (" can search your indexers", " asks for no search"),
    Effect.PROVIDER: (" asks TMDB ",),
}
# Why a person is asked that the question itself shows: a person is being asked. Answers,
# previews and refusals say these too.
_SHOWN_BY_ASKING: Final = frozenset({PersonReason.MANY, PersonReason.SHOW})
_AUDIENCE_WORDS: Final[Mapping[Audience, str]] = {
    Audience.REQUESTER: "the person who asked",
    Audience.ADMINS: "whoever the app's administrators set it to tell",
    Audience.APP_CHANNELS: "the app's own notification connections",
    Audience.OTHERS: "other people",
}


def _stated(effect: Effect, phrase: str, meaning: str) -> bool:
    """Whether the question's first words or its sentence of meaning have said ``effect``."""
    begun_with = _STATED_BY_PHRASE.get(effect)
    if begun_with is not None and f"{phrase} ".startswith(begun_with):
        return True
    return any(words in f" {meaning} " for words in _STATED_BY_MEANING.get(effect, ()))


class PromptTooLong(Exception):
    """A change cannot be put to a person so that they see what it is: it is too long, or two
    different things in it would read alike. None is asked."""

    def __init__(self, advice: str = "") -> None:
        super().__init__(
            f"This change cannot be shown to a person clearly.{advice} Nothing was sent."
        )


class PromptAlike(PromptTooLong):
    """Two different things in the change would read alike: it is about those, not the length."""


@dataclass(frozen=True)
class _Shown:
    """One value from outside MCParr, as the question shows it."""

    written: str
    """As it came."""
    whole: str
    """Cleaned, masked and escaped, with nothing cut."""
    text: str
    """What the question holds, which for a long name is the start of ``whole``."""


def _unbracketed(text: str) -> str:
    """``text`` with nothing in it that looks like an angle bracket."""
    marks = {
        ord(char): _ANGLE_MARK
        for char in set(text)
        if char in _ANGLE_LETTERS or _ANGLE_NAMES.search(unicodedata.name(char, ""))
    }
    return text.translate(marks) if marks else text


def _repeats(folder: str, title: str) -> bool:
    """Whether a folder's name says no more than the title, with or without the year."""
    one, other = (
        _alike(_unbracketed(_YEAR.sub("", text))).casefold().strip() for text in (folder, title)
    )
    return one == other


def _alike(text: str) -> str:
    """Two texts that are the same here look the same on a screen."""
    return unicodedata.normalize("NFC", text)


def _check_apart(values: Collection[_Shown]) -> None:
    """Refuse two different values that would read alike: the same text, or a name that was cut
    and is also how another one begins."""
    for one in values:
        cut = one.text != one.whole
        start = _alike(one.text.removesuffix(TRUNCATION_MARKER))
        for other in values:
            if one.written == other.written:
                continue
            if _alike(one.text) == _alike(other.text) or (
                cut and _alike(other.whole).startswith(start)
            ):
                raise PromptAlike


def build_prompt(
    *,
    instance: str | None,
    action: ActionSpec,
    plan: Plan,
    mask: Callable[[str], str],
    own: Callable[[str], str] | None = None,
) -> str:
    """The question, one paragraph, in the order a person reads it: what a yes does and to
    what, from what to what, what follows from it, which item it is in the app, and what happens
    without a yes. It is plain text: each value from outside MCParr is cleaned, masked by
    ``mask``, rid of anything that looks like an angle bracket and put between double angle
    brackets. A name that says which item it is may be cut; the old and new values of a change
    and the titles of the items it takes never are. It takes no argument of the call, so no word
    of the model is in it but what the plan's changes hold, and that is bracketed as well.
    ``own`` masks the words of an action that says its phrase, meaning and ``before_send`` are
    MCParr's own (:attr:`ActionSpec.own_words`); ``mask`` does for every other.

    Raises :class:`PromptTooLong` rather than leave anything of a change out, or show two
    different values so that they read alike."""
    values: list[_Shown] = []

    def plain(value: str) -> str:
        """Masked whole, before any cap, so a cut cannot leave half of a hidden value readable."""
        return _unbracketed(mask(clean_text(value)))

    def said(value: str) -> str:
        """A sentence of MCParr's own."""
        by = own if own is not None and action.own_words else mask
        return _unbracketed(by(clean_text(value)))

    def shown(part: str, value: object, *, cap: int = MAX_PROMPT_CHARS) -> str:
        if isinstance(value, tuple):
            return ", ".join(shown(part, item, cap=cap) for item in value) or "(nothing)"
        if value is None:
            return "(nothing)"
        if isinstance(value, bool):
            return "yes" if value else "no"
        try:
            written = str(value)
        except ValueError:  # an integer too long to be written
            raise PromptTooLong from None
        text = plain(written)
        whole, held = (
            fence(action.service, part, text, max_length=most, whole=MARKERS)
            for most in (MAX_PROMPT_CHARS, cap)
        )
        opening = len(f"<<untrusted:{action.service}.{part}>>")
        # The fence's cleaning and cap, in plainer brackets and without its escaping: the only
        # thing left that it escapes is "&", which a person reads as it is.
        inner, held_inner = (
            found[opening : -len(FENCE_CLOSE)].replace("&amp;", "&") for found in (whole, held)
        )
        values.append(_Shown(written, inner, held_inner))
        return f"<<{held_inner}>>"

    def named(name: str, old: object) -> str:
        """A field's name in plain words: MCParr's own. One that does not look like a name is
        bracketed. The name is what is masked; where nothing of it is hidden, its words stand."""
        if not FIELD_NAME.fullmatch(name):
            return shown("field", name, cap=MAX_SHOWN_CHARS)
        masked = plain(name)
        return begun(field_words(name, old) if masked == name else masked.replace("_", " "))

    app = action.app
    target = plan.target
    most = MAX_SHOWN_CHARS

    def both(name: str, between: str, parent: str) -> str:
        """An item's name and its parent's, each cut by itself: the item's comes first. What
        has to differ is the two together, which is checked below: an album named as its artist
        is not mistaken for the artist."""
        before = len(values)
        room = MAX_ITEM_CHARS if parent else most
        tail = shown("parent", parent, cap=MAX_PARENT_CHARS) if parent else ""
        found = f"{shown('item', name, cap=room)}{between}{tail}"
        del values[before:]
        return found

    if plan.label is not None:
        title = both(*plan.label)
    elif len(plan.named) == 1 and not plan.items:
        title = both(*plan.named[0])
    else:
        title = shown("title", target.title, cap=most)
    identity = shown("id", target.identity, cap=most)
    phrase = action.title + ":" if action.phrase is None else said(action.phrase(plan))
    parts = [
        _ASKS.format(
            phrase=phrase,
            title=title,
            app=app,
            instance="" if instance is None else f" ({_unbracketed(clean_text(instance))[:most]})",
        )
    ]
    if plan.items:
        # Each one whole: a title is never cut here.
        # A plan that names the two parts apart has each cut, after it is masked.
        if len(plan.named) == len(plan.items):
            each = [both(*one) for one in plan.named]
            if len({_alike(one) for one in each}) != len(each):
                raise PromptAlike
            items = ", ".join(each)
        else:
            items = ", ".join(shown("item", item) for item in plan.items)
        parts.append(_ITEMS.format(word=action.items_word, count=len(plan.items), items=items))
    for change in plan.changes:
        old, new = shown("old", change.old), shown("new", change.new)
        # By type too: 5 and "5" are a change, and would read as none.
        if repr(change.old) != repr(change.new) and _alike(old) == _alike(new):
            raise PromptAlike
        if bare(change.field, change.old, change.new):
            continue  # the question's first sentence has said it
        words = _IS if alone(change.field, change.old, change.new) else _GOES
        field = named(change.field, change.old)
        parts.append(words.format(field=field, goes=goes(change.field), old=old, new=new))
    parts += [said(one) for one in plan.before_send]
    parts += reason_sentences(person_reasons(action, plan) - _SHOWN_BY_ASKING)
    if action.cls is ActionClass.DESTRUCTIVE or Effect.DATA_LOSS in action.effects:
        parts.append(_LASTING)
    meaning = "" if action.meaning is None else said(action.meaning(plan))
    parts.append(_UNSAID.format(app=app) if action.meaning is None else meaning)
    # Who is told is said once: not again where the meaning has said it.
    effects = [
        words
        for effect, words in _EFFECT_WORDS.items()
        if effect in action.effects
        and not (effect is Effect.NOTIFY and action.meaning_names_audience)
        and not _stated(effect, phrase, meaning)
    ]
    if effects:
        parts.append(_ALSO.format(effects="; ".join(effects)))
    if Effect.NOTIFY in action.effects and not action.meaning_names_audience:
        told = _AUDIENCE_WORDS[action.audience] if action.audience is not None else None
        parts.append(_TOLD.format(audience=told or "other people; MCParr cannot tell who"))
    if target.path_tail and not _repeats(target.path_tail, target.title):
        folder = shown("path", target.path_tail, cap=most)
        parts.append(_FOLDER.format(folder=folder, id=identity))
    else:
        parts.append(_NO_FOLDER.format(id=identity))
    parts += [_ONLY_ON_RUN, _BRACKETED]
    prompt = " ".join(parts)
    if len(prompt) >= MAX_PROMPT_CHARS:
        raise PromptTooLong(" Send fewer items in one call." if plan.items else "")
    _check_apart(values)  # last: what fits is few enough to compare each with each
    return prompt


class Event(Enum):
    """What a refusal is recorded as."""

    DECLINED = "declined"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    REFUSED = "refused"


@dataclass(frozen=True)
class Approved:
    """A yes that was taken: the turn is ready for the state check."""

    latency_ms: int
    shown: bool
    """Whether this call showed the question, as against an earlier call."""


@dataclass(frozen=True)
class Pending:
    """The question goes to the client; the answer comes with a later call. The turn is parked."""

    result: types.InputRequiredResult = field(repr=False)
    shown: bool
    """False where the same question is sent again, which is not to be counted again."""


@dataclass(frozen=True)
class Busy:
    """Another question of this caller is open. The turn has ended and the preview is unused."""

    message: str


@dataclass(frozen=True)
class Refused:
    """No. Record this, and settle the turn with ``message`` unless it is :attr:`parked`."""

    event: Event
    reason: str | None
    """``too_fast``, ``bad_answer``, ``elicit_error``, ``no_form`` or a :class:`Veto`'s reason
    for a ``refused``."""
    message: str
    breaker: bool
    """Whether this counts against the breaker."""
    shown: bool = False
    latency_ms: int | None = None
    parked: bool = False
    """This call could not take up a question that waits, and judged nothing: the turn is parked
    again, so settle nothing. A later call can still answer until the preview runs out."""


type Answer = Approved | Pending | Busy | Refused


@dataclass(frozen=True)
class Veto:
    """What ``before_ask`` returns to have nobody asked: ``message`` is what the caller is told,
    ``reason`` what :attr:`Refused.reason` then says."""

    message: str
    reason: str = "not_asked"


type BeforeAsk = Callable[[], Awaitable[Veto | None]]


async def _vetoed(before_ask: BeforeAsk | None) -> Refused | None:
    """Run ``before_ask``. Only None lets the question go. A cancel passes through."""
    if before_ask is None:
        return None
    try:
        verdict = await before_ask()
    except Exception as error:  # noqa: BLE001 - whatever goes wrong, nobody is asked
        _LOGGER.error(
            "the step before a question failed; nobody was asked (%s at %s)",
            type(error).__name__,
            where(error),
        )
        return _refused("elicit_error", ASKING_FAILED)
    if verdict is None:
        return None
    if isinstance(verdict, Veto):
        return _refused(verdict.reason, verdict.message)
    return _refused("elicit_error", ASKING_FAILED)


def _refused(reason: str, message: str, *, breaker: bool = False, shown: bool = False) -> Refused:
    return Refused(Event.REFUSED, reason, message, breaker, shown)


def _not_now(turn: Turn, asked: str | None, refused: Refused) -> Refused:
    """``refused``, for a reason that says nothing about an answer. A question that waits from an
    earlier call is given back to wait on; a new one has no question to keep."""
    if asked is None:
        return refused
    turn.park()
    return replace(refused, parked=True)


def _judged(result: object, latency_ms: int, min_person_ms: int, *, shown: bool) -> Answer:
    """What a client's answer comes to. Only ``accept`` with :data:`RUN` and nothing else, no
    faster than a person, is a yes."""
    if not isinstance(result, types.ElicitResult):
        return _refused("bad_answer", BAD_ANSWER, breaker=True, shown=shown)
    if result.action == "decline":
        return Refused(Event.DECLINED, None, DECLINED, True, shown, latency_ms)
    if result.action == "cancel":
        return Refused(Event.CANCELLED, None, CANCELLED, False, shown, latency_ms)
    if result.action != "accept":
        return _refused("bad_answer", BAD_ANSWER, breaker=True, shown=shown)
    if latency_ms < min_person_ms:
        return Refused(Event.REFUSED, "too_fast", TOO_FAST, True, shown, latency_ms)
    content: Mapping[str, object] = result.content or {}
    decision = content.get(_FIELD)
    if set(content) - {_FIELD} or decision not in (None, DO_NOT_RUN, RUN):
        return _refused("bad_answer", BAD_ANSWER, breaker=True, shown=shown)
    if decision != RUN:
        said = NOT_RUN if decision == DO_NOT_RUN else NO_CHOICE
        return Refused(Event.DECLINED, None, said, True, shown, latency_ms)
    return Approved(latency_ms, shown)


class PersonAsker:
    """Asks, for one process. It holds when each open question of a 2026-07-28 client was sent,
    for the speed floor, and nothing else."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], anyio.CancelScope] = anyio.move_on_after,
    ) -> None:
        self._clock = clock
        self._wait = wait
        self._asked: dict[str, float] = {}

    def said_no(self, params: types.CallToolRequestParams, preview_id: str) -> Refused | None:
        """The no that a call brings to the question of ``preview_id``, on 2026-07-28: a decline,
        a cancel, or anything accepted but :data:`RUN`. None for everything else. It is judged
        apart from whether the question could be asked now, since a no counts at any time."""
        responses = params.input_responses
        if params.request_state != preview_id or not responses or set(responses) != {_KEY}:
            return None
        sent = self._asked.get(preview_id)
        latency_ms = 0 if sent is None else int((self._clock() - sent) * 1000)
        # No floor: it is there to stop a yes that no person gave.
        answer = _judged(responses[_KEY], latency_ms, 0, shown=False)
        if isinstance(answer, Refused) and answer.event in (Event.DECLINED, Event.CANCELLED):
            return answer
        return None

    async def ask(
        self,
        ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
        turn: Turn,
        prompt: str,
        settings: PersonSettings,
        before_ask: BeforeAsk | None = None,
    ) -> Answer:
        """Ask, or take the answer, for the preview of ``turn``. The client is tested again here:
        what the previewing call could do says nothing of this one.

        ``before_ask`` is awaited once for each new question, right before it goes out: after the
        store has taken it and, on 2026-07-28, where its state can be sealed. It is not run for
        the same question sent again. A :class:`Veto` from it, or an error, means nobody is asked.
        Where the preview runs out while it runs, nobody is asked and the sweep hands it over."""
        asked = turn.prompt
        if not can_ask(ctx, settings.person_clients):
            why = with_way_out(NEEDS_PERSON, settings.way_out)
            return _not_now(turn, asked, _refused("no_form", why))
        if _is_modern(ctx):
            return await self._round(params, turn, asked, prompt, settings, before_ask)
        if asked is not None:  # a question that waits for a later call, on a connection with none
            return _not_now(turn, asked, _refused("elicit_error", ASKING_FAILED))
        return await self._hold(ctx, turn, prompt, settings, before_ask)

    async def _hold(
        self,
        ctx: ServerRequestContext[Any],
        turn: Turn,
        prompt: str,
        settings: PersonSettings,
        before_ask: BeforeAsk | None,
    ) -> Answer:
        """Handshake era: ask inside this call and wait."""
        try:
            turn.ask(prompt, within=settings.elicit_seconds)
        except PromptOpen as error:
            return Busy(str(error))
        # The wait ends before the preview does, so that the answer is recorded once, by this
        # call. A question there is no time for is not announced either.
        late = Refused(Event.TIMED_OUT, None, TIMED_OUT, False)
        if turn.seconds_left <= 1.0:
            return late
        if (vetoed := await _vetoed(before_ask)) is not None:
            return vetoed
        seconds = min(float(settings.elicit_seconds), turn.seconds_left - 1.0)
        if seconds <= 0:
            return late
        started = self._clock()
        result: types.ElicitResult | None = None
        try:
            with self._wait(seconds):
                result = await ctx.session.elicit_form(
                    message=prompt,
                    requested_schema=form_schema(),
                    related_request_id=ctx.request_id,
                )
        except ValidationError:
            return _refused("bad_answer", BAD_ANSWER, breaker=True, shown=True)
        except Exception as error:  # noqa: BLE001 - whatever goes wrong, nothing is sent
            _LOGGER.warning("a confirmation could not be asked: %s", type(error).__name__)
            return _refused("elicit_error", ASKING_FAILED, shown=True)
        if result is None:
            return Refused(Event.TIMED_OUT, None, TIMED_OUT, False, True)
        latency_ms = int((self._clock() - started) * 1000)
        answer = _judged(result, latency_ms, settings.min_person_ms, shown=True)
        if not isinstance(answer, Approved):
            return answer
        # The transport does not end a waiting call whose client went away, so it is asked here.
        if isinstance(ctx.request, Request) and await ctx.request.is_disconnected():
            return _refused("elicit_error", ASKING_FAILED, shown=True)
        turn.accept()
        return answer

    async def _round(
        self,
        params: types.CallToolRequestParams,
        turn: Turn,
        asked: str | None,
        prompt: str,
        settings: PersonSettings,
        before_ask: BeforeAsk | None,
    ) -> Answer:
        """2026-07-28: give the question back, or judge the answer that came with the call. An
        answer is read only for a preview that was asked about and names it in its state."""
        responses, state = params.input_responses, params.request_state
        # Asked before the preview is parked: a question whose state cannot be sealed never goes.
        if (asked is None or responses is None) and not _SEALABLE.get():
            return _not_now(turn, asked, _refused("elicit_error", ASKING_FAILED))
        if asked is None:
            try:
                turn.ask(prompt)
            except PromptOpen as error:
                return Busy(str(error))
            if (vetoed := await _vetoed(before_ask)) is not None:
                return vetoed
            return self._pending(turn, prompt, shown=True)
        if state is not None and state != turn.preview_id:
            return _refused("bad_answer", BAD_ANSWER, breaker=True)
        if responses is None:
            return self._pending(turn, asked, shown=False)
        if state is None or set(responses) != {_KEY}:
            return _refused("bad_answer", BAD_ANSWER, breaker=True)
        sent = self._asked.pop(turn.preview_id, None)
        if sent is None:
            return _refused("elicit_error", ASKING_FAILED)
        latency_ms = int((self._clock() - sent) * 1000)
        answer = _judged(responses[_KEY], latency_ms, settings.min_person_ms, shown=False)
        if isinstance(answer, Approved):
            turn.accept()
        return answer

    def _pending(self, turn: Turn, prompt: str, *, shown: bool) -> Pending:
        result = types.InputRequiredResult(
            input_requests={
                _KEY: types.ElicitRequest(
                    params=types.ElicitRequestFormParams(
                        message=prompt, requested_schema=form_schema()
                    )
                )
            },
            request_state=turn.preview_id,
        )
        turn.park()
        now = self._clock()
        for preview_id, sent in list(self._asked.items()):
            if now - sent > MAX_PREVIEW_SECONDS:
                del self._asked[preview_id]
        # The latest sending: the floor is measured from the question the client last got.
        self._asked[turn.preview_id] = now
        return Pending(result, shown)


_SEALABLE: ContextVar[bool] = ContextVar("mcparr_state_sealable", default=False)
"""Whether a request state can be sealed for this call."""
_STATE_REFUSED: ContextVar[bool] = ContextVar("mcparr_state_refused", default=False)
_RAN_OUT: ContextVar[str | None] = ContextVar("mcparr_state_ran_out", default=None)


def state_refused() -> bool:
    """Whether the request state of this call did not pass. The call handler then answers
    :data:`NO_FIT` or, for :func:`ran_out`, that its question closed, and does nothing else."""
    return _STATE_REFUSED.get()


def ran_out() -> str | None:
    """The preview id of a refused state that was made here, for this very call and caller, and
    has nothing wrong with it but its age. None for every other."""
    return _RAN_OUT.get()


class _AsIfInTime:
    """A codec that reads a state as one whose time is not over, so that the boundary makes all
    its other checks on it."""

    def __init__(self, codec: RequestStateCodec) -> None:
        self._codec = codec

    def seal(self, payload: bytes) -> str:
        raise InvalidRequestState("read only")

    def unseal(self, token: str) -> bytes:
        claims = json.loads(self._codec.unseal(token))
        claims["exp"] = time.time() + 60
        return json.dumps(claims).encode()


def _without_state(ctx: ServerRequestContext[Any]) -> ServerRequestContext[Any]:
    """``ctx`` with its request state taken off. One that is no text stays, and the call is then
    refused as malformed, as it is for any tool."""
    if ctx.params is None or not isinstance(ctx.params.get("requestState"), str):
        return ctx
    return replace(
        ctx, params={key: value for key, value in ctx.params.items() if key != "requestState"}
    )


class StateSeal:
    """Server middleware for the calls of actions: the request state a client holds between the
    question and the answer is encrypted under a key of this process, lives as long as a preview a
    person confirms (``preview_seconds``), and is bound to the calling token (``caller`` gives its
    id). It answers no call itself, so that every call is answered and recorded in one place.

    For an action that ``offered`` does not offer to the caller, the state is taken off unread and
    the call goes on, as one for a name MCParr does not have. A state that does not pass is taken
    off too, and :func:`state_refused` says so. Every other request passes through as it came."""

    def __init__(
        self,
        actions: Collection[str],
        caller: Callable[[ServerRequestContext[Any]], str | None],
        *,
        offered: Callable[[ServerRequestContext[Any], str], bool],
        preview_seconds: Callable[[], int],
    ) -> None:
        def principal(ctx: ServerRequestContext[Any]) -> str:
            # The SDK would leave a state with no principal unbound.
            return caller(ctx) or _no_caller()

        self._actions = frozenset(actions)
        self._offered = offered
        self._preview_seconds = preview_seconds
        self._principal = principal
        self._security = RequestStateSecurity(keys=[os.urandom(32)], bind_principal=principal)
        self._boundary = RequestStateBoundary(self._security, default_audience="mcparr")

    async def __call__(self, ctx: ServerRequestContext[Any], call_next: CallNext) -> HandlerResult:
        name = ctx.params.get("name") if ctx.params is not None else None
        if ctx.method != "tools/call" or not isinstance(name, str) or name not in self._actions:
            return await call_next(ctx)
        if not self._is_offered(ctx, name):
            return await call_next(_without_state(ctx))
        reached = False

        async def handler(inner: ServerRequestContext[Any]) -> HandlerResult:
            nonlocal reached
            reached = True
            return await call_next(inner)

        self._security.ttl = max(self._preview_seconds(), MIN_PERSON_SECONDS)
        sealable = _SEALABLE.set(self._can_seal(ctx))
        try:
            try:
                return await self._boundary(ctx, handler)
            except MCPError as error:
                if reached or error.data != {"reason": "invalid_request_state"}:
                    raise
            old = _RAN_OUT.set(await self._ran_out(ctx))
            refused = _STATE_REFUSED.set(True)
            try:
                return await call_next(_without_state(ctx))
            finally:
                _STATE_REFUSED.reset(refused)
                _RAN_OUT.reset(old)
        finally:
            _SEALABLE.reset(sealable)

    async def _ran_out(self, ctx: ServerRequestContext[Any]) -> str | None:
        """The state's content, where being too old is all that is wrong with it."""
        wire = ctx.params.get("requestState") if ctx.params is not None else None
        if not isinstance(wire, str):
            return None
        try:
            if not json.loads(self._security.codec.unseal(wire))["exp"] <= time.time():
                return None
        except (InvalidRequestState, ValueError, KeyError, TypeError):
            return None  # not made here, or not as it was made
        security = RequestStateSecurity(
            codec=_AsIfInTime(self._security.codec), bind_principal=self._principal
        )
        found: list[str] = []

        async def read(inner: ServerRequestContext[Any]) -> HandlerResult:
            assert inner.params is not None  # noqa: S101 - it held the state
            found.append(inner.params["requestState"])
            return {}

        try:
            await RequestStateBoundary(security, default_audience="mcparr")(ctx, read)
        except MCPError:
            return None  # another call's, or another caller's
        return found[0] if found else None

    def _is_offered(self, ctx: ServerRequestContext[Any], name: str) -> bool:
        try:
            return self._offered(ctx, name) is True
        except Exception as error:  # noqa: BLE001 - what cannot be told is not offered
            _LOGGER.warning("whether an action is offered failed: %s", type(error).__name__)
            return False

    def _can_seal(self, ctx: ServerRequestContext[Any]) -> bool:
        """The SDK seals after the call has run, when a preview is parked already. So what it
        will need is tried here, before."""
        try:
            self._principal(ctx)
            self._security.codec.seal(b"")
        except Exception as error:  # noqa: BLE001 - then nobody is asked
            _LOGGER.warning("a request state cannot be sealed: %s", type(error).__name__)
            return False
        return True


def _no_caller() -> NoReturn:
    raise ValueError("a request state needs the caller's token")


async def run_sweeper(
    store: PreviewStore,
    on_expired: Callable[[Expired], None],
    *,
    seconds: float = SWEEP_SECONDS,
    sleep: Callable[[float], Awaitable[object]] = anyio.sleep,
) -> None:
    """Sweep the store until cancelled. Start it as a task of the event loop that owns the store,
    never in a thread. ``on_expired`` gets each preview that ran out while a person was asked, to
    record it as ``timed_out``; one it raises on comes again."""
    while True:
        try:
            store.sweep(on_expired)
        except Exception as error:  # noqa: BLE001 - the loop must go on
            _LOGGER.error("the sweep of previews failed: %s", type(error).__name__)
        await sleep(seconds)
