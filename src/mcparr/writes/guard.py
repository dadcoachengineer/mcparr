"""What a call that changes something may contain.

:func:`check_arguments` looks at a call's arguments after they are typed and before anything is
read for a plan. :func:`check_request` looks at the path, query and body of a write right before
it leaves. Both raise :class:`GuardRefused`, which names where the trouble is and never what it
is, and the caller then sends nothing. Anything that goes wrong inside is a refusal too.

Refused:

- a value MCParr holds (a configured credential or user name, and the bearer token the caller
  came with), in any argument, as written or encoded: in the forms
  :class:`~mcparr.safety.redact.HeldSecrets` finds, and in what :data:`_DECODERS` read, applied
  up to :data:`_DEPTH` times;
- such a value in pieces over arguments, joined with and without a space: all the text and number
  arguments in the order they are declared, that order reversed, and every two of them either
  way round; a list's items in their order. A choice from a ``Literal`` or an ``Enum`` takes no
  part;
- such a value in pieces over one part of a request, joined with and without a space: the text
  values of the query or of the body in order and without the keys, the text values under one
  key name, and from the last 256 characters of the path into the first 256 of either of those;
- a string argument whose kind (:func:`~mcparr.writes.argument_kinds.kind_of`) cannot be told,
  one with a character that does not show, or one past the size bounds here.

Not caught, so no document may claim it: a value reversed, rotated (rot13), spaced out, cut
short, in Base32, in lower-cased Base64, in five layers of Base64, with a look-alike letter,
written as words, or in any encoding not named above; pieces that are out of order within one
list; three or more pieces that are out of order across arguments; a held value shorter than 8
characters inside a longer word; three argument pieces, in order, with another text between
them; pieces out of order in a request, split between its query and its body, with another text
value between them, split between a text and a number, or split between the path and a value
with more than 256 characters on either side or a short one that no join begins with.
Whether an argument was copied from text a service sent is not looked at.

The bearer token is kept for one check only. It is looked for by plain substring search, so no
pattern is compiled from it, to the same depth of encoding as a held value and everywhere before
the search for held values, which remembers what it reads.
"""

from __future__ import annotations

import binascii
import html
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from enum import Enum
from itertools import permutations
from typing import Final
from urllib.parse import unquote, unquote_plus

import anyio
import anyio.to_thread
from pydantic import BaseModel

from mcparr.safety.fence import clean_text, strip_invisible
from mcparr.safety.redact import HeldSecrets, written_forms
from mcparr.tools.registry import ToolInput
from mcparr.writes.argument_kinds import kind_of
from mcparr.writes.classes import ArgKind

MAX_ARGUMENT_VALUES: Final = 256
MAX_ARGUMENT_CHARS: Final = 8192
MAX_REASON: Final = 200
MAX_REQUEST_CHARS: Final = 65_536
MAX_REQUEST_VALUES: Final = 20_000
# Distinct key names in the query or the body of one request.
MAX_REQUEST_KEYS: Final = 256
# How much of a path's end, and of the values after it, are joined across the two.
_ACROSS: Final = 256
_MAX_REQUEST_DEPTH: Final = 32
# How many times a text is decoded over: an encoding of an encoding is read.
_DEPTH: Final = 2
# Threads for the checks of all calls together.
POOL: Final = anyio.CapacityLimiter(2)
_JOINED: Final = "the text arguments together"
CHECK_FAILED: Final = "the check, which failed"
_NO_TOKEN: Final = "the request's bearer token, which could not be read"  # noqa: S105 - a place
# Said of every refusal of a text, whatever was found, so that it answers no guess of a value.
_WHY: Final = (
    "The text there may contain a user name, password or key that MCParr stores, or characters "
    "or a size it does not accept. The owner's allowed lists may not be the cause."
)
_WHY_FAILED: Final = (
    "MCParr's check of what may be sent failed, so it refused. The owner's allowed lists may not "
    "be the cause."
)


class GuardRefused(Exception):
    """A call is refused and nothing was sent. ``where`` names an argument or a part of the
    request; neither it nor the message, which is what a caller is told, holds any value."""

    def __init__(self, where: str) -> None:
        self.where = where
        if where == CHECK_FAILED:
            said = f"Not allowed. {_WHY_FAILED}"
        elif where == _NO_TOKEN:
            said = f"Not allowed in {where}."
        else:
            said = f"Not allowed in {where}. {_WHY}"
        super().__init__(f"{said} Nothing was sent.")


# Decoders: each gives what a text may stand for, or the text itself where it holds no such code.
_ESCAPE: Final = re.compile(r"""\\(?:u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2})|(["'\\/bfnrt]))""")
_SHORT_ESCAPES: Final = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_HEX_RUNS: Final = re.compile(r"[0-9A-Fa-f]{8,}")
_BASE64_RUNS: Final = re.compile(r"[A-Za-z0-9+/_-]{6,}")
_URL_ALPHABET: Final = str.maketrans("-_", "+/")


def _percent(text: str) -> str:
    return unquote(text) if "%" in text else text


def _percent_plus(text: str) -> str:
    return unquote_plus(text) if "%" in text and "+" in text else text


def _unescape(match: re.Match[str]) -> str:
    code = match.group(1) or match.group(2)
    if code:
        return chr(int(code, 16))
    return _SHORT_ESCAPES.get(match.group(3), match.group(3))


def _escapes(text: str) -> str:
    """``text`` with JSON and string escapes read, a surrogate pair as its one character."""
    if "\\" not in text:
        return text
    read = _ESCAPE.sub(_unescape, text)
    return read.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _entities(text: str) -> str:
    return html.unescape(text) if "&" in text else text


def _hex(text: str) -> str:
    """The bytes of each run of hex digits, read from its first and its second digit."""
    found = []
    for run in _HEX_RUNS.findall(text):
        for first in (0, 1):
            digits = run[first:]
            found.append(binascii.a2b_hex(digits[: len(digits) // 2 * 2]))
    return "\n".join(data.decode("utf-8", "replace") for data in found) if found else text


def _base64(text: str) -> str:
    """Each run of Base64, either alphabet, read from each of its first four characters."""
    found = []
    for run in _BASE64_RUNS.findall(text):
        segment = run.translate(_URL_ALPHABET)
        for first in range(4):
            part = segment[first:]
            part = part[: len(part) - (len(part) % 4 == 1)]
            found.append(binascii.a2b_base64(part + "=" * (-len(part) % 4)))
    return "\n".join(data.decode("utf-8", "replace") for data in found) if found else text


_DECODERS: Final[tuple[Callable[[str], str], ...]] = (
    strip_invisible,
    _percent,
    _percent_plus,
    _escapes,
    _entities,
    _hex,
    _base64,
)


def _views(text: str) -> list[str]:
    """``text`` and what it decodes to, up to :data:`_DEPTH` times over."""
    seen = {text: None}
    level = [text]
    for _ in range(_DEPTH):
        made = []
        for view in level:
            for decode in _DECODERS:
                read = decode(view)
                if read and read not in seen:
                    seen[read] = None
                    made.append(read)
        level = made
    return list(seen)


class _Caller:
    """The forms of the caller's token, for one check; emptied when the check ends."""

    __slots__ = ("forms",)

    def __init__(self, authorization: str | None) -> None:
        scheme, _, presented = (authorization or "").partition(" ")
        token = presented.strip(" \t")
        # A token is printable ASCII: anything else is not one that can be read here.
        ok = scheme.lower() == "bearer" and token.isascii() and token.isprintable()
        forms = written_forms(token) if ok else frozenset[str]()
        self.forms: tuple[str, ...] = tuple(form for form in forms if form)

    def __repr__(self) -> str:
        return "<the caller's token, not shown>"


# A place and the text to look in there.
_Unit = tuple[str, str]


def _deeper(text: str) -> tuple[str, ...]:
    """``text`` and what its Base64 reads to, once and twice more: the search for held values
    reads that far past a view (see :mod:`mcparr.safety.encoded`), so the token's does too."""
    once = _base64(text)
    return text, strip_invisible(once), strip_invisible(_base64(once))


def _search(units: Sequence[_Unit], held: HeldSecrets, caller: _Caller) -> str | None:
    """Where the first unit is that holds the caller's token or a held value; None if none."""
    if not caller.forms:
        return _NO_TOKEN
    views = [(where, _views(text)) for where, text in units]
    # The token first, everywhere: the search for held values remembers the runs it reads.
    for where, texts in views:
        if any(form in read for text in texts for read in _deeper(text) for form in caller.forms):
            return where
    for where, texts in views:
        if _holds_stored(texts, held):
            return where
    return None


def _holds_stored(views: Sequence[str], held: HeldSecrets) -> bool:
    return any(held.extent(text)[0] for text in views)


def refused_names(names: Sequence[str], held: HeldSecrets) -> list[str]:
    """Those of ``names`` that are refused as an argument for holding a value of ``held``: what
    the interface warns the owner of, and what a refusal leaves out of the names it lists. It
    reads each name as :func:`check_arguments` does. It
    answers whether a text holds a value, so give it only values that a yes may tell of."""
    return [name for name in names if held and _holds_stored(_views(name), held)]


# ---- arguments


def _joins(arguments: Sequence[Sequence[tuple[str, bool]]]) -> list[str]:
    """The ways the pieces of ``arguments`` (each a list of texts, each with whether it is a
    number) are joined to find a value split over them."""
    every = []
    for inner in ("", " "):
        numbered = [inner.join(text for text, _ in items) for items in arguments]
        texts = [inner.join(text for text, number in items if not number) for items in arguments]
        for parts in (numbered, [text for text in texts if text]):
            for gap in ("", " "):
                every += [gap.join(parts), gap.join(reversed(parts))]
                every += [gap.join(pair) for pair in permutations(parts, 2)]
    return [text for text in dict.fromkeys(every) if text]


def _leaves(
    model: type[BaseModel], name: str, items: Sequence[object]
) -> Iterator[tuple[type[BaseModel], str, object]]:
    """Each value of the argument ``name``, with the model and the field it belongs to: an object
    of a list gives its fields."""
    for item in items:
        if isinstance(item, BaseModel):
            for field in type(item).model_fields:
                yield type(item), field, getattr(item, field)
        else:
            yield model, name, item


def _check_arguments(arguments: ToolInput, held: HeldSecrets, caller: _Caller) -> str | None:
    model = type(arguments)
    units: list[_Unit] = []
    joined: dict[str, list[tuple[str, bool]]] = {}
    values = chars = 0
    for name in model.model_fields:
        value = getattr(arguments, name)
        where = f"the argument {name}"
        items = value if isinstance(value, (list, tuple)) else (value,)
        for owner, field, item in _leaves(model, name, items):
            key = field if owner is model else f"{name}.{field}"
            values += 1
            if values > MAX_ARGUMENT_VALUES:
                return where
            if item is None or isinstance(item, bool):
                continue
            choice = isinstance(item, Enum)
            if isinstance(item, Enum):
                item = item.value
            if isinstance(item, (int, float)):
                text = repr(item)
                if not choice:
                    joined.setdefault(key, []).append((text, True))
            elif isinstance(item, str):
                kind = ArgKind.CHOICE if choice else kind_of(owner, field)
                if kind is None or clean_text(item) != item:
                    return where
                if name == "reason" and len(item) > MAX_REASON:
                    return where
                text = item
                if kind is not ArgKind.CHOICE:
                    joined.setdefault(key, []).append((text, False))
            else:
                return where
            chars += len(text)
            if chars > MAX_ARGUMENT_CHARS:
                return where
            units.append((where, text))
    units += [(_JOINED, text) for text in _joins(list(joined.values()))]
    return _search(units, held, caller)


# ---- the request


class _Body:
    """The strings and numbers of one part of a request, within the bounds."""

    def __init__(self) -> None:
        self.leaves: list[str] = []  # everything, keys too
        self.strings: list[str] = []  # keys and text values, in order
        self.texts: list[str] = []  # text values alone
        self.under: dict[str, list[str]] = {}  # text values by the key they stand under
        self.keys: set[str] = set()
        self.values = self.chars = 0

    def walk(
        self, value: object, depth: int = 0, *, key: str | None = None, is_key: bool = False
    ) -> bool:
        """Take ``value`` in; False where it is too big or of a type that cannot be read."""
        self.values += 1
        if self.values > MAX_REQUEST_VALUES or depth > _MAX_REQUEST_DEPTH:
            return False
        if value is None or isinstance(value, bool):
            return True
        if isinstance(value, str):
            self.chars += len(value)
            self.leaves.append(value)
            self.strings.append(value)
            if not is_key:
                self.texts.append(value)
                if key is not None:
                    self.under.setdefault(key, []).append(value)
        elif isinstance(value, (int, float)):
            text = repr(value)
            self.chars += len(text)
            self.leaves.append(text)
        elif isinstance(value, Mapping):
            for name, item in value.items():
                if not isinstance(name, str):
                    return False
                self.keys.add(name)
                if len(self.keys) > MAX_REQUEST_KEYS:
                    return False
                if not self.walk(name, depth + 1, is_key=True):
                    return False
                if not self.walk(item, depth + 1, key=name):
                    return False
        elif isinstance(value, (list, tuple)):
            return all(self.walk(item, depth + 1, key=key) for item in value)
        else:
            return False
        return self.chars <= MAX_REQUEST_CHARS

    def joins(self) -> list[str]:
        """The text values as a value split over them would read: all of them, and those under
        each key name."""
        groups = [self.texts, *self.under.values()]
        return list(dict.fromkeys(gap.join(group) for group in groups for gap in ("", " ")))


def _check_request(
    path: str, query: Mapping[str, object], body: object, held: HeldSecrets, caller: _Caller
) -> str | None:
    units: list[_Unit] = []
    splits: list[_Unit] = []
    for where, part in (
        ("the request path", path),
        ("the request query", query),
        ("the request body", body),
    ):
        read = _Body()
        if not read.walk(part):
            return where
        # One text for all the values, a line each: no search here goes across a line.
        units.append((where, "\n".join(read.leaves)))
        units.append((where, "".join(read.strings)))
        if part is path:
            continue
        joins = read.joins()
        splits.append((where, "\n".join(joins)))
        tail = path[-_ACROSS:]
        across = [tail + gap + text[:_ACROSS] for text in joins for gap in ("", " ")]
        splits.append((where, "\n".join(dict.fromkeys(across))))
    return _search(units + splits, held, caller)


# ---- the two checks


def _caller(authorization: str | None) -> _Caller:
    try:
        return _Caller(authorization)
    except Exception:  # noqa: BLE001 - refused like any other token that cannot be read
        return _Caller(None)


async def _in_thread(check: Callable[[], str | None], caller: _Caller) -> str | None:
    def guarded() -> str | None:
        try:
            return check()
        except Exception:  # noqa: BLE001 - whatever fails is a refusal; it may hold a value
            return CHECK_FAILED

    try:
        return await anyio.to_thread.run_sync(guarded, limiter=POOL)
    except Exception:  # noqa: BLE001 - a thread that cannot be started is a refusal too
        return CHECK_FAILED
    finally:
        caller.forms = ()


async def check_arguments(
    arguments: ToolInput, *, held: HeldSecrets, authorization: str | None
) -> None:
    """Refuse (:class:`GuardRefused`) arguments that may not be used in a change.

    ``held`` is what the call holds; ``authorization`` is the request's ``Authorization`` header,
    kept for this check alone. A caller whose token cannot be read is refused."""
    caller = _caller(authorization)
    del authorization  # so that no traceback of a refusal holds it
    refused = await _in_thread(lambda: _check_arguments(arguments, held, caller), caller)
    if refused is not None:
        raise GuardRefused(refused)


async def check_request(
    *,
    path: str,
    query: Mapping[str, object] | None,
    body: object,
    held: HeldSecrets,
    authorization: str | None,
) -> None:
    """Refuse (:class:`GuardRefused`) a write whose path, query or body may not be sent. Give it
    the request as it will be sent, but for the app's own credential, which the client adds.

    For an object read from the app and sent back with changes, give the changed keys alone: the
    write rule holds the rest to what the app itself returned.

    ``held`` and ``authorization`` are as for :func:`check_arguments`."""
    caller = _caller(authorization)
    del authorization
    refused = await _in_thread(
        lambda: _check_request(path, query or {}, body, held, caller), caller
    )
    if refused is not None:
        raise GuardRefused(refused)
