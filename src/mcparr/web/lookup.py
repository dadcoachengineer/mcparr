"""The Lookup page's data (#333, 4h): what a numbered marker stands for.

An assistant writes "``[REDACTED-IP-1]`` refuses connections"; a person logged in to the web
interface asks here which machine that is. The assistant never gets the value.

What the page reads is the server process's table of numbers (:class:`mcparr.safety.markers.Table`):
in memory only, so its values are in no file, no database, no log, no export, no Activity row and no
tool's result, and a restart empties it. Only the highest number of each kind is stored, so a
number from before the restart is answered as no longer known, and the numbers go on from there.
The table keeps at most ``TABLE_CAP`` values of a kind, each of
at most ``MAX_KEY`` characters. This module only reads it, and never writes a value anywhere: not
into a log line, not into an error (a refusal says what was wrong with the question, never what
was asked).

A credential is never shown. The table never stores one, drops an entry at each reload when its
value has become one, and is asked again here: a value that equals a credential MCParr holds now,
or holds one, is forgotten and answered as a number the server no longer has.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

from mcparr.safety.fence import strip_invisible
from mcparr.safety.markers import (
    KINDS,
    MAX_KEY,
    MAX_NUMBER,
    TABLE_CAP,
    Entry,
    Table,
    _decoded,
    _fold,
    normalize,
)
from mcparr.safety.masker import CREDENTIAL_ANYWHERE_FROM

# What a question may be: a sentence pasted from a chat, not a document.
MAX_TEXT: Final = 32_000
# How many different markers one question looks up.
MAX_MARKERS: Final = 20
# The largest number read: a marker of this size could not come from a call (it is at most
# 4,096 per kind per process lifetime, but a restart-free server may count past that).
MAX_DIGITS: Final = len(str(MAX_NUMBER))

LABELS: Final = {
    "IP": "IP address",
    "HOST": "Host name",
    "EMAIL": "Email address",
    "USER": "User name",
    "TRACKER": "Tracker name",
    "NAME": "Person's name",
    "DEVICE": "Device name",
}

_DASHES = dict.fromkeys(
    [*range(0x2010, 0x2016), 0x2212, 0xFE58, 0xFE63, 0xFF0D, 0x00AD, 0x2043], ord("-")
)
_KIND_WORDS: Final = "|".join(KINDS)
_NUMBER: Final = rf"([1-9][0-9]{{0,{MAX_DIGITS - 1}}})"
# The one form MCParr writes, which is the only one counted in a sentence: a stranger can write
# anything else, and the Finisher makes a stranger's marker read as text (``(REDACTED-IP-1)``).
_STRICT: Final = re.compile(rf"\[REDACTED-({_KIND_WORDS})-{_NUMBER}\]")
# Forms a person types or pastes, counted only where the whole question is markers: brackets or
# not, any case, a dash, space or underscore, or only a kind and a number (``ip 3``). White space
# is one space when this runs, so no part of it can take long.
_LOOSE: Final = re.compile(
    rf"(?i)(?<![A-Za-z0-9])\[? ?(?:REDACTED ?[-_ ] ?)?({_KIND_WORDS}) ?[-_ #]? ?"
    rf"([0-9]{{1,{MAX_DIGITS}}})(?![0-9]) ?\]?"
)
# What an assistant never sees, or sees without a number.
_SENTINEL_IN_TEXT: Final = re.compile(rf"(?i)REDACTED ?- ?(?:{_KIND_WORDS}) ?~")
_PLAIN_IN_TEXT: Final = re.compile(r"(?i)\[? ?REDACTED(?: ?- ?[A-Za-z]{1,12})? ?\]")
_SEPARATORS: Final = " ,;"


@dataclass(frozen=True, slots=True)
class Parsed:
    """What a question holds: the markers (in the order they stand, each once), how many more
    there were than are looked up, whether it holds plain or internal markers, and whether a
    sentence holds a form that is not MCParr's own (``foreign``): it is not looked up."""

    markers: tuple[tuple[str, int], ...]
    more: int
    plain: bool
    internal: bool
    foreign: bool


def read(text: str) -> Parsed:
    """The markers in ``text``. In a sentence only the exact form counts, ``[REDACTED-KIND-n]``
    with the digits MCParr writes: the same text with brackets left off, parentheses, another
    case or leading zeros is not one of MCParr's own and may be someone else's (a torrent's name),
    and the page says so. Where the whole question is markers, as a person types or pastes them,
    the looser forms count too: ``[redacted-ip-3]``, ``IP-3``, ``ip 3``, look-alike dashes and
    brackets, invisible characters, and two or more short ones (``IP-1 IP-2``)."""
    view = " ".join(unicodedata.normalize("NFKC", strip_invisible(text)).translate(_DASHES).split())
    loose = list(_LOOSE.finditer(view))
    whole = bool(loose) and _LOOSE.sub(" ", view).strip(_SEPARATORS + " ") == ""
    found: dict[tuple[str, int], None] = {}
    if whole:
        # A number never starts with a zero where MCParr writes it: such a form is not looked up.
        for match in loose:
            if match.group(2)[0] != "0":
                found[(match.group(1).upper(), int(match.group(2)))] = None
        foreign = any(match.group(2)[0] == "0" for match in loose)
    else:
        strict = list(_STRICT.finditer(text))
        for match in strict:
            found[(match.group(1), int(match.group(2)))] = None
        foreign = len(loose) > len(strict)
    many = list(found)
    return Parsed(
        markers=tuple(many[:MAX_MARKERS]),
        more=max(0, len(many) - MAX_MARKERS),
        plain=_PLAIN_IN_TEXT.search(view) is not None and not many,
        internal=_SENTINEL_IN_TEXT.search(view) is not None,
        foreign=foreign,
    )


def mixed_script(kind: str, value: str) -> bool:
    """Whether a value holds letters of another script next to Latin ones, or, for a host name or
    an email address, any letter that is not Latin: such letters can look like Latin ones."""
    scripts = set()
    for char in value:
        if char.isalpha():
            try:
                scripts.add(unicodedata.name(char).split()[0])
            except ValueError:
                scripts.add("UNKNOWN")
    return len(scripts) > 1 or (kind in ("HOST", "EMAIL") and bool(scripts - {"LATIN"}))


def holds_credential(kind: str, key: str, credentials: Collection[str]) -> bool:
    """Whether the value ``key`` equals one of ``credentials``, in any spelling the table would
    have normalized to it, or holds one the masker would have found in it: a credential of 4 or
    more characters anywhere, a shorter one as a whole word."""
    for credential in credentials:
        if not credential:
            continue
        if normalize(kind, _decoded(credential)) == key:
            return True
        folded = _fold(credential)
        if not folded:
            continue
        if len(folded) >= CREDENTIAL_ANYWHERE_FROM:
            if folded in key:
                return True
        elif re.search(rf"(?<!\w){re.escape(folded)}(?!\w)", key):
            return True
    return False


def _entry_view(entry: Entry) -> dict[str, Any]:
    return {
        "value": entry.written,
        "services": sorted(entry.services),
        "given_at": entry.given,
        "given_by": entry.given_by,
        "last_seen": entry.seen,
        "last_seen_by": entry.seen_by,
    }


def answer(table: Table, kind: str, number: int, credentials: Collection[str]) -> dict[str, Any]:
    """One marker's answer. ``status`` is ``found``, ``gone`` (the number was given by this server
    and is not there any more: pushed out, or forgotten because its value is a credential now) or
    ``never`` (this server has not given it). A value that is, or holds, a credential MCParr holds
    now is forgotten here and then and answered as ``gone``, with nothing more said of it."""
    marker = f"[REDACTED-{kind}-{number}]"
    base: dict[str, Any] = {
        "marker": marker,
        "kind": kind,
        "kind_label": LABELS[kind],
        "number": number,
    }
    entry = table.find(kind, number)
    if entry is not None and holds_credential(kind, entry.value, credentials):
        table.forget(kind, number)
        entry = None
    if entry is not None:
        return {
            **base,
            "status": "found",
            **_entry_view(entry),
            "mixed_script": mixed_script(kind, entry.written),
        }
    if 0 < number <= table.base[kind]:
        # Given before this table began (before the server started, or before a reload that built
        # a new table): its value is not known, and the number is never given again.
        return {**base, "status": "before"}
    return {**base, "status": "gone" if 0 < number <= table.counter(kind) else "never"}


def lookup_view(text: str, table: Table | None, credentials: Collection[str]) -> dict[str, Any]:
    """The reply to a question: one answer for each marker it holds, and what else it held."""
    parsed = read(text)
    results = (
        [answer(table, kind, number, credentials) for kind, number in parsed.markers]
        if table is not None
        else []
    )
    return {
        **page_view(table),
        "results": results,
        "more": parsed.more,
        "plain": parsed.plain,
        "internal": parsed.internal,
        "foreign": parsed.foreign,
        "asked": len(parsed.markers),
    }


def page_view(table: Table | None) -> dict[str, Any]:
    """What the page says about the numbers themselves: since when, how many, and the limits."""
    return {
        "available": table is not None,
        "started_at": table.started if table is not None else None,
        "counts": table.sizes() if table is not None else {},
        "given": {kind: table.counter(kind) for kind in KINDS} if table is not None else {},
        "before": dict(table.base) if table is not None else {},
        "kept": table.kept if table is not None else True,
        "limits": {
            "per_kind": TABLE_CAP,
            "length": MAX_KEY,
            "markers": MAX_MARKERS,
            "text": MAX_TEXT,
        },
        "kinds": dict(LABELS),
    }


def check(raw: Mapping[str, Any]) -> str | None:
    """The question's text, or None where it is not a string within the limit."""
    text = raw.get("text")
    return text if isinstance(text, str) and len(text) <= MAX_TEXT else None
