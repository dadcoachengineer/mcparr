"""How a link between two answers is measured.

A link joins two answers about the same thing (a title, a person, an app). For each thing both
answers show, the proof takes every id-like and name-like value of the two rows, and keeps the
values that tell this thing from every other thing in either answer. Then:

* ``id``: the two rows share such a value under an id-like key (``tmdb_id``, ``rating_key``...).
* ``name``: they share none of those but do share a name-like value (title, release, user...).
* ``none``: they share neither.

Timestamps, sizes, states and every other field never count: two apps do not stamp the same second,
and a size that happens to match is not a join MCParr offers.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

ID_KEY = re.compile(r"(^|_)(ids?|hash|key|guid|download|person)$")
NAME_KEYS = frozenset(
    {
        "title",
        "name",
        "release",
        "show",
        "user",
        "requester",
        "file",
        "file_name",
        "nice_name",
        "domain_names",
        "instance",
        "compose_service",
        "label",
        "indexer",
        "kind",
    }
)
FENCE = re.compile(r"<<untrusted:[^>]*>>|<</>>")
SCHEME = re.compile(r"^[a-z0-9]+://(.+)$")
MIN_LENGTH = 3


def normal(value: Any, *, as_id: bool) -> str | None:
    """A leaf as it is compared: unfenced, unescaped, case-folded, an ``imdb://x`` as ``x``."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        text = str(int(value)) if float(value).is_integer() else str(value)
    elif isinstance(value, str):
        text = html.unescape(FENCE.sub("", value)).strip().casefold()
    else:
        return None
    text = " ".join(text.split())
    if as_id:
        matched = SCHEME.match(text)
        text = matched.group(1) if matched else text
    return text if len(text) >= MIN_LENGTH else None


def leaves(row: Any, key: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(row, dict):
        for name, child in row.items():
            yield from leaves(child, name)
    elif isinstance(row, list):
        for child in row:
            yield from leaves(child, key)
    else:
        yield key, row


@dataclass(frozen=True)
class Marks:
    """The comparable values of one row: ``ids`` and ``names``, each as ``(key, value)``."""

    ids: frozenset[tuple[str, str]]
    names: frozenset[tuple[str, str]]


def marks(row: Any) -> Marks:
    ids: set[tuple[str, str]] = set()
    names: set[tuple[str, str]] = set()
    for key, value in leaves(row):
        if key == "external_ids" or ID_KEY.search(key):
            found = normal(value, as_id=True)
            if found is not None and not found.isalpha():
                ids.add((key, found))
        elif key in NAME_KEYS:
            found = normal(value, as_id=False)
            if found is not None:
                names.add((key, found))
    return Marks(frozenset(ids), frozenset(names))


def _same_name(left: str, right: str) -> bool:
    if left == right:
        return True
    short, long = sorted((left, right), key=len)
    return len(short) >= 8 and short in long


type Row = tuple[str, Any]  # the thing the row is about, as the world knows it, and the row


def verdicts(a_rows: list[Row], b_rows: list[Row]) -> dict[str, str]:
    """For each thing in both answers: ``id``, ``name`` or ``none``."""
    marked_a = [(subject, marks(row)) for subject, row in a_rows]
    marked_b = [(subject, marks(row)) for subject, row in b_rows]
    out: dict[str, str] = {}
    for subject in sorted({s for s, _ in marked_a} & {s for s, _ in marked_b}):
        mine_a = [m for s, m in marked_a if s == subject]
        mine_b = [m for s, m in marked_b if s == subject]
        others = [m for s, m in (*marked_a, *marked_b) if s != subject]
        other_ids = {v for m in others for _, v in m.ids}
        other_names = [v for m in others for _, v in m.names]
        shared_ids = {
            v
            for x in mine_a
            for y in mine_b
            for _, v in x.ids
            if v in {w for _, w in y.ids}
            if v not in other_ids
        }
        shared_names = {
            v
            for x in mine_a
            for y in mine_b
            for _, v in x.names
            for _, w in y.names
            if _same_name(v, w)
            for shared in [min(v, w, key=len)]
            if not any(_same_name(shared, o) for o in other_names)
        }
        out[subject] = "id" if shared_ids else "name" if shared_names else "none"
    return out


def single(rows: list[Row]) -> bool:
    """Whether the answer is about one thing only (it cannot tell things apart alone)."""
    return len({s for s, _ in rows}) < 2


Extract = Callable[..., list[Row]]
