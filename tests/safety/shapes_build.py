"""The texts made of the list in ``shapes.py`` (#360).

Each text is made of parts, and each part is tagged with the kind of each piece it is made of
(``("host", "one word")``, ``("ending", "a colon")``), so the report can say which pieces explain a
failure. The texts are the same on every run and under every hash seed: no set is iterated, and
every random choice is made from :data:`SEED`.
"""

from __future__ import annotations

import random
import re
from collections.abc import Sequence
from dataclasses import dataclass

from safety import shapes, shapes_keys

SEED = 360  # for the sample of longer lines
SAMPLE = 1_000  # how many longer lines of two or three parts
PER_KIND = 6  # how many of each kind of part make the pairs
MAX_LENGTH = 280  # a longer text would be cut by the fence

Tag = tuple[str, str]
Item = tuple[str, ...]  # a row of the list: its kind first


@dataclass(frozen=True)
class Part:
    text: str
    secrets: tuple[str, ...]
    kind: str  # for choosing a few of each kind to pair
    tags: tuple[Tag, ...]


@dataclass(frozen=True)
class Text:
    """A text, the held set it runs with (a key of ``shapes.CONFIGS``), the secrets planted in it
    and the kind of each piece it is made of."""

    text: str
    config: str
    secrets: tuple[str, ...]
    tags: tuple[Tag, ...]


def pairwise(slots: Sequence[Sequence[Item]]) -> list[list[Item]]:
    """Rows that between them hold every pair of values from two different slots (greedy)."""

    def pair(i: int, a: int, j: int, b: int) -> tuple[int, int, int, int]:
        return (i, a, j, b) if i < j else (j, b, i, a)

    todo = {
        (i, a, j, b): None
        for i in range(len(slots))
        for j in range(i + 1, len(slots))
        for a in range(len(slots[i]))
        for b in range(len(slots[j]))
    }
    rows: list[list[Item]] = []
    while todo:
        i, a, j, b = next(iter(todo))
        pick = {i: a, j: b}
        for k in range(len(slots)):
            if k not in pick:
                gains = [
                    sum(pair(k, v, m, pick[m]) in todo for m in pick) for v in range(len(slots[k]))
                ]
                pick[k] = gains.index(max(gains))
        for p in pick:
            for q in pick:
                if p < q:
                    todo.pop((p, pick[p], q, pick[q]), None)
        rows.append([slots[k][pick[k]] for k in range(len(slots))])
    return rows


def _user_information() -> list[Part]:
    """``key scheme login:password@host ending``, in every pair of kinds."""
    slots: list[Sequence[Item]] = [
        shapes.KEYS_BEFORE,
        shapes.SCHEMES,
        shapes.LOGINS,
        shapes.PASSWORDS,
        shapes.AT,
        shapes.HOSTS,
        shapes.AFTER,
    ]
    found = []
    for key, scheme, login, password, at, host, after in pairwise(slots):
        secrets = [
            password[1],
            *([login[1]] if "@" in login[1] else []),
            *([host[2]] if host[2] else []),
        ]
        text = f"{key[1]}{scheme[1]}{login[1]}:{password[1]}{at[1]}{host[1]}{after[1]}"
        tags = (
            ("key before", key[0]),
            ("scheme", scheme[0]),
            ("login", login[0]),
            ("password", password[0]),
            ("at", at[0]),
            ("host", host[0]),
            ("ending", after[0]),
        )
        found.append(Part(text, tuple(secrets), "user information", tags))
    return found


def _addresses() -> list[Part]:
    """An address or a host alone, and one address, a "@", another address (a user and a host,
    or a run of two)."""
    found = []
    for kind, written, planted in shapes.HOSTS:
        for ending in shapes.AFTER:
            tags: tuple[Tag, ...] = (("host", kind), ("ending", ending[0]))
            found.append(Part(written + ending[1], (planted,) if planted else (), "address", tags))
    addresses = [h for h in shapes.HOSTS if h[2]]
    for left, at, right, after in pairwise([addresses, shapes.AT, addresses, shapes.AFTER]):
        text = f"{left[1]}{at[1]}{right[1]}{after[1]}"
        tags2: tuple[Tag, ...] = (
            ("address before @", left[0]),
            ("at", at[0]),
            ("host", right[0]),
            ("ending", after[0]),
        )
        found.append(Part(text, (left[2], right[2]), "address and address", tags2))
    return found


def parts() -> list[Part]:
    """Every part: user information in all its shapes, keyed and bare secrets, addresses, emails,
    held values and lookalikes."""
    found = _user_information() + _addresses()
    for kind, text in [*shapes.NOT_ADDRESSES, *shapes_keys.LOOKALIKES]:
        found.append(Part(text, (), "lookalike", (("lookalike", kind),)))
    for kind, email in shapes.EMAILS:
        found.append(Part(email, (email,), "email", (("email", kind),)))
    for key, prefix in shapes_keys.PREFIXES:
        for kind, value in shapes_keys.VALUES:
            tags = (("key", key), ("value", kind))
            found.append(Part(prefix + value, (value,), "key and value", tags))
    for kind, token in shapes_keys.BARE_TOKENS:
        found.append(Part(token, (token,), "token", (("bare token", kind),)))
    for forms in shapes.HELD_FORMS.values():
        found += [Part(text, (), "held value", (("held value", kind),)) for kind, text in forms]
    return found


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
        for config in dict.fromkeys(["none", _config(text)]):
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
