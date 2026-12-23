"""The oracle of planted values (#333, step 4b): the yardstick is the owner's rule, that only the
values of the kinds a setting shows may show, in any written form.

Every text holds values of each kind, whose kind the generator knows: addresses, emails, held user
names, held credentials and file paths, planted beside each other and inside each other (an
address as the host or the local part of an email, a user name or a key glued to one, a login
before an address, a path with spaces in its names, quoted or not). Each text is read under every
setting that shows no kind, one, a pair or all three, with file paths masked and not. A value of a
kind the setting does not show must be in the answer no more often than in the default's answer
(which the setting never makes show more of than its kinds), a held credential in none, and a path
in none where paths are masked.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Callable
from contextlib import nullcontext
from urllib.parse import quote

from mcparr.kinds.common import use_masker
from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.safety import shown
from mcparr.safety.masker import mask_text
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
SETTINGS = [
    (frozenset(chosen), paths)
    for size in range(4)
    for chosen in itertools.combinations(KINDS, size)
    for paths in (False, True)
]
WORDS = ("the", "queue", "failed", "for", "Example Show", "S01E02", "at", "from", "login", "ok")
ADDRESSES = ("192.0.2.11", "198.51.100.22", "203.0.113.33", "2001:db8::44")
LOCALS = ("amy", "a.b+c", "carol")
HOSTS = ("example.com", "mail.example.org")
PATHS = (
    "/mnt/media/tv/Show Name/S01E01.mkv",
    "/data/Movies/Big Film (2019)/Big Film.mp4",
    "C:\\Media\\TV Shows\\Ep 1.mkv",
    "/srv/lib",
)

# A value and its kind: address, email, user_name, key (held), password (not held) or path.
Planted = tuple[str, str]
Piece = tuple[str, list[Planted]]


def address(r: random.Random) -> str:
    return r.choice(ADDRESSES)


def email(r: random.Random) -> str:
    return r.choice(LOCALS) + r.choice(("@", "%40")) + r.choice(HOSTS)


def piece(r: random.Random) -> Piece:
    pick = r.randrange(24)
    a, m, u = address(r), email(r), r.choice(USER_NAMES)
    k = r.choice(CREDENTIALS[:3])
    p = r.choice(PATHS)
    forms: list[Piece] = [
        (r.choice(WORDS), []),
        (r.choice(WORDS), []),
        (a, [(a, "address")]),
        (f"{a}:8080", [(a, "address")]),
        (m, [(m, "email")]),
        (u, [(u, "user_name")]),
        (r.choice((u.upper(), u.title())), [(u, "user_name")]),
        (k, [(k, "key")]),
        (quote(k), [(k, "key")]),
        # an address inside an email: its host, or its local part
        (f"amy@{a}", [(a, "address"), ("amy@" + a, "email")]),
        (f"{a}@example.com", [(a, "address")]),
        (f"x%40{a}{u}:", [(a, "address"), (u, "user_name")]),
        # a user name or a key glued to an address or an email, or in its local part
        (f"{m}{u}", [(u, "user_name"), (m, "email")]),
        (f"{m}{k}", [(k, "key"), (m, "email")]),
        (f"{a}{u}", [(a, "address"), (u, "user_name")]),
        (f"{u}@example.com", [(u, "user_name")]),
        (f"{k}@example.com", [(k, "key")]),
        # a login before an address, before an email
        (f"user:hunter2x!tail@{a}", [(a, "address"), ("hunter2x!tail", "password")]),
        (f"http://u:pw1@{a}/x", [(a, "address"), ("pw1", "password")]),
        (f"user:{k}@{a}", [(a, "address"), (k, "key")]),
        (f"mailto:{m}", [(m, "email")]),
        (p, [(p, "path")]),
        (f'"{p}"', [(p, "path")]),
        (f"{p} {a}", [(p, "path"), (a, "address")]),
    ]
    return forms[pick]


def generate(r: random.Random) -> tuple[str, list[Planted]]:
    text = ""
    planted: list[Planted] = []
    for _ in range(r.randrange(1, 6)):
        part, found = piece(r)
        # A path glued to the end of a word or a masked value reads as a relative path or the path
        # of a URL (``host/api/x``), which is not a file path: the docs say so.
        if any(kind == "path" for _, kind in found) and text and not text.endswith((" ", "=")):
            text += " "
        text += part + r.choice((" ", " ", ", ", ": ", "=", ""))
        planted += found
    return text.strip(), planted


def policy_of(chosen: frozenset[V], paths: bool) -> MaskPolicy:
    base = frozenset({V.TRACKER_NAME}) if paths else frozenset({V.FILE_PATH, V.TRACKER_NAME})
    return MaskPolicy({"plex": chosen | base}, {"plex": OFFERED})


def answer_of(text: str, pol: MaskPolicy | None) -> str:
    with holding(HELD), shown.calling(pol, "plex") if pol is not None else nullcontext():
        got = shown.seen("plex", text, None, lambda: mask_text(text))
    return "[REDACTED]" if got is None else got


FORMS: Callable[[str], set[str]] = lambda v: {  # noqa: E731
    f.casefold() for f in (v, quote(v), quote(v, safe=""), v.replace("@", "%40"))
}


def test_only_the_values_of_the_kinds_a_setting_shows_are_shown() -> None:
    r = random.Random(333)  # noqa: S311 - test data
    texts = 50_000
    written_back = 0
    hidden_by_a_path_setting = 0
    for n in range(texts):
        text, planted = generate(r)
        chosen, paths = SETTINGS[n % len(SETTINGS)]
        plain = answer_of(text, None)
        default = plain.casefold()
        got = answer_of(text, policy_of(chosen, paths))
        low = got.casefold()
        if not paths:
            written_back += got != plain
        else:
            hidden_by_a_path_setting += any(v for v, k in planted if k == "path")
        for value, kind in planted:
            for form in FORMS(value):
                if kind == "key":
                    assert form not in low, (text, got, value)
                elif kind == "path":
                    if paths:
                        assert form not in low, (text, got, value)
                elif kind == "password" or V(kind) not in chosen:
                    assert low.count(form) <= default.count(form), (text, got, value, chosen)
    assert written_back > 8_000, written_back  # the settings did write runs back
    assert hidden_by_a_path_setting > 3_000
