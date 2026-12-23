"""The oracle for what a setting shows (#333, step 4b), over random texts.

The yardstick is the requirement's, and the test is built from the texts, not from the code under
test: a generator writes each text from pieces whose kind it knows (an address, an email, a held
user name, a held credential, a password before an address, a path, filler), and keeps where each
piece stands. With any setting, a character that the default's answer hides and the setting's
answer shows must lie in a piece whose kind the setting shows; a character the default shows is
never hidden but by a masked path; and no held credential, in any of the forms written here, is in
an answer.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable
from contextlib import nullcontext
from urllib.parse import quote

import pytest

from mcparr.kinds.common import use_masker
from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.safety import shown
from mcparr.safety.masker import _laid, mask_text
from mcparr.safety.redact import HeldSecrets, holding

use_masker("plex")
CREDENTIALS = (
    "Zq9-fake-key-0000",
    "fake-pass-1111",
    "S3cr3t&P@ss",
    "192.0.2.77",
    "bob@example.net",
)
USER_NAMES = ("admin", "jsmith")
HELD = HeldSecrets((*CREDENTIALS, *USER_NAMES), user_names=USER_NAMES)
OFFERED = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK, V.FILE_PATH, V.TRACKER_NAME})
KINDS = (V.ADDRESS, V.EMAIL, V.USER_NAME)
WORDS = ("the", "queue", "failed", "for", "Example Show", "S01E02", "at", "from", "login", "ok")
HEADERS = ("X-Api-Key: abc123def456ghi789jkl012", "apikey=0123456789abcdef0123456789abcdef")

Piece = tuple[str, V | None]


def ipv4(r: random.Random) -> str:
    net = r.choice(("192.0.2", "198.51.100", "203.0.113"))
    return f"{net}.{r.randrange(1, 255)}" + r.choice(("", "", ":8080", ":80"))


def ipv6(r: random.Random) -> str:
    return r.choice(("2001:db8::{}", "[2001:db8::{}]:80", "2001:DB8:0:0::{}")).format(
        r.randrange(1, 9999)
    )


def email(r: random.Random) -> str:
    local = r.choice(("amy", "a.b+c", "x_y", "carol"))
    return local + r.choice(("@", "%40")) + r.choice(("example.com", "mail.example.org"))


def piece(r: random.Random) -> list[Piece]:
    """One piece of a text: (text, kind) parts, the kind None for what no setting shows."""
    pick = r.randrange(14)
    if pick < 3:
        return [(r.choice(WORDS), None)]
    if pick == 3:
        return [(ipv4(r), V.ADDRESS)]
    if pick == 4:
        return [(ipv6(r), V.ADDRESS)]
    if pick == 5:
        return [(email(r), V.EMAIL)]
    if pick == 6:
        return [(r.choice((*USER_NAMES, "ADMIN", "JSMITH")), V.USER_NAME)]
    if pick == 7:
        value = r.choice(CREDENTIALS)
        return [(r.choice((value, quote(value), value.upper(), value.lower())), None)]
    if pick == 8:  # a password before an address: the address may be shown, the password is not
        return [
            (f"user:{r.choice(('hunter2x!tail', 'pw!x', 'Tr0ub4dor'))}@", None),
            (ipv4(r), V.ADDRESS),
        ]
    if pick == 9:
        return [(r.choice(HEADERS), None)]
    if pick == 10:
        return [
            (f"http://u:{r.choice(('pw1', 'hunter2x!'))}@", None),
            (ipv4(r), V.ADDRESS),
            ("/x", None),
        ]
    if pick == 11:
        return [(r.choice(("/mnt/media/tv", "C:\\media\\tv", "/tv")), None)]
    if pick == 12:  # an address glued to a held value: one run, two kinds
        return [(ipv4(r).split(":")[0], V.ADDRESS), (r.choice(CREDENTIALS + USER_NAMES), None)]
    return [(email(r), V.EMAIL), (r.choice(("", ".", ",")), None)]


def generate(r: random.Random) -> tuple[str, list[tuple[int, int, V]]]:
    text = ""
    spans: list[tuple[int, int, V]] = []
    for _ in range(r.randrange(1, 7)):
        for part, kind in piece(r):
            if kind is not None:
                spans.append((len(text), len(text) + len(part), kind))
            text += part
        text += r.choice((" ", " ", ", ", ": ", "=", ""))
    return text.strip(), spans


def extent(text: str, start: int, end: int, kind: V) -> range:
    """The characters an address of ``kind`` takes in ``text``: an email takes the characters of an
    email's local part before it and of a host name after it, whatever the generator glued there."""
    if kind is not V.EMAIL:
        return range(start, end)
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] in "._%+-"):
        start -= 1
    while end < len(text) and (text[end].isalnum() or text[end] in ".-:,;"):
        end += 1  # a host name, and the punctuation that a sentence puts after an email
    return range(start, end)


def token(text: str, at: int) -> str:
    """The white-space-free word of ``text`` that has character ``at`` in it."""
    start, end = at, at
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    while end < len(text) and not text[end].isspace():
        end += 1
    return text[start:end]


def near_a_path(text: str, at: int) -> bool:
    """Whether character ``at`` is in a word with a slash in it, or in one of the 12 words that
    follow one: a path is masked on through the spaces in its names."""
    words = [(m.start(), m.end(), m.group()) for m in re.finditer(r"\S+", text)]
    index = max((i for i, (start, _, _) in enumerate(words) if start <= at), default=0)
    return any(any(c in w for c in "/\\~") for _, _, w in words[max(0, index - 12) : index + 1])


def settings(r: random.Random) -> tuple[frozenset[V], bool]:
    chosen = frozenset(k for k in KINDS if r.random() < 0.5)
    return chosen, r.random() < 0.5


def policy_of(chosen: frozenset[V], paths: bool) -> MaskPolicy:
    shown_kinds = chosen | (frozenset({V.TRACKER_NAME}) if paths else frozenset({V.FILE_PATH}))
    return MaskPolicy({"plex": shown_kinds}, {"plex": OFFERED})


def hidden(text: str, answer: str | None, *, sure: bool) -> set[int] | None:
    """The characters of ``text`` that ``answer`` hides however it is laid over the text (with
    ``sure``) or in any way it can be (without): a marker that could stand for more than one run
    is not told apart, so a claim is made only about characters that every layout agrees on.
    None where it cannot be laid."""
    if answer is None:
        return set(range(len(text)))
    laid = _laid(text, answer, certain=sure)
    if laid is None:
        return None
    return {i for start, end, _ in laid for i in range(start, end)}


def answer_of(text: str, pol: MaskPolicy | None) -> str | None:
    with holding(HELD), shown.calling(pol, "plex") if pol is not None else nullcontext():
        return shown.seen("plex", text, None, lambda: mask_text(text))


FORMS: Callable[[str], tuple[str, ...]] = lambda v: (v, quote(v), v.upper(), v.lower())  # noqa: E731


def test_a_setting_shows_only_runs_the_default_hid_as_a_kind_it_shows() -> None:
    r = random.Random(333)  # noqa: S311 - test data
    counts = {"texts": 0, "laid": 0, "shown_beyond": 0, "paths_hidden": 0, "unlaid": 0}
    for _ in range(4_000):
        text, spans = generate(r)
        chosen, paths = settings(r)
        default = answer_of(text, None)
        got = answer_of(text, policy_of(chosen, paths))
        counts["texts"] += 1
        # a credential, in any form written here, is in no answer
        if got is not None:
            for secret in CREDENTIALS:
                for form in FORMS(secret):
                    assert form not in got, (text, got, form)
        views = [hidden(text, a, sure=k) for a in (default, got) for k in (True, False)]
        if any(view is None for view in views):
            counts["unlaid"] += 1
            continue
        (before, before_any, after, after_any) = (v or set() for v in views)
        counts["laid"] += 1
        allowed = {
            i
            for start, end, kind in spans
            if kind in chosen
            for i in extent(text, start, end, kind)
        }
        # hidden by the default however it is laid, and shown by the setting however it is laid
        revealed = before - after_any
        assert revealed <= allowed, (text, default, got, sorted(chosen))
        counts["shown_beyond"] += bool(revealed)
        # the setting hides more than the default only where it masks paths, and then only a
        # path (a word that holds a slash)
        extra = after - before_any
        counts["paths_hidden"] += bool(extra)
        if not paths:
            assert not extra, (text, default, got, sorted(chosen))
        for i in extra:
            assert near_a_path(text, i), (text, got)
    assert counts["texts"] == 4_000
    assert counts["laid"] > 3_400, counts  # the check ran on nearly every text
    assert counts["shown_beyond"] > 600, counts  # and the settings did show something
    assert counts["paths_hidden"] > 200, counts


@pytest.mark.parametrize("seed", range(3))
def test_a_setting_that_shows_nothing_beyond_the_default_changes_nothing(seed: int) -> None:
    r = random.Random(seed)  # noqa: S311 - test data
    pol = MaskPolicy({"plex": frozenset({V.FILE_PATH, V.TRACKER_NAME})})  # offers nothing to mask
    for _ in range(1_000):
        text, _ = generate(r)
        assert answer_of(text, pol) == answer_of(text, None)
