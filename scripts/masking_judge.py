"""Judging one text for ``compare_masking.py``: what each function gave in the base and the new
code, and what that means (worse, hides more, still shows, fixed).

A character counts as hidden by an output only if it is hidden in every way the output can be laid
over the text, and as shown only if it is shown in every way: the oracle of
``tests/safety/test_masker_redactor.py`` (``lay_over``, ``token_places``) judges, not the masker's
own functions. A character the new output shows is worse when every place it can stand on is one
the base hides, and "maybe worse" when only some are (it does not set the exit code). A planted
secret counts as shown by an output that holds it, or, from 6 characters, half of it in a run.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

FUNCTIONS = ("redact", "text", "message", "masker")
_FENCED = re.compile(r"<<untrusted:[a-z0-9_.]*>>(.*)<</>>", re.DOTALL)
_ESCAPED = {"&amp;": "&", "&lt;": "<", "&gt;": ">"}


@dataclass
class Found:
    index: int  # the text's place in the list
    tags: tuple[tuple[str, str], ...]
    text: str
    function: str
    config: str
    base: str
    new: str


@dataclass
class Result:
    worse: list[Found] = field(default_factory=list)
    hides: list[Found] = field(default_factory=list)
    maybe: list[Found] = field(default_factory=list)
    unjudged: list[Found] = field(default_factory=list)  # a changed output nobody judged
    # index -> (a planted secret shows in the base, shows in the new code)
    outcomes: dict[int, tuple[bool, bool]] = field(default_factory=dict)
    still: list[Found] = field(default_factory=list)
    fixed: Counter[str] = field(default_factory=Counter)
    slower: list[tuple[str, float, float]] = field(default_factory=list)
    jobs: list[Any] = field(default_factory=list)
    errors: int = 0
    seconds: float = 0.0


def plainest(items: list[Found]) -> Found:
    """The shortest realistic text: not glued parts, and not an address before an address."""

    def key(item: Found) -> tuple[bool, int]:
        slots = {slot for slot, _ in item.tags}
        return bool(slots & {"glue", "address before @"}), len(item.text)

    return min(items, key=key)


def cut(label: str, value: str, tag: str = "", width: int = 100) -> str:
    """``label`` and ``value`` on one line of at most ``width`` columns, escaping what cannot be
    seen."""
    visible = "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in value)
    room = width - len(label) - len(tag)
    return label + (visible if len(visible) <= room else visible[: room - 1] + "…") + tag


def unfenced(output: str) -> str:
    inside = _FENCED.fullmatch(output)
    return re.sub("&(?:amp|lt|gt);", lambda m: _ESCAPED[m[0]], inside[1] if inside else output)


def shown(secret: str, output: str) -> bool:
    need = len(secret) if len(secret) < 6 else (len(secret) + 1) // 2
    return any(secret[i : i + need] in output for i in range(len(secret) - need + 1))


def judge(
    index: int,
    job: Any,
    outputs: dict[str, tuple[str | None, str | None]],
    result: Result,
    deadline: float,
) -> None:
    """Add what ``job`` (a ``Text``) shows to ``result``; the first function to show it is kept."""
    from safety.test_masker_redactor import lay_over, token_places

    from mcparr.safety.fence import clean_text

    layouts: dict[tuple[str, str], tuple[Any, Any, list[set[int]]] | None] = {}
    found: dict[str, Found] = {}
    # Every function removes invisible characters, so the text is read as the fence shows it.
    reference = clean_text(job.text)
    secrets = [clean_text(s) for s in job.secrets]
    base_any = new_any = False
    for function, (base, new) in outputs.items():
        if base is None or new is None:
            continue
        if function != "redact":
            base, new = unfenced(base), unfenced(new)
        in_base = {s for s in secrets if shown(s, base)}
        in_new = {s for s in secrets if shown(s, new)}
        base_any, new_any = base_any or bool(in_base), new_any or bool(in_new)
        result.fixed[function] += len(in_base - in_new)
        item = Found(index, job.tags, job.text, function, job.config, base, new)
        if in_new - in_base:
            found.setdefault("worse", item)
        elif in_new & in_base:
            found.setdefault("still", item)
        if base == new:
            continue
        if time.monotonic() > deadline:
            found.setdefault("unjudged", item)
            continue
        if (base, new) not in layouts:
            try:
                b, n = lay_over(reference, base), lay_over(reference, new)
                layouts[base, new] = (b, n, token_places(reference, new))
            except AssertionError:  # an output that cannot be laid over the text
                layouts[base, new] = None
        laid = layouts[base, new]
        if laid is None:
            found.setdefault("unjudged", item)
            continue
        (b_shows, b_hides), (n_shows, n_hides), places = laid
        spots = range(len(reference))
        if any(not b_shows[i] and n_shows[i] and not n_hides[i] for i in spots):
            found.setdefault("worse", item)
        else:
            # A character the new output shows stands somewhere; where the base hides every
            # place it can stand it is worse, and where it hides only some it is maybe worse.
            hidden = [{p for p in where if not b_shows[p]} for where in places]
            if any(h and h == where for h, where in zip(hidden, places, strict=True)):
                found.setdefault("worse", item)
            elif any(hidden):
                found.setdefault("maybe", item)
        if not secrets and any(b_shows[i] and not b_hides[i] and not n_shows[i] for i in spots):
            found.setdefault("hides", item)
    if base_any:
        result.outcomes[index] = (True, new_any)
    for section, item in found.items():
        getattr(result, section).append(item)
