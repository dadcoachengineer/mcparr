"""A JSON array read as it arrives, one element at a time.

A service's whole library (Radarr's ``/api/v3/movie``, Sonarr's ``/api/v3/series``) is one JSON
array that grows by kilobytes per title, so on a large library it is tens of megabytes. Parsed
whole, its Python objects take several times that. :class:`ArrayReader` instead hands each element
to a callback as soon as it is complete, decoded by the standard library's C decoder, and keeps no
more than the element being read: the callback keeps what it needs and the rest is dropped.
"""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Callable
from enum import Enum, auto
from typing import Any, Final

MAX_ELEMENT_CHARS: Final = 1024 * 1024
"""The longest element read: a longer one ends the read, as a malformed answer would."""

_WHITESPACE: Final = frozenset(" \t\n\r")
_NUMBER_TAIL: Final = re.compile(r"[0-9.eE+-]*")


class NotAnArray(ValueError):
    """The answer is not one JSON array, or not valid UTF-8, or an element is too long."""


class _State(Enum):
    START = auto()  # before "["
    FIRST = auto()  # after "[": an element or "]"
    NEXT = auto()  # after ",": an element
    AFTER = auto()  # after an element: "," or "]"
    DONE = auto()  # after "]": only whitespace


class ArrayReader:
    """Feed it the bytes of a JSON array; it calls ``on_element`` with each element in order.

    ``feed`` takes the next bytes; ``close`` says there are no more, and raises if the array did not
    end. Any malformed input raises :class:`NotAnArray`; an exception from ``on_element`` passes
    through.
    """

    def __init__(
        self, on_element: Callable[[Any], None], *, max_element_chars: int = MAX_ELEMENT_CHARS
    ) -> None:
        self._on_element = on_element
        self._max_element_chars = max_element_chars
        # utf-8-sig: a byte order mark at the start is dropped, as json.loads drops it.
        self._utf8 = codecs.getincrementaldecoder("utf-8-sig")(errors="strict")
        self._json = json.JSONDecoder()
        self._state = _State.START
        # The unread text: ``_text``, then ``_pieces`` not yet joined to it; ``_buffered`` long.
        self._text = ""
        self._pieces: list[str] = []
        self._buffered = 0
        # An unfinished element is read again only once this much is buffered (twice what it was),
        # so an element that arrives in many small pieces costs time in proportion to its length.
        self._retry_at = 0

    def feed(self, data: bytes) -> None:
        self._take(data, final=False)
        if self._buffered >= self._retry_at or self._buffered > self._max_element_chars:
            self._read(final=False)

    def close(self) -> None:
        self._take(b"", final=True)
        self._read(final=True)
        if self._state is not _State.DONE:
            raise NotAnArray("the answer ends before its array does")

    def _take(self, data: bytes, *, final: bool) -> None:
        try:
            piece = self._utf8.decode(data, final)
        except UnicodeDecodeError:
            raise NotAnArray("the answer is not UTF-8") from None
        self._pieces.append(piece)
        self._buffered += len(piece)

    def _read(self, *, final: bool) -> None:
        text, at = self._text + "".join(self._pieces), 0
        self._pieces.clear()
        while True:
            while at < len(text) and text[at] in _WHITESPACE:
                at += 1
            if at == len(text):
                break
            char = text[at]
            if self._state is _State.START:
                if char != "[":
                    raise NotAnArray("the answer is not a JSON array")
                self._state, at = _State.FIRST, at + 1
            elif self._state is _State.AFTER or (self._state is _State.FIRST and char == "]"):
                if char == "]":
                    self._state = _State.DONE
                elif char == ",":
                    self._state = _State.NEXT
                else:
                    raise NotAnArray("the answer is not a JSON array")
                at += 1
            elif self._state is _State.DONE:
                raise NotAnArray("the answer goes on after its array")
            else:
                end = self._element(text, at, final=final)
                if end is None:
                    break
                at = end
        self._text = text[at:]
        self._buffered = len(self._text)
        if self._buffered > self._max_element_chars:
            raise NotAnArray("an element of the answer is too long")

    def _element(self, text: str, at: int, *, final: bool) -> int | None:
        """Read the element at ``at``; return where it ends, or None if it may not be complete."""
        try:
            value, end = self._json.raw_decode(text, at)
        except json.JSONDecodeError:
            if final:
                raise NotAnArray("the answer is not a JSON array") from None
            self._unfinished(len(text) - at)
            return None
        except (ValueError, RecursionError):
            # A number past Python's digit limit, or nesting past its recursion limit.
            raise NotAnArray("an element of the answer cannot be read") from None
        # A number followed only by what could continue it may go on in the next bytes ("12" of
        # "123", "-1" of "-1.5", "1.5" of "1.5e3"): wait for them.
        number = isinstance(value, int | float) and not isinstance(value, bool)
        if not final and number and _NUMBER_TAIL.fullmatch(text, end):
            self._unfinished(len(text) - at)
            return None
        self._retry_at = 0
        if end - at > self._max_element_chars:
            raise NotAnArray("an element of the answer is too long")
        self._on_element(value)
        self._state = _State.AFTER
        return end

    def _unfinished(self, length: int) -> None:
        """An element of ``length`` characters so far is not complete: wait for twice as much."""
        self._retry_at = 2 * length
