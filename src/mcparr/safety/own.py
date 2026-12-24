"""What MCParr names itself stays readable, though a held user name has the same text (#517).

An instance's name, an app's kind and a tool's name are MCParr's own: the kinds are public and the
instance's name is the operator's, which an assistant needs to name in its next call. NZBGet's
default login name is ``nzbget``, so hiding the user name hid MCParr's own words. A held user
name is left alone where it is one of those names, as a word of its own, outside every fence.

What stands outside the fences of a text is MCParr's own, not a list of fields: every text from a
service is fenced (``mcparr.safety.fence``), and the fence escapes ``<`` and ``>``, so a service's
text cannot close one and put its own words outside. A text with a fence not closed is fenced to
its end. This holds for a structured field too, whose string carries its fence. Nothing else is
let go: a held password, key or cookie (a value that is not held only as a user name), a user name
that is not one of the names, one inside a fence, one that overlaps another held value, and one
inside a longer word.
"""

from __future__ import annotations

import re
import weakref
from collections.abc import Collection
from typing import Final

from mcparr.safety.redact import HeldSecrets, _masked

__all__ = ["own_split", "scrub_keeping_own", "without_own_user_names"]

_FENCE: Final = re.compile(r"<<untrusted:.*?(?:<</>>|\Z)", re.DOTALL)
_TOKEN_CHAR: Final = re.compile(r"[A-Za-z0-9_.\-]")


class _Own:
    """The held user names that are also a name MCParr gives itself (a kind, an instance, a tool),
    and what is held besides: a held password, key or cookie is never in ``exempt``, for a value
    held as one is not a user name (see ``HeldSecrets.user_names``)."""

    def __init__(self, held: HeldSecrets, names: frozenset[str]) -> None:
        exempt = [v for v in held.user_names if v.casefold() in names]
        self.names = names
        self.exempt = HeldSecrets(exempt, watch=exempt, user_names=exempt)
        rest = [v for v in held.values if v not in exempt]
        self.rest = HeldSecrets(
            rest,
            watch=[v for v in held.watch if v not in exempt],
            user_names=[v for v in held.user_names if v not in exempt],
        )


_OWN_CACHE: Final[weakref.WeakKeyDictionary[HeldSecrets, dict[frozenset[str], _Own | None]]] = (
    weakref.WeakKeyDictionary()
)


def own_split(held: HeldSecrets, names: Collection[str]) -> _Own | None:
    """What a held user name that is one of MCParr's own ``names`` is left alone for (#517), or
    None where no held user name is one: the check is then as it was."""
    wanted = frozenset(n.casefold() for n in names if n)
    if not held.user_names or not any(v.casefold() in wanted for v in held.user_names):
        return None
    cache = _OWN_CACHE.setdefault(held, {})
    if wanted not in cache:
        cache[wanted] = _Own(held, wanted)
    return cache[wanted]


def _word_at(text: str, start: int, end: int) -> str:
    """The run of letters, digits, ``_``, ``.`` and ``-`` that ``text[start:end]`` is in."""
    left, right = start, end
    while left > 0 and _TOKEN_CHAR.match(text[left - 1]):
        left -= 1
    while right < len(text) and _TOKEN_CHAR.match(text[right]):
        right += 1
    return text[left:right]


def scrub_keeping_own(own: _Own, text: str, label: re.Match[str] | None = None) -> str:
    """``text`` with every held value hidden, as :meth:`HeldSecrets.scrub_outside` hides them,
    except a held user name that is one of MCParr's own names where it stands outside every fence
    of the text, as a word of its own (a name, a path piece, never a part of a longer word). What
    stands outside the fences is MCParr's own text: a service's text is fenced, and the fence
    escapes ``<`` so a service cannot close one. A value inside a fence, one that overlaps a held
    value of any other kind, and a value in a word that is not MCParr's own name are hidden."""
    fenced = [m.span() for m in _FENCE.finditer(text)]
    rest = own.rest._spans(text)
    spans = list(rest)
    kept = False
    for a, b in own.exempt._spans(text, note=False):
        if (
            any(a < y and x < b for x, y in fenced)
            or any(a < y and x < b for x, y in rest)
            or _word_at(text, a, b).strip(".-").casefold() not in own.names
        ):
            spans.append((a, b))
            kept = True
    if kept:
        own.exempt.note_values(own.exempt.values)
    if label is not None:
        start, end = label.span(1)
        spans = [s for s in spans if not (start <= s[0] and s[1] <= end)]
    return _masked(text, spans) if spans else text


def without_own_user_names(held: HeldSecrets, names: Collection[str]) -> HeldSecrets:
    """``held`` without the user names that are one of MCParr's own ``names``: for a text that
    MCParr writes whole and no service has a word in (a health message)."""
    own = own_split(held, names)
    return held if own is None else own.rest
