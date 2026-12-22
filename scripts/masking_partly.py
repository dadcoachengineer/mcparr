"""The "partly fixed" section of ``compare_masking.py``: where the change fixed a text and left a
text that differs from it by one part, and what that part is.

For each part (the ending, the host, the "@"...) and each context of one or two other kinds
(``at "an at sign" + host "IPv6, bare"``), the texts that held a planted secret in the base are
counted by the kind of the part: a kind is fixed when most of its texts no longer show the secret,
and still shows when most still do. A line is a context where several kinds are fixed and some
still show: the fix reached the form it was written for and not its relatives. Known gaps are not
left out: a reader must see, say, a colon after an address that has a login before it.
"""

from __future__ import annotations

import textwrap
from dataclasses import dataclass
from itertools import combinations

from masking_judge import Found, Result, cut, plainest

Tag = tuple[str, str]
ABSENT = {"none", "nothing"}  # a kind that is the absence of a part is no context
NOT_PARTS = {"glue", "frame", "held"}  # how texts were put together, not what they are made of
MOST = 0.8
GLUED = {"glue", "address before @", "rows"}  # joined parts, or rows that vary many parts at once


@dataclass
class Place:
    amount: int  # texts fixed
    slot: str
    context: tuple[Tag, ...]
    fixed: list[str]
    still: list[str]


def _tags(tags: tuple[Tag, ...]) -> list[Tag]:
    return [t for t in tags if t[0] not in NOT_PARTS]


def partly_fixed(result: Result, limit: int | None) -> list[str]:
    """The section's lines, widest fix first; ``limit`` places, or all if None."""
    # Texts that differ in one part only: the same other kinds, one slot varied.
    groups: dict[tuple[str, tuple[Tag, ...]], list[tuple[str, bool]]] = {}
    touched: set[Tag] = set()  # kinds the change fixed in some text: the rest it did not reach
    for index, (_, shows_now) in result.outcomes.items():
        tags = _tags(result.jobs[index].tags)
        if any(slot in GLUED for slot, _ in result.jobs[index].tags):
            continue  # glued parts are not one text a program writes
        touched |= {t for t in tags if not shows_now}
        for slot, kind in tags:
            others = tuple(sorted(t for t in tags if t[0] != slot))
            groups.setdefault((slot, others), []).append((kind, shows_now))
    stats: dict[tuple[str, tuple[Tag, ...]], dict[str, list[int]]] = {}
    for (slot, others), members in groups.items():
        if len({shows for _, shows in members}) < 2:
            continue  # all fixed or none: the slot tells nothing
        present = [t for t in others if t[1] not in ABSENT]
        for size in (1, 2):
            for context in combinations(present, size):
                for kind, shows in members:
                    stats.setdefault((slot, context), {}).setdefault(kind, [0, 0])[shows] += 1
    found: list[Place] = []
    for (slot, context), kinds in stats.items():
        fixed = [k for k, (f, s) in kinds.items() if f >= MOST * (f + s)]
        still = [k for k, (f, s) in kinds.items() if s >= MOST * (f + s)]
        if len(fixed) >= 2 and still:
            amount = sum(kinds[k][0] for k in fixed)
            found.append(Place(amount, slot, context, sorted(fixed), sorted(still)))
    found.sort(key=lambda p: (-p.amount, len(p.context), p.slot))
    kept: list[Place] = []
    for place in found:
        # A line that already names these kinds for the same part says it: a broader context,
        # or another context that leaves the very same kinds showing.
        if not any(
            k.slot == place.slot
            and (set(k.context) <= set(place.context) or k.still == place.still)
            and set(place.still) <= set(k.still)
            for k in kept
        ):
            kept.append(place)
    from safety.shapes_build import known_gap

    still_texts: dict[int, Found] = {f.index: f for f in reversed(result.still)}
    out = [
        f"PARTLY FIXED: {len(kept)} places where the change fixed some forms of a part and not "
        "others",
        "  (* a form the change fixed in no text at all, perhaps an older gap. A part with fewer",
        '  than two forms fixed is not listed: read STILL SHOWS; "0 places" is not "all done".)',
    ]
    for place in kept[:limit]:
        where = " + ".join(f'{s} "{k}"' for s, k in place.context)
        head = (
            f"  {place.slot}, with {where}: fixed with {len(place.fixed)} kinds "
            f"({place.amount} texts), still shows with: "
            + ", ".join(
                f'"{k}"' + ("" if (place.slot, k) in touched else " *") for k in place.still
            )
        )
        out += textwrap.wrap(head, 100, subsequent_indent="      ")
        wanted = [
            f
            for f in still_texts.values()
            if all(t in f.tags for t in place.context) and (place.slot, place.still[0]) in f.tags
        ]
        # An example of a known gap would be read as that gap: prefer one that is not.
        wanted = [f for f in wanted if not known_gap(f.tags)] or wanted
        if wanted:
            item = plainest(wanted)
            held = "" if item.config == "none" else f", held {item.config}"
            out += [
                cut("      in  : ", item.text, f"  [{item.function}{held}]"),
                cut("      base: ", item.base),
                cut("      new : ", item.new),
            ]
    if limit is not None and len(kept) > limit:
        out.append(f"  ... {len(kept) - limit} more places (--all shows them)")
    return out
