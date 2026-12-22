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

from masking_judge import FUNCTIONS, Found, Result, cut, plainest
from masking_partly import ABSENT, partly_fixed

LINES = 25  # causes shown for each section, unless --all
WORSE_LINES = 80  # for "worse", which no cause may hide behind a cap
TITLES = {
    "worse": "WORSE (the base hides it, the new code shows it)",
    "slower": "SLOWER (a hostile text of 1 MB takes over twice the base's time)",
    "still": "STILL SHOWS (a planted secret shows in both), by what the texts share",
    "maybe": (
        'MAYBE WORSE (the output reads two ways; most are a ":" that could be either of two)'
    ),
    "unjudged": "NOT JUDGED (the output changed and could not be laid over the text)",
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
    # The share of texts that fail is read over the texts of one part alone: a glue or a frame
    # brings in other parts, and their kinds blur it.
    alone = 0
    for i in eligible:
        if not any(slot in ("glue", "frame") for slot, _ in tags_of(i)):
            alone |= 1 << i
    failing = 0
    by_index = {f.index: f for f in found}
    for i in by_index:
        failing |= 1 << i

    def candidates(sizes: tuple[int, ...], left: int) -> dict[tuple[Tag, ...], int]:
        """The sets of kinds of the texts still left, each with the texts that have them all."""
        found_combos: dict[tuple[Tag, ...], int] = {}
        for i in by_index:
            if not left >> i & 1:
                continue
            tags = sorted(t for t in set(tags_of(i)) if t[0] != "rows")  # not a part of a text
            for combo in [c for n in sizes for c in combinations(tags, n)]:
                # A cause named only by an absence (no scheme, nothing between) hides the real one.
                if combo not in found_combos and any(kind not in ABSENT for _, kind in combo):
                    mask = having[combo[0]]
                    for tag in combo[1:]:
                        mask &= having[tag]
                    found_combos[combo] = mask
        return found_combos

    result: list[Cause] = []
    left = failing
    # Widest first among the kinds, then pairs, that most of whose texts fail; three kinds
    # (a login, an "@" and a family of hosts) only for what no one or two kinds explain.
    for sizes, least in (((1, 2), 0.7), ((1, 2), 0.5), ((1, 2), 0.35), ((3,), 0.7), ((3,), 0.3)):
        options = candidates(sizes, left)
        while left:
            best = None
            for combo, mask in options.items():
                fails = mask & failing
                gain = (fails & left).bit_count()
                share = (mask & alone & failing).bit_count() / max(1, (mask & alone).bit_count())
                if gain and share >= least:
                    key = (gain, -len(combo), share)
                    if best is None or key > best[0]:
                        best = (key, combo, mask)
            if best is None:
                break
            _, combo, mask = best
            fails = mask & failing
            shortest = plainest([by_index[i] for i in by_index if fails >> i & 1 and left >> i & 1])
            result.append(Cause(combo, fails.bit_count(), mask.bit_count(), shortest, fails & left))
            left &= ~fails
    if left:  # no one kind explains these
        rest = [by_index[i] for i in by_index if left >> i & 1]
        result.append(Cause((), len(rest), len(rest), plainest(rest), left))
    return result


def _lines(name: str, cause: Cause, issue: str = "") -> list[str]:
    count = "all" if cause.failing == cause.texts else f"{cause.failing} of"
    label = f"known gap {issue}: {name}" if issue else name
    item = cause.example
    held = "" if item.config == "none" else f", held {item.config}"
    return [
        cut(f"  {label}: {count} {cause.texts} texts", ""),
        cut("      in  : ", item.text, f"  [{item.function}{held}]"),
        cut("      base: ", item.base),
        cut("      new : ", item.new),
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
    cap = WORSE_LINES if name == "worse" else LINES
    for cause in shown[: None if show_all else cap]:
        lines += _lines(_name(cause.tags), cause)
    if len(shown) > cap and not show_all:
        left = shown[cap:]
        lines.append(
            f"  ... {len(left)} more causes, {sum(c.covers.bit_count() for c in left)} texts"
            " (--all shows them)"
        )
    every = eligible_all(result, name)
    for (issue, what), items in known.items():
        total = sum(1 for i in every if known_gap(tags_of(i)) == (issue, what))
        cause = Cause((), len(items), total, plainest(items))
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


def _examples(found: list[Found], title: str, count: int = 3) -> list[str]:
    """``title`` with the number of texts, then the shortest realistic ones."""
    lines = [f"{title}: {len(found)} texts"]
    for item in sorted({f.text: f for f in found}.values(), key=lambda f: len(f.text))[:count]:
        lines += [
            cut("      in  : ", item.text, f"  [{item.function}]"),
            cut("      base: ", item.base),
            cut("      new : ", item.new),
        ]
    return lines


def exit_code(result: Result) -> int:
    """1 if anything is worse, else 2 if a changed output was not judged, else 0."""
    return 1 if result.worse else 2 if result.unjudged else 0


def report(result: Result, base: str, new: str, show_all: bool = False) -> str:
    """The report: partly fixed first, then the worst news; causes widest first."""
    lines = [
        f"compare_masking: base {base}, new {new}, {len(result.jobs)} texts, {result.seconds:.0f} s"
    ]
    if result.outcomes:
        lines += partly_fixed(result, None if show_all else LINES)
    for name in ("worse", "maybe", "unjudged", "slower", "still", "hides"):
        if name == "slower":
            if result.slower:
                lines.append(TITLES[name])
                lines += [f"  {n}: {b:.2f} s -> {t:.2f} s" for n, b, t in result.slower]
            continue
        found: list[Found] = getattr(result, name)
        if found and name in ("maybe", "unjudged"):
            lines += _examples(found, TITLES[name])
        elif found:
            lines += _section(name, found, eligible_all(result, name), result, show_all)
    fixed = ", ".join(f"{f} {result.fixed[f]}" for f in FUNCTIONS if result.fixed[f])
    total = sum(result.fixed.values())
    lines.append(f"FIXED: {total} planted secrets no longer show ({fixed or 'none'})")
    extra = f"; {result.errors} calls raised" if result.errors else ""
    verdict = {0: "ok", 1: "FAIL", 2: "NOT JUDGED"}[exit_code(result)]
    lines.append(
        f"SUMMARY: worse {len(result.worse)} | maybe worse {len(result.maybe)} | slower "
        f"{len(result.slower)} | still shows {len(result.still)} | hides more "
        f"{len(result.hides)} | not judged {len(result.unjudged)} | fixed {total}{extra}"
    )
    lines.append(f"VERDICT: {verdict}")
    return "\n".join(lines)
