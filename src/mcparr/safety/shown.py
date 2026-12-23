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
  (:func:`hide_paths`), names with spaces in them included.

Nothing is written back that does not lie in a run of the answer the default gave, and the answer is
checked once more for every credential MCParr holds. A setting that cannot be used (no policy, no
snapshot, a layout that cannot be read) leaves the answer as the default gave it.
"""

from __future__ import annotations

import bisect
import contextlib
import contextvars
import html
import itertools
import re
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
    Masker,
    Span,
    _laid,
    held_masker,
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

    def setting(self, service: str | None) -> Setting:
        name = self.called or service
        return PLAIN if name is None else setting_for(self.policy, name)


_CALL: contextvars.ContextVar[Call | None] = contextvars.ContextVar("mcparr_shown", default=None)


@contextlib.contextmanager
def calling(policy: MaskPolicy, called: str | None) -> Iterator[Call]:
    """Within this block every text and error follows ``policy`` as it is now, for the service
    ``called``: a later change of the policy is for the next call."""
    call = Call(policy, called)
    token = _CALL.set(call)
    try:
        yield call
    finally:
        _CALL.reset(token)


def current_setting(service: str | None = None) -> Setting:
    call = _CALL.get()
    return PLAIN if call is None else call.setting(service)


def declare(kind: ValueKind, values: Iterable[object], *, service: str | None = None) -> None:
    """Declare ``values``, of ``kind`` (a tracker or indexer name, a display name, an IRC nick), as
    the answer being read holds them. Where the call's setting hides the kind, every text of the
    call (:func:`declared_names`) then has them masked, in the field and wherever else they
    stand; where it shows the kind (the default for a tracker or a display name) nothing is
    declared, so the answer is as it was. A service reads its answer, declares, and only then
    projects it."""
    call = _CALL.get()
    if call is None:
        return
    category = _DECLARED[kind]
    if category not in call.setting(service).hidden:
        return
    found = {Literal(v, category) for v in values if isinstance(v, str) and v.strip() != ""}
    if found - call.literals:
        call.literals |= found
        call.names = Declared(
            tuple(sorted(call.literals, key=lambda lit: (lit.value, lit.category)))
        )


def declared_names() -> Declared | None:
    """What the call's service declared (:func:`declare`), or None where it declared nothing."""
    call = _CALL.get()
    return None if call is None else call.names


def hides(kind: ValueKind, *, service: str | None = None) -> bool:
    """Whether the call's setting hides ``kind``, a kind that is declared by value."""
    return _DECLARED[kind] in current_setting(service).hidden


def kinds_line() -> str | None:
    """``Kinds shown: ...`` for the call's service where it shows more than its defaults; None
    otherwise, so a result with the default settings reads as it did before."""
    beyond = current_setting().beyond
    return f"Kinds shown: {', '.join(beyond)}" if beyond else None


def kinds_recorded(policy: MaskPolicy, called: str | None) -> str | None:
    """What Activity records for a call: the same kinds, as a comma list."""
    if called is None:
        return None
    beyond = setting_for(policy, called).beyond
    return ",".join(beyond) if beyond else None


def checked_for(held: HeldSecrets) -> HeldSecrets:
    """The values a result is checked for at its end: with the user names left out where the
    call's service shows them. A credential is always in."""
    return held.credentials if Category.USER_NAME in current_setting().restore else held


def fixed(value: str | None, *, service: str | None = None) -> str | None:
    """``value``, a field an app fills from a fixed list (an agent, a guid, a quality profile, a
    time), or None where it has the shape of an address and the setting for the service does not
    show addresses: such a field is not text, so no pass reads it, and it must not carry one."""
    if value is None or current_setting(service).address:
        return value
    if _IPV4.sub(_ipv4, value) != value or _IPV6.sub(_ipv6, value) != value:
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
    line = value if lines else one_line(value)
    try:
        read, place = post, at
        if setting.restore and pre is not None:
            read, place = _written_back(line, pre, read, setting.restore, declared, place, limit)
        if setting.hide_paths:
            read, place = hide_paths_at(read, place)
    except (RecursionError, MemoryError, ValueError):
        # What was read over is not used: the default's answer, with the paths hidden as the
        # setting says, is the strict side.
        read, place = hide_paths_at(post, at) if setting.hide_paths else (post, at)
    if limit is not None and place > limit:
        place = _cut(read[:place], limit, MARKERS)
    return read, place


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
    spans: list[Span] | None = None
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
                spans = masker.spans(text)
            if not _covered(spans, start, end):
                continue
        else:
            continue
        picked[at] = mark_at
    for at in _hiding_more(text, last, picked, restore, held, masker):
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


def _hiding_more(
    text: str,
    last: list[tuple[int, int, tuple[str, ...]]],
    picked: dict[int, int],
    restore: frozenset[Category],
    held: HeldSecrets | None,
    masker: Masker,
) -> set[int]:
    """The runs among ``picked`` that must stay hidden. A run is written back only if nothing of a
    kind that stays hidden is in it, or in what is shown beside it (the word it stands in, up to
    the next run that stays hidden): that word is read by itself, by the finders that hide each
    kind, with the kinds in ``restore`` left out (see :func:`_holds_hidden`)."""
    dropped: set[int] = set()
    verdicts: dict[tuple[int, int], bool] = {}
    for at in picked:
        before = max((e for i, (_, e, _) in enumerate(last[:at]) if i not in picked), default=0)
        after = min(
            (s for i, (s, _, _) in enumerate(last[at + 1 :], at + 1) if i not in picked),
            default=len(text),
        )
        start, end = last[at][0], last[at][1]
        while start > before and not text[start - 1].isspace():
            start -= 1
        while end < after and not text[end].isspace():
            end += 1
        if (start, end) not in verdicts:
            verdicts[start, end] = _holds_hidden(text[start:end], restore, held, masker)
        if verdicts[start, end]:
            dropped.add(at)
    return dropped


# What reads as an address or an email in a word, with no regard for what stands before or after
# it: the word is a run and what is shown beside it, which can make a value the redactor's
# boundaries would not read in the answer as the default gave it.
_ADDRESS_LIKE: Final = re.compile(
    r"\d{1,3}(?:\.\d{1,3}){3}|(?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{0,4}|::[0-9A-Fa-f]{1,4}"
)
_EMAIL_LIKE: Final = re.compile(r"[\w.+%-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+")


def _holds_hidden(
    word: str, restore: frozenset[Category], held: HeldSecrets | None, masker: Masker
) -> bool:
    """Whether ``word``, read by itself, holds a value of a kind not in ``restore``: an address or
    an email by its shape, as the redactor reads one (in the word as written, percent-decoded and
    with HTML references read); a held credential or user name in any form it is written in, found
    anywhere in the word and not only as a word of its own; and whatever the masker finds there
    (held and declared values, of any category) that is not of a kind in ``restore``."""
    views = {word, unquote(word), html.unescape(word), strip_invisible(word)}
    if Category.ADDRESS not in restore and any(_ADDRESS_LIKE.search(view) for view in views):
        return True
    if Category.EMAIL not in restore and any(_EMAIL_LIKE.search(view) for view in views):
        return True
    folded = [view.casefold() for view in views]
    for value in held.values if held is not None else ():
        if held is not None and value in held.user_names and Category.USER_NAME in restore:
            continue
        if any(form.casefold() in view for form in written_forms(value) for view in folded):
            return True
    return any(span.category not in restore for span in masker.spans(word))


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


def _covered(spans: list[Span], start: int, end: int) -> bool:
    """Whether the run the masker marked itself is made of spans, laid with no gap from its start
    to its end: a run with a part that is no span (a credential's shape, for one) is not one value
    of a kind, and what else is in a run is read by :func:`_holds_hidden`."""
    inside = sorted(s for s in spans if s.start < end and s.end > start)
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
_NAME: Final = r"[^\s\\/\"'`<>|,;()\[\]{}]"
_ENCODED_NAME: Final = r"(?:(?!%2[Ff]|%5[Cc])[^\s\\/\"'`<>|,;()\[\]{}])"
_BEFORE: Final = r"(?<![\w.~/\\@%+\-)\]}{hold}])"
_START: Final = (
    # an absolute POSIX path: a slash and one name at least, not the path of a URL
    rf"{_BEFORE}(?:/{_NAME}+)+",
    # a Windows drive path (also after a word: ``mp4C:\\x`` is more likely a path than a word)
    rf"(?<![{{hold}}])[A-Za-z]:[\\/]{_NAME}+(?:[\\/]{_NAME}+)*",
    # a UNC path, with backslashes or with slashes
    rf"{_BEFORE}\\\\{_NAME}+\\{_NAME}+(?:\\{_NAME}+)*",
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
_STOPS: Final = re.compile(r"[\"'`<>|]")
# A word that begins another path or a URL is not the rest of this one.
_NEW_PATH: Final = re.compile(rf"{_OPENS}|[A-Za-z][A-Za-z0-9+.\-]*://")
_EXTENSION: Final = re.compile(r"\.[A-Za-z][A-Za-z0-9]{1,4}[.:!?,;)]*$")
_SPACED_WORD: Final = re.compile(r"[ \t]+(\S+)")
# The most words after the first that a path with spaces in it is read on through, and the most
# that a file name is looked for in.
_REACH: Final = 12
_FILE_REACH: Final = 6


def _grow(joined: str, start: int, end: int, hold: str) -> int:
    """Where the path that begins at ``start`` and whose first word ends at ``end`` ends: on
    through spaces, as long as what follows is still a path.

    A word with a slash or a backslash in it that does not begin another path or a URL belongs to
    it (the last such word, within :data:`_REACH` words, ends its directories). Its file name goes
    on through the words up to the one with an extension, within :data:`_FILE_REACH`; where none
    has one, through the words that begin with a capital or a digit (a directory has
    no extension, and a word in lower case could begin the text after the path). A word with a
    quote, an angle bracket or a pipe in it, or one of MCParr's markers (``hold`` stands for each),
    ends the path."""
    words: list[tuple[int, int]] = []
    pos = end
    while len(words) < _REACH and (found := _SPACED_WORD.match(joined, pos)) is not None:
        word = found.group(1)
        if _STOPS.search(word) or _NEW_PATH.match(word) or hold in word:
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
                if not (joined[first].isupper() or joined[first].isdigit()):
                    break
                through = last
    while through > start and joined[through - 1] in ".:!?,;":
        through -= 1
    return through


def hide_paths(text: str) -> str:
    """``text`` with each file path found by its shape masked (see :func:`hide_paths_at`)."""
    return hide_paths_at(text, len(text))[0]


def hide_paths_at(text: str, at: int) -> tuple[str, int]:
    """``text`` with each file path found by its shape masked (see the module's docstring), and
    where the place ``at`` of ``text`` is then.

    A path is an absolute POSIX path with a name in it, a Windows drive path, a UNC path, a home
    path, a file URL or a path written percent-encoded, and not the path of a URL, a fraction or a
    date. One that a quote opens is masked up to the quote that closes it; the others to where
    :func:`_grow` ends them. A relative path is not found. MCParr's own markers inside a path go
    with it."""
    if "/" not in text and "\\" not in text and "~" not in text and "%2" not in text.lower():
        return text, at
    body = text.removesuffix(TRUNCATED)
    pieces = _MARKER.split(body)
    marks = _MARKER.findall(body)
    hold = next((c for c in _HOLD_CHARS if c not in body), None)
    if hold is None:
        return REDACTED, len(REDACTED)  # a text that holds every stand-in: not read, masked whole
    joined = hold.join(pieces)
    # Where a place of ``joined`` is in ``body``: each stand-in is one character for a marker.
    holds = [i for i, c in enumerate(joined) if c == hold]
    extra = [0, *itertools.accumulate(len(mark) - 1 for mark in marks)]

    def in_body(place: int) -> int:
        return place + extra[bisect.bisect_left(holds, place)]

    pattern = _path_pattern(hold)
    edits: list[tuple[int, int, str]] = []
    pos = 0
    while (match := pattern.search(joined, pos)) is not None:
        if match.group("quote") is not None:
            start, end = match.start("inside"), match.end("inside")
            pos = match.end()
        else:
            start = match.start()
            end = _grow(joined, start, match.end(), hold)
            pos = max(end, match.end())
        if end <= start:
            pos = max(pos, start + 1)
            continue
        edits.append((in_body(start), in_body(end), REDACTED))
    if not edits:
        return text, at
    hidden, place = replaced(body, at, edits)
    return hidden + text[len(body) :], place


_PATTERNS: dict[str, re.Pattern[str]] = {}


def _path_pattern(hold: str) -> re.Pattern[str]:
    found = _PATTERNS.get(hold)
    if found is None:
        quoted = rf"(?P<quote>[\"'`])(?={_OPENS})(?P<inside>[^\n]*?)(?P=quote)"
        found = _PATTERNS[hold] = re.compile(
            "|".join([quoted, *(shape.replace("{hold}", hold) for shape in _START)])
        )
    return found
