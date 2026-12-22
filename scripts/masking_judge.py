"""Judging one text for ``compare_masking.py``: what each function gave in the base and the new
code, and what that means (worse, hides more, still shows, fixed).

A character counts as hidden by an output only if it is hidden in every way the output can be laid
over the text, and as shown only if it is shown in every way: the oracle ``lay_over`` of
``tests/safety/test_masker_redactor.py`` judges, not the masker's own functions. A planted secret
counts as shown by an output that holds it, or, from 6 characters, half of it in a run.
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
    still: list[Found] = field(default_factory=list)
    fixed: Counter[str] = field(default_factory=Counter)
    slower: list[tuple[str, float, float]] = field(default_factory=list)
    jobs: list[Any] = field(default_factory=list)
    unjudged: int = 0
    errors: int = 0
    seconds: float = 0.0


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
    from safety.test_masker_redactor import lay_over

    from mcparr.safety.fence import clean_text

    layouts: dict[tuple[str, str], tuple[Any, Any] | None] = {}
    found: dict[str, Found] = {}
    # Every function removes invisible characters, so the text is read as the fence shows it.
    reference = clean_text(job.text)
    secrets = [clean_text(s) for s in job.secrets]
    for function, (base, new) in outputs.items():
        if base is None or new is None:
            continue
        if function != "redact":
            base, new = unfenced(base), unfenced(new)
        in_base = {s for s in secrets if shown(s, base)}
        in_new = {s for s in secrets if shown(s, new)}
        result.fixed[function] += len(in_base - in_new)
        item = Found(index, job.tags, job.text, function, job.config, base, new)
        if in_new - in_base:
            found.setdefault("worse", item)
        elif in_new & in_base:
            found.setdefault("still", item)
        if base == new or time.monotonic() > deadline:
            continue
        if (base, new) not in layouts:
            try:
                layouts[base, new] = (lay_over(reference, base), lay_over(reference, new))
            except AssertionError:  # an output that cannot be laid over the text
                layouts[base, new] = None
                result.unjudged += 1
        laid = layouts[base, new]
        if laid is None:
            continue
        (b_shows, b_hides), (n_shows, n_hides) = laid
        places = range(len(reference))
        if any(not b_shows[i] and n_shows[i] and not n_hides[i] for i in places):
            found.setdefault("worse", item)
        elif not secrets and any(b_shows[i] and not b_hides[i] and not n_shows[i] for i in places):
            found.setdefault("hides", item)
    for section, item in found.items():
        getattr(result, section).append(item)
