"""The report of ``compare_masking.py``: each section lists the causes, not the texts.

Each text is made of parts and each part has a kind (``host "one word"``, ``ending "a colon"``).
For the texts that fail, the report finds the one or two kinds that explain them: a kind (or a pair)
is a cause when most of the texts that have it fail (all, if the line says "all"). A cause covers
its texts, the next one covers what is left, widest first, so a reader sees each distinct cause once
with its shortest text. Known gaps (see ``shapes.KNOWN_GAPS``) go last in "still shows".
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from itertools import combinations

from masking_judge import FUNCTIONS, Found, Result

LINES = 25  # causes shown for each section, unless --all
WIDTH = 100
TITLES = {
    "worse": "WORSE (the base hides it, the new code shows it)",
    "slower": "SLOWER (a hostile text of 1 MB takes over twice the base's time)",
    "still": "STILL SHOWS (a planted secret shows in both), by what the texts share",
    "hides": "HIDES MORE (ordinary text the base shows, the new code hides)",
}
Tag = tuple[str, str]


@dataclass
class Cause:
    tags: tuple[Tag, ...]
    failing: int
    texts: int
    example: Found
    covers: int = 0  # the failing texts it explains, a bit each


def _name(tags: tuple[Tag, ...]) -> str:
    if not tags:
        return "no one kind explains these"
    return " + ".join(f'{slot} "{kind}"' for slot, kind in tags)


def causes(
    found: list[Found], eligible: list[int], tags_of: Callable[[int], tuple[Tag, ...]]
) -> list[Cause]:
    """The causes of ``found``, widest first. ``eligible`` are the texts that could have failed."""
    having: dict[Tag, int] = {}  # tag -> the texts (a bit each) that have it
    for i in eligible:
        for tag in tags_of(i):
            having[tag] = having.get(tag, 0) | 1 << i
    failing = 0
    by_index = {f.index: f for f in found}
    for i in by_index:
        failing |= 1 << i
    candidates: dict[tuple[Tag, ...], int] = {}
    for i in by_index:
        tags = sorted(set(tags_of(i)))
        for combo in [*combinations(tags, 1), *combinations(tags, 2)]:
            if combo not in candidates:
                mask = having[combo[0]]
                for tag in combo[1:]:
                    mask &= having[tag]
                candidates[combo] = mask
    result: list[Cause] = []
    left = failing
    for least in (0.7, 0.5):  # widest first among kinds that most of whose texts fail
        while left:
            best = None
            for combo, mask in candidates.items():
                fails = mask & failing
                gain = (fails & left).bit_count()
                if gain and fails.bit_count() >= least * mask.bit_count():
                    key = (gain, -len(combo), fails.bit_count() / mask.bit_count())
                    if best is None or key > best[0]:
                        best = (key, combo, mask)
            if best is None:
                break
            _, combo, mask = best
            fails = mask & failing
            shortest = min(
                (by_index[i] for i in by_index if fails >> i & 1 and left >> i & 1),
                key=lambda f: len(f.text),
            )
            result.append(Cause(combo, fails.bit_count(), mask.bit_count(), shortest, fails & left))
            left &= ~fails
    if left:  # no one kind explains these
        rest = [by_index[i] for i in by_index if left >> i & 1]
        result.append(Cause((), len(rest), len(rest), min(rest, key=lambda f: len(f.text)), left))
    return result


def _cut(label: str, value: str, tag: str = "") -> str:
    """``label`` and ``value`` on one line of at most 100 columns, escaping what cannot be seen."""
    visible = "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in value)
    room = WIDTH - len(label) - len(tag)
    return label + (visible if len(visible) <= room else visible[: room - 1] + "…") + tag


def _lines(name: str, cause: Cause, issue: str = "") -> list[str]:
    count = "all" if cause.failing == cause.texts else f"{cause.failing} of"
    label = f"known gap {issue}: {name}" if issue else name
    item = cause.example
    held = "" if item.config == "none" else f", held {item.config}"
    return [
        _cut(f"  {label}: {count} {cause.texts} texts", ""),
        _cut("      in  : ", item.text, f"  [{item.function}{held}]"),
        _cut("      base: ", item.base),
        _cut("      new : ", item.new),
    ]


def _section(
    name: str, found: list[Found], eligible: list[int], result: Result, show_all: bool
) -> list[str]:
    from safety.shapes_build import known_gap

    def tags_of(i: int) -> tuple[Tag, ...]:
        tags: tuple[Tag, ...] = result.jobs[i].tags
        return tags

    known: dict[tuple[str, str], list[Found]] = {}
    if name == "still":
        for item in found:
            gap = known_gap(item.tags)
            if gap:
                known.setdefault(gap, []).append(item)
        found = [f for f in found if not known_gap(f.tags)]
        eligible = [i for i in eligible if not known_gap(tags_of(i))]
    shown = causes(found, eligible, tags_of) if found else []
    lines = [
        f"{TITLES[name]}: {len(found) + sum(map(len, known.values()))} texts, "
        f"{len(shown) + len(known)} causes"
    ]
    for cause in shown[: None if show_all else LINES]:
        lines += _lines(_name(cause.tags), cause)
    if len(shown) > LINES and not show_all:
        left = shown[LINES:]
        lines.append(
            f"  ... {len(left)} more causes, {sum(c.failing for c in left)} texts"
            " (--all shows them)"
        )
    every = eligible_all(result, name)
    for (issue, what), items in known.items():
        total = sum(1 for i in every if known_gap(tags_of(i)) == (issue, what))
        cause = Cause((), len(items), total, min(items, key=lambda f: len(f.text)))
        lines += _lines(what, cause, issue)
    return lines


def eligible_all(result: Result, name: str) -> list[int]:
    """The texts that could fail in a section: worse, any; still shows, one with a planted secret;
    hides more, one with none."""
    return [
        i
        for i, job in enumerate(result.jobs)
        if name == "worse" or bool(job.secrets) == (name == "still")
    ]


def report(result: Result, base: str, new: str, show_all: bool = False) -> str:
    """The report: the worst news first; each section lists causes, widest first."""
    lines = [
        f"compare_masking: base {base}, new {new}, {len(result.jobs)} texts, {result.seconds:.0f} s"
    ]
    for name in ("worse", "slower", "still", "hides"):
        if name == "slower":
            if result.slower:
                lines.append(TITLES[name])
                lines += [f"  {n}: {b:.2f} s -> {t:.2f} s" for n, b, t in result.slower]
            continue
        found: list[Found] = getattr(result, name)
        if found:
            lines += _section(name, found, eligible_all(result, name), result, show_all)
    fixed = ", ".join(f"{f} {result.fixed[f]}" for f in FUNCTIONS if result.fixed[f])
    total = sum(result.fixed.values())
    lines.append(f"FIXED: {total} planted secrets no longer show ({fixed or 'none'})")
    extra = f"; {result.errors} calls raised" if result.errors else ""
    extra += (
        f"; {result.unjudged} outputs could not be laid over their text" if result.unjudged else ""
    )
    lines.append(
        f"SUMMARY: worse {len(result.worse)} | slower {len(result.slower)} | still shows "
        f"{len(result.still)} | hides more {len(result.hides)} | fixed {total}{extra}"
        f" -> {'FAIL' if result.worse else 'ok'}"
    )
    return "\n".join(lines)
