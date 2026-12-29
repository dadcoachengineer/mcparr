"""What a service's results show, by its settings (#333, step 4b).

A call takes one snapshot of the policy (:func:`calling`) and every text of the call, and every
error it returns to the assistant, reads its service's setting from it, so a save in the middle of a
call changes nothing in that call. The service is the one that was called, whatever name a text
carries for its fence (Seerr gives a title the name ``sonarr``).

The masker and the redactor are not told what to show. A text is masked as it always was, every
kind, and the answer is then read over (:func:`seen`):

- a run the default hid as a kind that is shown is written back as it stood, and nothing else is.
  A run is one value of one kind: an address or an email that a shape pass hid alone, or a held or
  declared user name, address or email that the masker marked and that is made of nothing else. A
  run the last step made (a password before an address is one run with it), a run that is not the
  same in the answer before the last step and after it, and a run after ``word:`` that could be a
  password stay hidden;
- and only if nothing of a kind that stays hidden is in it, or in what is shown beside it: the word
  it stands in, up to the next run that stays hidden, is read by itself (:func:`_holds_hidden`) by
  the finders that hide each kind (an address or an email by its shape, held credentials and user
  names in every written form anywhere in the word, held and declared values by the masker), with
  the shown kinds left out, and if any finds a value, no run in that word is written back;
- where the operator masks file paths (not shown by default), a path found by its shape is masked
  (:func:`hide_paths`), names with spaces in them included. A path is found in the answer and in
  the text as it is, with nothing held: where a held value lies inside a path of the text, the
  whole path is masked in the answer, and a held word outside a path stretches none.

Nothing is written back that does not lie in a run of the answer the default gave, and the answer is
checked once more for every credential MCParr holds. A setting that cannot be used (no policy,
a policy that raises, a layout that cannot be read, any step of this module that raises) leaves
the answer as the default gave it, with the paths hidden where the setting says so and that can be
done, and one warning in the log for the call. A failure of the masking itself is not caught here.

A setting is about what the assistant sees in results. Activity, the log and the export always hide
credentials, addresses, email addresses and user names, whatever a setting shows; a path in a
call's own arguments reads in Activity, since the assistant wrote those arguments.
"""

from __future__ import annotations

import bisect
import contextlib
import contextvars
import functools
import html
import itertools
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import unquote

from mcparr.masking_policy import MaskPolicy, ValueKind
from mcparr.safety.fence import _cut, one_line, strip_invisible
from mcparr.safety.markers import normalize_email, normalize_ip
from mcparr.safety.masker import (
    _MARKER,
    MARKERS,
    Category,
    Declared,
    Literal,
    Span,
    _laid,
    call_declared,
    declare_for_call,
    held_masker,
    mask_held,
)
from mcparr.safety.rare_forms import replaced
from mcparr.safety.redact import (
    _IPV4,
    _IPV6,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_IP,
    TRUNCATED,
    HeldSecrets,
    _ipv4,
    _ipv6,
    before_last_step,
    current_held,
    written_forms,
)

_log = logging.getLogger("mcparr.safety.shown")

# The kinds a setting writes back into an answer, and the masker's category for each.
_RESTORED: Final = {
    ValueKind.ADDRESS: Category.ADDRESS,
    ValueKind.EMAIL: Category.EMAIL,
    ValueKind.USER_NAME: Category.USER_NAME,
    ValueKind.IRC_NICK: Category.IRC_NICK,
}

# The kinds a service declares by value, call by call (:func:`declare`): the masker hides each
# value of one the setting does not show, so the default (which shows them) changes nothing.
_DECLARED: Final = {
    ValueKind.IRC_NICK: Category.IRC_NICK,
    ValueKind.TRACKER_NAME: Category.TRACKER_NAME,
    ValueKind.DISPLAY_NAME: Category.DISPLAY_NAME,
    ValueKind.DEVICE_NAME: Category.DEVICE_NAME,
}


@dataclass(frozen=True)
class Setting:
    """What one service's results show beyond what the default does."""

    restore: frozenset[Category] = frozenset()
    hide_paths: bool = False
    # The kinds shown that are not shown by default, by name, in order (the "Kinds shown" line).
    beyond: tuple[str, ...] = ()
    address: bool = False
    # The categories a service offers by value and the setting does not show: a kind declares
    # its values of them (:func:`declare`).
    hidden: frozenset[Category] = frozenset()

    @property
    def plain(self) -> bool:
        return not self.restore and not self.hide_paths


PLAIN: Final = Setting()


def setting_for(policy: MaskPolicy, service: str) -> Setting:
    """The setting ``policy`` gives ``service``. A service the policy does not know is plain."""
    shown = policy.shown_for(service)
    restore = frozenset(c for kind, c in _RESTORED.items() if kind in shown)
    paths = ValueKind.FILE_PATH in policy.offered_for(service) and ValueKind.FILE_PATH not in shown
    return Setting(
        restore,
        paths,
        tuple(sorted(kind.value for kind in policy.beyond_default(service))),
        ValueKind.ADDRESS in shown,
        frozenset(
            c
            for kind, c in _DECLARED.items()
            if kind in policy.offered_for(service) and kind not in shown
        ),
    )


@dataclass
class Call:
    """The policy one call runs under, taken once, and the service the call was made to, and the
    values the service declared while it read its answer (:func:`declare`)."""

    policy: MaskPolicy
    called: str | None
    literals: set[Literal] = field(default_factory=set)
    names: Declared | None = None
    warned: bool = False
    # An action's call: what is declared by kind is also declared for the whole call.
    action: bool = False
    # A setting of its own, for a text read under another service's name (:func:`reading_as`).
    fixed: Setting | None = None

    def setting(self, service: str | None) -> Setting:
        try:
            if self.fixed is not None:
                return self.fixed
            name = self.called or service
            return PLAIN if name is None else setting_for(self.policy, name)
        except Exception as error:  # noqa: BLE001 - a policy that cannot be read is plain
            self.failed("reading the policy", error)
            return PLAIN

    def failed(self, step: str, error: Exception) -> None:
        """Note, once for the call, that ``step`` raised and the default's answer is used. Only
        the kind of the error is logged: its text could hold a part of the answer."""
        if not self.warned:
            self.warned = True
            _log.warning(
                "%s failed (%s); the default's answer is used for this call",
                step,
                type(error).__name__,
            )


_CALL: contextvars.ContextVar[Call | None] = contextvars.ContextVar("mcparr_shown", default=None)


@contextlib.contextmanager
def calling(policy: MaskPolicy, called: str | None, *, action: bool = False) -> Iterator[Call]:
    """Within this block every text and error follows ``policy`` as it is now, for the service
    ``called``: a later change of the policy is for the next call."""
    call = Call(policy, called, action=action)
    token = _CALL.set(call)
    try:
        yield call
    finally:
        _CALL.reset(token)


@contextlib.contextmanager
def reading_as(service: str) -> Iterator[None]:
    """Within this block, a text is masked as the defaults mask it and, besides, hides what
    ``service``'s setting hides: never more openly than either (#450). For a tool of the stack
    that shows a service's text (``stack_health``): a kind that ``service`` shows is still hidden
    here, so the call shows nothing beyond the defaults and needs no ``Kinds shown`` line. Outside
    a call, nothing changes. A setting that cannot be read is the strictest: paths hidden."""
    outer = _CALL.get()
    if outer is None:
        yield
        return
    try:
        own = setting_for(outer.policy, service)
        fixed = Setting(hide_paths=own.hide_paths, hidden=own.hidden)
    except Exception as error:  # noqa: BLE001 - the strictest setting is used
        outer.failed("reading the policy", error)
        fixed = Setting(hide_paths=True)
    inner = Call(outer.policy, service, fixed=fixed)
    token = _CALL.set(inner)
    try:
        yield
    finally:
        _CALL.reset(token)


def _failed(step: str, error: Exception) -> None:
    """:meth:`Call.failed` for the call that is running, if there is one."""
    call = _CALL.get()
    if call is not None:
        call.failed(step, error)


def current_setting(service: str | None = None) -> Setting:
    call = _CALL.get()
    return PLAIN if call is None else call.setting(service)


def declare(kind: ValueKind, values: Iterable[object], *, service: str | None = None) -> None:
    """Declare ``values``, of ``kind`` (a tracker or indexer name, a display name, an IRC nick), as
    the answer being read holds them. Where the call's setting hides the kind, every text of the
    call (:func:`declared_names`) then has them masked, in the field and wherever else they
    stand; where it shows the kind (the default for a tracker or a display name) nothing is
    declared, so the answer is as it was. A service reads its answer, declares, and only then
    projects it.

    In an action's call every value is also declared for the whole call, shown or not
    (:func:`mcparr.safety.masker.declare_for_call`): its records hide it whatever the setting, and
    a repeat of the call hides it where the setting has changed since."""
    call = _CALL.get()
    if call is None:
        return
    try:
        category = _DECLARED[kind]
        found = {Literal(v, category) for v in values if isinstance(v, str) and v.strip() != ""}
        if call.action:
            declare_for_call(sorted(found, key=lambda lit: lit.value))
        if category not in call.setting(service).hidden:
            return
        if found - call.literals:
            call.literals |= found
            call.names = Declared(
                tuple(sorted(call.literals, key=lambda lit: (lit.value, lit.category)))
            )
    except Exception as error:  # noqa: BLE001 - nothing declared is the default's answer
        call.failed("declaring values", error)


def declared_names() -> Declared | None:
    """What the call's service declared (:func:`declare`), or None where it declared nothing."""
    call = _CALL.get()
    return None if call is None else call.names


def hides(kind: ValueKind, *, service: str | None = None) -> bool:
    """Whether the call's setting hides ``kind``, a kind that is declared by value."""
    try:
        return _DECLARED[kind] in current_setting(service).hidden
    except Exception as error:  # noqa: BLE001 - the default hides no declared kind
        _failed("reading what a setting hides", error)
        return False


def assistant_declared(service: str | None = None) -> Declared | None:
    """What the call declared (:func:`mcparr.safety.masker.declare_for_call`) and the assistant,
    or the person who is asked, may not read under the call's setting. A credential is always in.
    With no setting to read, everything is."""
    values = call_declared()
    call = _CALL.get()
    if values is None or call is None:
        return values
    try:
        setting = call.setting(service)
        shown = set(setting.restore)
        for category in (Category.TRACKER_NAME, Category.DISPLAY_NAME):
            if category not in setting.hidden:
                shown.add(category)
        if not setting.hide_paths:
            shown.add(Category.FILE_PATH)
        name = call.called or service
        if name is not None and ValueKind.DEVICE_NAME in call.policy.shown_for(name):
            shown.add(Category.DEVICE_NAME)
        return call_declared(frozenset(shown))
    except Exception as error:  # noqa: BLE001 - everything declared is the strict side
        call.failed("reading what a setting hides", error)
        return values


def with_call_values(declared: Declared | None, service: str | None = None) -> Declared | None:
    """``declared`` and :func:`assistant_declared` as one list, for a text of ``service``."""
    more = assistant_declared(service)
    if more is None:
        return declared
    if declared is None:
        return more
    return Declared(tuple(dict.fromkeys((*declared.literals, *more.literals))))


def kinds_line() -> str | None:
    """``Kinds shown: ...`` for the call's service where it shows more than its defaults; None
    otherwise, so a result with the default settings reads as it did before."""
    try:
        beyond = current_setting().beyond
        return f"Kinds shown: {', '.join(beyond)}" if beyond else None
    except Exception as error:  # noqa: BLE001 - the default's result has no such line
        _failed("writing the kinds line", error)
        return None


def kinds_recorded(policy: MaskPolicy, called: str | None) -> str | None:
    """What Activity records for a call: the same kinds, as a comma list."""
    if called is None:
        return None
    try:
        beyond = setting_for(policy, called).beyond
        return ",".join(beyond) if beyond else None
    except Exception as error:  # noqa: BLE001 - a policy that cannot be read shows nothing
        _log.warning(
            "reading the policy for the record failed (%s); no kinds are recorded",
            type(error).__name__,
        )
        return None


def checked_for(held: HeldSecrets) -> HeldSecrets:
    """The values a result is checked for at its end: with the user names left out where the
    call's service shows them. A credential is always in."""
    try:
        return held.credentials if Category.USER_NAME in current_setting().restore else held
    except Exception as error:  # noqa: BLE001 - every held value is the strict side
        _failed("choosing what a result is checked for", error)
        return held


def fixed(value: str | None, *, service: str | None = None) -> str | None:
    """``value``, a field an app fills from a fixed list (an agent, a guid, a quality profile, a
    time), or None where it has the shape of an address and the setting for the service does not
    show addresses: such a field is not text, so no pass reads it, and it must not carry one.
    It is text from outside all the same: a held credential in it is masked, in any case."""
    try:
        if value is None:
            return value
        value = mask_held(value)
        if current_setting(service).address:
            return value
        if _IPV4.sub(_ipv4, value) != value or _IPV6.sub(_ipv6, value) != value:
            return None
    except Exception as error:  # noqa: BLE001 - a field that cannot be read is not shown
        _failed("reading a fixed field", error)
        return None
    return value


# --- reading an answer over --------------------------------------------------------------------


def seen(
    service: str | None,
    value: str,
    declared: Declared | None,
    make: Callable[[], str | None],
    *,
    lines: bool = False,
) -> str | None:
    """``make()``, the default's answer for ``value``, read over by the setting of ``service``
    (see the module's docstring). ``make`` is the masker's call, which is made as it is, once.
    For an answer that is cut to a length, see :func:`read_over`."""
    setting = current_setting(service)
    if setting.plain:
        return make()
    with before_last_step() as pre:
        answer = make()
    if answer is None:
        return None
    return read_over(service, value, declared, pre[-1] if pre else None, answer, len(answer))[0]


def read_over(
    service: str | None,
    value: str,
    declared: Declared | None,
    pre: str | None,
    post: str,
    at: int,
    limit: int | None = None,
    *,
    lines: bool = False,
) -> tuple[str, int]:
    """``post``, the default's answer for ``value`` (``pre`` is it before the last step), read
    over by the setting of ``service``, and where the place ``at`` of ``post`` is in the result:
    the first ``at`` characters of ``post`` are what the default shows, and the first ``at`` of
    the result are what the setting shows of the same. What is written back never pushes the
    text beyond ``limit`` characters nor makes it show a character that the default's cut left
    out: a run is written back only if it ends before ``at`` and the text still fits (a run that
    would not fit stays hidden). A path that is hidden can take more room than it did: the cut is
    then made again, before a marker, in the text that is left."""
    setting = current_setting(service)
    if setting.plain:
        return post, at
    try:
        line = value if lines else one_line(value)
        read, place = post, at
        if setting.restore and pre is not None:
            read, place = _written_back(line, pre, read, setting.restore, declared, place, limit)
        if setting.hide_paths:
            read, place = hide_paths_at(read, place, line)
        if limit is not None and place > limit:
            place = _cut(read[:place], limit, MARKERS)
    except Exception as error:  # noqa: BLE001 - any step of the setting that fails is not used
        _failed("reading an answer over", error)
        return _strict(post, at, limit, setting.hide_paths, value, lines)
    return read, place


def _strict(
    post: str, at: int, limit: int | None, paths: bool, value: str, lines: bool
) -> tuple[str, int]:
    """The default's answer, with the paths hidden where the setting says so and that can be done
    (read against the text ``value``, if that can be done too), for a setting that could not be
    read over: never less masked than the default's."""
    if paths:
        for use in (True, False):
            try:
                raw = (value if lines else one_line(value)) if use else None
                read, place = hide_paths_at(post, at, raw)
                if limit is not None and place > limit:
                    place = _cut(read[:place], limit, MARKERS)
            except Exception as error:  # noqa: BLE001 - the next side, then the default's answer
                _log.debug("hiding paths failed (%s)", type(error).__name__)
                continue
            return read, place
    return post, at


def _written_back(
    line: str,
    pre: str,
    post: str,
    restore: frozenset[Category],
    declared: Declared | None,
    cut_at: int,
    limit: int | None,
) -> tuple[str, int]:
    """``post``, the answer the default gave for ``line``, with each run that is one value of a
    kind in ``restore`` written as it stood, and where the place ``cut_at`` is then. ``pre`` is the
    answer before the last step. A run past ``cut_at`` is not written back, and one is only where
    the text then still fits ``limit``."""
    text = strip_invisible(line)
    held = current_held()
    if text != line or not _could_hold_one(post, restore, declared, held):
        return post, cut_at
    after = [_laid(text, post, certain=sure) for sure in (False, True)]
    # The step changes the answer only where a password stands before an address, which is rare.
    before = after if pre == post else [_laid(text, pre, certain=sure) for sure in (False, True)]
    laid = [*before, *after]
    if any(one is None for one in laid):
        return post, cut_at
    first = set(laid[0] or []) & set(laid[1] or [])
    last = list(laid[2] or [])
    steady = first & set(laid[3] or [])
    masker = held_masker(held) if declared is None else declared.masker(frozenset(), held)
    spans: _Spans | None = None
    body = post.removesuffix(TRUNCATED)
    marks = list(_MARKER.finditer(body))
    if sum(len(found) for _, _, found in last) != len(marks):
        return post, cut_at
    picked: dict[int, int] = {}  # the index in ``last`` of each run to write back, and its mark
    index = 0
    for at, (start, end, found) in enumerate(last):
        mark_at = index
        index += len(found)
        if len(found) != 1 or (start, end, found) not in steady:
            continue
        run = text[start:end]
        kind = _kind(found[0], run)
        if kind is not None:
            if kind not in restore or (kind is Category.EMAIL and _login_like(text, start, end)):
                continue
        elif found[0] == REDACTED:
            if spans is None:
                spans = _Spans(masker.spans(text))
            if not spans.covers(start, end):
                continue
        else:
            continue
        picked[at] = mark_at
    if picked:
        if spans is None:
            spans = _Spans(masker.spans(text))
        for at in _hiding_more(text, last, picked, restore, held, spans):
            del picked[at]
    if not picked:
        return post, cut_at
    room = None if limit is None else limit - cut_at
    edits: list[tuple[int, int, str]] = []
    for run_at, mark_at in picked.items():
        start, end, _ = last[run_at]
        match = marks[mark_at]
        if match.start() >= cut_at:
            break
        grows = (end - start) - (match.end() - match.start())
        if room is not None and grows > room:
            continue
        room = None if room is None else room - grows
        edits.append((match.start(), match.end(), text[start:end]))
    written, place = replaced(body, cut_at, edits)
    return written + post[len(body) :], place


_WORD: Final = re.compile(r"\S+")


def _hiding_more(
    text: str,
    last: list[tuple[int, int, tuple[str, ...]]],
    picked: dict[int, int],
    restore: frozenset[Category],
    held: HeldSecrets | None,
    spans: _Spans,
) -> set[int]:
    """The runs among ``picked`` that must stay hidden. A run is written back only if nothing of a
    kind that stays hidden is in it, or in what is shown beside it (the word it stands in, up to
    the next run that stays hidden): that word is read by the finders that hide each kind, with
    the kinds in ``restore`` left out (see :func:`_holds_hidden`). The words of the text are found
    once, the nearest run that stays hidden on each side of every run in one pass each, and each
    word is read once, so the work grows with the text and not with the runs in it."""
    count = len(last)
    before = [0] * count
    edge = 0
    for at, (_, end, _) in enumerate(last):
        before[at] = edge
        if at not in picked:
            edge = end
    after = [len(text)] * count
    edge = len(text)
    for at in range(count - 1, -1, -1):
        after[at] = edge
        if at not in picked:
            edge = last[at][0]
    words = [(m.start(), m.end()) for m in _WORD.finditer(text)]
    starts = [start for start, _ in words]
    forms = _forms_of(held, restore)
    verdicts: dict[tuple[int, int], bool] = {}
    dropped: set[int] = set()
    for at in picked:
        start, end = last[at][0], last[at][1]
        first = bisect.bisect_right(starts, start) - 1
        if first >= 0 and words[first][1] > start:
            start = words[first][0]
        final = bisect.bisect_right(starts, last[at][1] - 1) - 1
        if final >= 0 and words[final][1] >= end:
            end = words[final][1]
        window = (max(start, before[at]), min(end, after[at]))
        if window not in verdicts:
            verdicts[window] = _holds_hidden(text, window, restore, forms, spans)
        if verdicts[window]:
            dropped.add(at)
    return dropped


# What reads as an address or an email in a word, with no regard for what stands before or after
# it: the word is a run and what is shown beside it, which can make a value the redactor's
# boundaries would not read in the answer as the default gave it.
_ADDRESS_LIKE: Final = re.compile(
    r"\d{1,3}(?:\.\d{1,3}){3}|(?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{0,4}|::[0-9A-Fa-f]{1,4}"
)
_EMAIL_LIKE: Final = re.compile(r"[\w.+%-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+")


def _forms_of(held: HeldSecrets | None, restore: frozenset[Category]) -> tuple[str, ...]:
    """Every written form, folded, of each held value of a kind not in ``restore``."""
    if held is None:
        return ()
    skipped = held.user_names if Category.USER_NAME in restore else frozenset()
    return _folded_forms(held.values, skipped)


@functools.lru_cache(maxsize=32)
def _folded_forms(values: tuple[str, ...], skipped: frozenset[str]) -> tuple[str, ...]:
    """The forms of ``values`` but ``skipped``: the same for the same values, so it is made once
    for the many texts of a call's results."""
    found: set[str] = set()
    for value in values:
        if value not in skipped:
            found.update(form.casefold() for form in written_forms(value))
    return tuple(found)


def _holds_hidden(
    text: str,
    window: tuple[int, int],
    restore: frozenset[Category],
    forms: tuple[str, ...],
    spans: _Spans,
) -> bool:
    """Whether the word ``window`` of ``text``, read by itself, holds a value of a kind not in
    ``restore``: an address or an email by its shape, as the redactor reads one (in the word as
    written, percent-decoded and with HTML references read); a held credential or user name in
    any form it is written in (``forms``), found anywhere in the word and not only as a word of
    its own; and a held or declared value, of a category that is not in ``restore``, that the
    masker found there (``spans``)."""
    start, end = window
    if any(span.category not in restore for span in spans.within(start, end)):
        return True
    word = text[start:end]
    views = {word, unquote(word), html.unescape(word), strip_invisible(word)}
    if Category.ADDRESS not in restore and any(_ADDRESS_LIKE.search(view) for view in views):
        return True
    if Category.EMAIL not in restore and any(_EMAIL_LIKE.search(view) for view in views):
        return True
    return bool(forms) and any(form in view.casefold() for view in views for form in forms)


def _kind(mark: str, run: str) -> Category | None:
    """The kind a shape pass hid ``run`` as: an address or an email, only where the run is
    exactly one."""
    if mark == REDACTED_IP and normalize_ip(run) is not None:
        return Category.ADDRESS
    if mark == REDACTED_EMAIL and normalize_email(run) is not None:
        return Category.EMAIL
    return None


def _could_hold_one(
    post: str, restore: frozenset[Category], declared: Declared | None, held: HeldSecrets | None
) -> bool:
    """Whether ``post`` has a marker that stands for a kind in ``restore``, before any layout is
    read: a shape's marker, or the marker of a user name or declared value of such a kind."""
    if Category.ADDRESS in restore and REDACTED_IP in post:
        return True
    if Category.EMAIL in restore and REDACTED_EMAIL in post:
        return True
    if REDACTED not in post:
        return False
    if Category.USER_NAME in restore and held is not None and held.user_names:
        return True
    return declared is not None and any(lit.category in restore for lit in declared.literals)


_LOGIN_BEFORE: Final = re.compile(r"(?:^|[^A-Za-z0-9_.\-])([A-Za-z0-9_.\-]{1,64}):$")


def _login_like(text: str, start: int, end: int) -> bool:
    """Whether an email the default hid could be a password before an address, which no setting
    shows: it stands right after ``word:`` (``user:hunter2x@host``, the shape the last step reads
    as a login; ``mailto:`` is not one). The same text as an email, or as a login, cannot be told
    apart, so it stays hidden."""
    before = _LOGIN_BEFORE.search(text[max(0, start - 70) : start])
    return before is not None and before.group(1).lower() != "mailto"


class _Spans:
    """The masker's spans of a text, in order, found by place: those in a stretch, or whether a
    run is made of them with no gap."""

    def __init__(self, spans: list[Span]) -> None:
        self._spans = sorted(spans, key=lambda s: (s.start, s.end))
        self._starts = [s.start for s in self._spans]
        reach = 0
        self._reach: list[int] = []  # the furthest end of the spans up to each one
        for span in self._spans:
            reach = max(reach, span.end)
            self._reach.append(reach)

    def within(self, start: int, end: int) -> list[Span]:
        """The spans that overlap ``start`` to ``end``."""
        low = bisect.bisect_right(self._reach, start)  # the first span that ends after start
        high = bisect.bisect_left(self._starts, end)
        return [s for s in self._spans[low:high] if s.end > start]

    def covers(self, start: int, end: int) -> bool:
        """Whether the run is made of spans, laid with no gap from its start to its end: not
        where a part of it is no span (a credential's shape, for one), so that it is not one value
        of a kind; what else is in a run is read by :func:`_holds_hidden`."""
        inside = self.within(start, end)
        if not inside or inside[0].start != start:
            return False
        reached = start
        for span in inside:
            if span.start > reached:
                return False
            reached = max(reached, span.end)
        return reached == end


# --- file paths in free text -------------------------------------------------------------------

# A name inside a path: no white space, no slash, no quote or bracket.
_NAME: Final = r"[^\s\\/\"`<>|]"
_ENCODED_NAME: Final = r"(?:(?!%2[Ff]|%5[Cc])[^\s\\/\"`<>|])"
_BEFORE: Final = r"(?<![\w.~/\\@%+\-)\]}{hold}])"
# An HTTP verb before it: ``GET /api/v3/status`` names a route, not a file.
_VERBS: Final = "".join(
    rf"(?<!{verb} )" for verb in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")
)
# ``and /or``: the word "or" with a slash, after "and", is no path.
_AND_OR: Final = r"(?!(?<=\band )/or(?![\w/\\\-]|\.\w))"
_START: Final = (
    # an absolute POSIX path: a slash and one name at least, not the path of a URL
    rf"{_VERBS}{_BEFORE}{_AND_OR}/{_NAME}+(?:/+{_NAME}+)*",
    # a Windows drive path (also after a word: ``mp4C:\\x`` is more likely a path than a word)
    rf"(?<![A-Za-z{{hold}}])[A-Za-z]:[\\/]+{_NAME}+(?:[\\/]+{_NAME}+)*",
    # a UNC path, with backslashes or with slashes
    rf"{_BEFORE}\\{{2,}}{_NAME}+\\+{_NAME}+(?:\\+{_NAME}+)*",
    rf"(?<![\w:/.~\\@%+\-)\]}}{{hold}}])//{_NAME}+(?:/{_NAME}+)+",
    # a home path
    rf"{_BEFORE}~/{_NAME}+(?:/{_NAME}+)*",
    # a file URL
    rf"(?<![\w{{hold}}])file:/{{2,3}}{_NAME}+(?:/{_NAME}+)*",
    # a path written percent-encoded (``%2Fmnt%2Fmedia``)
    rf"(?<![\w%{{hold}}])(?:%2[Ff]{_ENCODED_NAME}+)+",
)
# What a quote can open as a path, which the next quote of its kind closes.
_OPENS: Final = r"(?:/|~/|[A-Za-z]:[\\/]|\\\\|file:/|%2[Ff])"
_HOLD_CHARS: Final = ("\ue000", "\ue001", "\ue002", "\ue003")
# A word that cannot be in a path in text such as an error: the path ends before it.
_STOPS: Final = re.compile(r"[\"`<>|]")
# A word that begins another path or a URL is not the rest of this one.
_NEW_PATH: Final = re.compile(rf"[(\[{{]*(?:{_OPENS}|[A-Za-z][A-Za-z0-9+.\-]*://)")
_EXTENSION: Final = re.compile(r"\.[A-Za-z][A-Za-z0-9]{1,4}[.:!?,;)]*$")
_SPACED_WORD: Final = re.compile(r"[ \t]+(\S+)")
# The most words after the first that a path with spaces in it is read on through, and the most
# that a file name is looked for in.
_REACH: Final = 12
_FILE_REACH: Final = 6


def _grow(joined: str, start: int, end: int, hold: str, *, stops: bool = True) -> int:
    """Where the path that begins at ``start`` and whose first word ends at ``end`` ends: on
    through spaces, as long as what follows is still a path.

    A word with a slash or a backslash in it that does not begin another path or a URL belongs to
    it (the last such word, within :data:`_REACH` words, ends its directories). Its file name goes
    on through the words up to the one with an extension, within :data:`_FILE_REACH`; where none
    has one, through the words that begin with a capital, a digit, a letter without case (as
    Japanese or Arabic have them) or a bracket (a directory has no extension, and a word in lower
    case could begin the text after the path). A word with a
    quote, an angle bracket or a pipe in it ends the path, and so does one of MCParr's markers
    (``hold`` stands for each) unless ``stops`` is False: a text that has no markers, or where
    what each marker stands for is not known, is read with them as words."""
    words: list[tuple[int, int]] = []
    pos = end
    while len(words) < _REACH and (found := _SPACED_WORD.match(joined, pos)) is not None:
        word = found.group(1)
        if _STOPS.search(word) or _NEW_PATH.match(word) or (stops and hold in word):
            break
        words.append((found.start(1), found.end(1)))
        pos = found.end(1)
    through = end
    used = 0
    for at, (first, last) in enumerate(words):
        word = joined[first:last]
        if ("/" in word or "\\" in word) and word.strip("/\\"):
            through, used = last, at + 1
    cut = max(joined.rfind("/", start, through), joined.rfind("\\", start, through))
    if _EXTENSION.search(joined[cut + 1 : through]) is None:
        rest = words[used:]
        named = next(
            (last for first, last in rest[:_FILE_REACH] if _EXTENSION.search(joined[first:last])),
            None,
        )
        if named is not None:
            through = named
        else:
            for first, last in rest:
                if not _begins_a_name(joined[first]):
                    break
                through = last
    while through > start:
        tail = joined[through - 1]
        if tail in ".:!?,;" or (tail in ")]}" and _unbalanced(joined[start:through], tail)):
            through -= 1
        else:
            break
    return through


def _begins_a_name(char: str) -> bool:
    """Whether a word that begins with ``char`` may go on a path: an opening bracket of any script
    (``(``, or the corner and lenticular ones of Japanese), a capital, a digit or a letter without
    case. The Georgian letters (U+10D0 to U+10FF) are lower case for Python, but are the letters
    of a script that has no capital in writing, so they count as the others do (#418)."""
    if unicodedata.category(char) == "Ps":
        return True
    return char.isalnum() and (not char.islower() or "\u10d0" <= char <= "\u10ff")


_PAIRS: Final = {")": "(", "]": "[", "}": "{"}


def _unbalanced(path: str, closer: str) -> bool:
    """Whether ``path`` ends in a ``closer`` with no opener of its own before it."""
    return path.count(closer) > path.count(_PAIRS[closer])


def hide_paths(text: str) -> str:
    """``text`` with each file path found by its shape masked (see :func:`hide_paths_at`)."""
    return hide_paths_at(text, len(text))[0]


def hide_paths_at(text: str, at: int, raw: str | None = None) -> tuple[str, int]:
    """``text`` with each file path found by its shape masked (see the module's docstring), and
    where the place ``at`` of ``text`` is then.

    A path is an absolute POSIX path with a name in it, a Windows drive path, a UNC path, a home
    path, a file URL or a path written percent-encoded, and not the path of a URL, a fraction or a
    date. One that a quote opens is masked up to the quote that closes it; the others to where
    :func:`_grow` ends them. A relative path is not found. MCParr's own markers inside a path go
    with it.

    With ``raw``, the text that ``text`` is the answer for, a path is also looked for in ``raw``,
    where nothing is held and so no marker stands in it, and the answer is masked over every path
    found there that has a marker in it: where a held value lies inside what is a path with
    nothing held, the whole path goes, whatever the marker hid (see :func:`_widened`)."""
    if not _could_hold_path(text) and (raw is None or not _could_hold_path(raw)):
        return text, at
    body = text.removesuffix(TRUNCATED)
    found = _path_edits(body, stops=True)
    if found is None:
        return REDACTED, len(REDACTED)  # a text that holds every stand-in: not read, masked whole
    if raw is not None and _MARKER.search(body) is not None:
        found = _merged([*found, *_widened(raw, text, body, found)])
    if not found:
        return text, at
    hidden, place = replaced(body, at, [(start, end, REDACTED) for start, end in found])
    return hidden + text[len(body) :], place


def _could_hold_path(text: str) -> bool:
    return "/" in text or "\\" in text or "~" in text or "%2" in text.lower()


def _merged(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """``spans`` in order, those that overlap or touch made one."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _path_edits(body: str, *, stops: bool) -> list[tuple[int, int]] | None:
    """The paths of ``body`` found by their shape, as places of ``body``; None for a text that
    holds every stand-in for a marker (it is not read). With ``stops`` False a marker is read as a
    word of the path (see :func:`_grow`)."""
    if not _could_hold_path(body):
        return []
    pieces = _MARKER.split(body)
    marks = _MARKER.findall(body)
    hold = next((c for c in _HOLD_CHARS if c not in body), None)
    if hold is None:
        return None
    joined = hold.join(pieces)
    # Where a place of ``joined`` is in ``body``: each stand-in is one character for a marker.
    holds = [i for i, c in enumerate(joined) if c == hold]
    extra = [0, *itertools.accumulate(len(mark) - 1 for mark in marks)]

    def in_body(place: int) -> int:
        return place + extra[bisect.bisect_left(holds, place)]

    pattern = _path_pattern(hold)
    edits: list[tuple[int, int]] = []
    pos = 0
    while (match := pattern.search(joined, pos)) is not None:
        if match.group("quote") is not None:
            start, end = match.start("inside"), match.end("inside")
            pos = match.end()
        else:
            start = match.start()
            end = _grow(joined, start, match.end(), hold, stops=stops)
            pos = max(end, match.end())
        if end <= start:
            pos = max(pos, start + 1)
            continue
        edits.append((in_body(start), in_body(end)))
    return edits


def _widened(raw: str, text: str, body: str, found: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The places of ``body`` of each path of ``raw`` (the text as it is, with nothing held) that
    has a run of ``raw`` that ``text`` hides in it. Where ``text`` cannot be laid over ``raw``,
    the paths of ``body`` are read again with each marker a word of the path: more is hidden, and
    a held value is no longer a place where a path ends."""
    paths = _path_edits(raw, stops=True)
    if not paths:
        return []
    laid = _laid(raw, text)
    marks = list(_MARKER.finditer(body))
    if laid is None or sum(len(kinds) for _, _, kinds in laid) != len(marks):
        return _path_edits(body, stops=False) or []
    # Each run of ``raw`` and the place of ``body`` its markers are at.
    runs: list[tuple[int, int, int, int]] = []
    index = 0
    for start, end, kinds in laid:
        runs.append((start, end, marks[index].start(), marks[index + len(kinds) - 1].end()))
        index += len(kinds)
    run_starts = [run[0] for run in runs]
    widened: list[tuple[int, int]] = []
    for start, end in paths:
        # The runs that begin before the path's end: the last of them touches it, or none does.
        last = bisect.bisect_left(run_starts, end)
        if last == 0 or runs[last - 1][1] <= start:
            continue
        here = _place(raw, body, runs, run_starts, start, False)
        there = _place(raw, body, runs, run_starts, end, True)
        if here is None or there is None:
            return _path_edits(body, stops=False) or []
        widened.append((here, there))
    return widened


def _place(
    raw: str,
    body: str,
    runs: list[tuple[int, int, int, int]],
    run_starts: list[int],
    place: int,
    last: bool,
) -> int | None:
    """Where the place ``place`` of ``raw`` is in ``body``: a place in a run is the start of its
    markers, or their end where it is the end (``last``) of a path; one between runs is as far
    from the marker before it as it was. None where the text there is not the same. The runs are
    in order and share no character, so only those next to the place are looked at."""
    before: tuple[int, int, int, int] | None = None
    near = bisect.bisect_right(run_starts, place)
    for run in runs[max(0, near - 2) : near]:
        if run[0] < place < run[1] or (run[0] == place and not last) or (run[1] == place and last):
            return run[3] if last else run[2]
        if run[1] <= place:
            before = run
        else:
            break
    moved = place + (before[3] - before[1] if before is not None else 0)
    seen = place - 1 if last else place
    shown = moved - 1 if last else moved
    if shown < 0 or shown >= len(body) or seen >= len(raw) or body[shown] != raw[seen]:
        return None
    return moved


_PATTERNS: dict[str, re.Pattern[str]] = {}


def _path_pattern(hold: str) -> re.Pattern[str]:
    # A quote closes the path only where no letter or digit follows it: the apostrophe of
    # ``/tv/It's Time`` does not.
    found = _PATTERNS.get(hold)
    if found is None:
        quoted = rf"(?P<quote>[\"'`])(?={_OPENS})(?P<inside>[^\n]*?)(?P=quote)(?!\w)"
        found = _PATTERNS[hold] = re.compile(
            "|".join([quoted, *(shape.replace("{hold}", hold) for shape in _START)])
        )
    return found
