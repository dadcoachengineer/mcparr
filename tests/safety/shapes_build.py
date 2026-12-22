"""The texts made of the list in ``shapes.py`` (#360).

Each text is made of parts, and each part is tagged with the kind of each piece it is made of
(``("host", "one word")``, ``("ending", "a colon")``), so the report can say which pieces explain a
failure. The texts are the same on every run and under every hash seed: no set is iterated, and
every random choice is made from :data:`SEED`.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass

from safety import shapes
from safety.shapes_parts import Part, Tag, parts

SEED = 360  # for the sample of longer lines
SAMPLE = 1_000  # how many longer lines of two or three parts
PER_KIND = 6  # how many of each kind of part make the pairs
MAX_LENGTH = 280  # a longer text would be cut by the fence


@dataclass(frozen=True)
class Text:
    """A text, the held set it runs with (a key of ``shapes.CONFIGS``), the secrets planted in it
    and the kind of each piece it is made of."""

    text: str
    config: str
    secrets: tuple[str, ...]
    tags: tuple[Tag, ...]


def _planted(text: str, config: str, secrets: tuple[str, ...]) -> tuple[str, ...]:
    """``secrets`` and each form of a value ``config`` holds that stands in ``text`` (a short
    one only as a whole word)."""
    more = []
    for value in shapes.CONFIGS[config]:
        for _, form in shapes.HELD_FORMS.get(value, [("", value)]):
            if len(form) >= 8:
                pattern = re.escape(form)
            else:
                pattern = rf"(?<![A-Za-z0-9]){re.escape(form)}(?![A-Za-z0-9])"
            if re.search(pattern, text):
                more.append(form)
    return tuple(dict.fromkeys([*secrets, *more]))


def _config(text: str) -> str:
    """The held set a text runs with besides none: the one that holds what the text holds."""
    present = [
        v for v, forms in shapes.HELD_FORMS.items() if any(form in text for _, form in forms)
    ]
    if not present:
        return "none"
    for name in ("password", "user", "host"):
        if all(value in shapes.CONFIGS[name] for value in present):
            return name
    return "several"


def _joined(chosen: list[Part], glues: list[tuple[str, str]]) -> tuple[str, tuple[Tag, ...]]:
    """The parts one after another with a glue between each, and their tags and the glues'."""
    text = chosen[0].text
    tags = list(chosen[0].tags)
    for part, (name, glue) in zip(chosen[1:], glues, strict=True):
        text += glue + part.text
        tags += [*part.tags, ("glue", name)]
    return text, tuple(dict.fromkeys(tags))


def texts() -> list[Text]:
    """The list's texts: each part alone, each part in each kind of frame, every pair of a few
    parts of each kind with two glues, and a seeded sample of longer lines of two or three parts."""
    everything = parts()
    by_kind: dict[str, list[Part]] = {}
    for part in everything:
        by_kind.setdefault(part.kind, []).append(part)
    core = [
        p for group in by_kind.values() for p in group[:: max(1, len(group) // PER_KIND)][:PER_KIND]
    ]
    made: dict[str, tuple[tuple[str, ...], tuple[Tag, ...]]] = {}

    def add(text: str, secrets: tuple[str, ...], tags: tuple[Tag, ...]) -> None:
        if len(text) <= MAX_LENGTH:
            made.setdefault(text, (secrets, tags))

    for part in everything:
        add(part.text, part.secrets, part.tags)
    for group, frames in shapes.FRAMES.items():
        for frame in frames:
            for part in core:
                add(frame.replace("{}", part.text), part.secrets, (*part.tags, ("frame", group)))
    for first in core:
        for second in core:
            for glue in shapes.GLUES[:2]:
                text, tags = _joined([first, second], [glue])
                add(text, (*first.secrets, *second.secrets), tags)
    rng = random.Random(SEED)  # noqa: S311 - a seeded sample, not a secret
    framed = [(g, f) for g, fs in shapes.FRAMES.items() for f in fs]
    for _ in range(SAMPLE):
        chosen = [rng.choice(everything) for _ in range(rng.choice([2, 3]))]
        text, tags = _joined(chosen, [rng.choice(shapes.GLUES) for _ in chosen[1:]])
        if rng.random() < 0.5:
            group, frame = rng.choice(framed)
            text, tags = frame.replace("{}", text), (*tags, ("frame", group))
        add(text, tuple(s for p in chosen for s in p.secrets), tags)
    result = []
    for text, (secrets, tags) in made.items():
        extra = ["short host"] if re.search(r"(?<![A-Za-z0-9])nas(?![A-Za-z0-9])", text) else []
        for config in dict.fromkeys(["none", _config(text), *extra]):
            held = (("held", config),) if config != "none" else ()
            result.append(Text(text, config, _planted(text, config, secrets), (*tags, *held)))
    return result


def hostile() -> dict[str, str]:
    """The texts of ``shapes.HOSTILE``."""
    return {name: part * count for name, (part, count) in shapes.HOSTILE.items()}


def known_gap(tags: tuple[Tag, ...]) -> tuple[str, str] | None:
    """(issue, what it is) when ``tags`` have every tag of one alternative of a known gap (a kind
    of None in the gap means the text has no part of that slot)."""
    held, slots = set(tags), {slot for slot, _ in tags}

    def has(slot: str, kind: str | None) -> bool:
        return slot not in slots if kind is None else (slot, kind) in held

    for issue, what, alternatives in shapes.KNOWN_GAPS:
        if any(all(has(slot, kind) for slot, kind in alt.items()) for alt in alternatives):
            return issue, what
    return None
