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
        self._utf8 = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._json = json.JSONDecoder()
        self._text = ""
        self._state = _State.START

    def feed(self, data: bytes) -> None:
        try:
            self._text += self._utf8.decode(data)
        except UnicodeDecodeError:
            raise NotAnArray("the answer is not UTF-8") from None
        self._read(final=False)

    def close(self) -> None:
        try:
            self._text += self._utf8.decode(b"", final=True)
        except UnicodeDecodeError:
            raise NotAnArray("the answer is not UTF-8") from None
        self._read(final=True)
        if self._state is not _State.DONE:
            raise NotAnArray("the answer ends before its array does")

    def _read(self, *, final: bool) -> None:
        text, at = self._text, 0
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
        if len(self._text) > self._max_element_chars:
            raise NotAnArray("an element of the answer is too long")

    def _element(self, text: str, at: int, *, final: bool) -> int | None:
        """Read the element at ``at``; return where it ends, or None if it may not be complete."""
        try:
            value, end = self._json.raw_decode(text, at)
        except json.JSONDecodeError:
            if final:
                raise NotAnArray("the answer is not a JSON array") from None
            return None
        # A number followed only by what could continue it may go on in the next bytes ("12" of
        # "123", "-1" of "-1.5", "1.5" of "1.5e3"): wait for them.
        number = isinstance(value, int | float) and not isinstance(value, bool)
        if not final and number and _NUMBER_TAIL.fullmatch(text, end):
            return None
        if end - at > self._max_element_chars:
            raise NotAnArray("an element of the answer is too long")
        self._on_element(value)
        self._state = _State.AFTER
        return end
