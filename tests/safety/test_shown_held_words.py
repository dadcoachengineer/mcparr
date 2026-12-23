"""A held word beside a secret that nobody holds, under every setting (#333, step 4b).

The words held are ones a text can carry in a secret's name or in the secret itself (``Plex``,
``movies``). Each text is read with nothing held and with the words held, under each setting that
shows one kind, all of them or none, with the call's markers numbered and not. A secret never
shows more with the words held than with nothing held, read as the setting reads it or as the
default does.
"""

from __future__ import annotations

import html
import random
from contextlib import ExitStack

import pytest

from mcparr.kinds.common import text as masked_text
from mcparr.kinds.common import use_masker
from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.safety import markers, shown
from mcparr.safety.redact import HeldSecrets, holding

use_masker("sonarr")
OFFERED = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK, V.FILE_PATH, V.TRACKER_NAME})
WORDS = ["Movies", "movies", "MovIEs", "Plex", "plex", "PLEX", "xplexy", "plexamp"]
SEPARATORS = [
    "=",
    ": ",
    ":",
    " ",
    "_",
    "-",
    "/",
    "&",
    '="',
    "='",
    "%3D",
    "; ",
    ", ",
    "|",
    "==",
    "[",
]
NAMES = [
    "https://nas.example.net/api?apikey=",
    "apikey=",
    "token: ",
    "X-Api-Key: ",
    "password=",
    "https://u:",
    "Authorization: Bearer ",
    "?passkey=",
    "secret = ",
    "pass:",
    "user:",
]
ENDINGS = ["", " end", "@nas.example.net/x", "&z=1", " Plex", "@192.0.2.1 Plex", " password=ab&cd"]
HELD = {"short": ["plex", "movies"], "long": ["fake-api-key-0000", "plex"]}
MODES = [
    "plain",
    "numbers",
    "address",
    "email",
    "user_name",
    "irc_nick",
    "tracker_name",
    "file_path",
    "all",
    "all+numbers",
]
TEXTS = 300


def _texts() -> list[tuple[str, str]]:
    r = random.Random(333)  # noqa: S311 - test data
    alphabet = "ABCDEFGHJKabcdefghjk23456789" * 2 + "&=<>;%!'\"/@+#"
    out = []
    for _ in range(TEXTS):
        secret = "".join(r.choice(alphabet) for _ in range(r.randint(4, 20)))
        kind = r.random()
        word = r.choice(WORDS)
        if kind < 0.5:
            text = r.choice(["", "x ", "plex ", "log: "]) + word + r.choice(SEPARATORS)
            text += r.choice(NAMES) + secret + r.choice(ENDINGS)
        elif kind < 0.75:  # a held word in the secret's own name
            name = r.choice(
                [f"X-{word}-Token: ", f"{word}_password=", f"?{word}token=", f"{word}-api-key: "]
            )
            text = r.choice(["", "x "]) + name + secret + r.choice(ENDINGS)
        else:  # and in the secret itself
            at = r.randint(0, len(secret))
            secret = secret[:at] + word + secret[at:]
            text = r.choice(["", "x "]) + r.choice(NAMES) + secret + r.choice(ENDINGS)
        out.append((text, secret))
    return out


def _answer(text: str, held: list[str], mode: str) -> str:
    kind = mode.removesuffix("+numbers").removesuffix("numbers") or "plain"
    kinds = OFFERED if kind == "all" else frozenset({V(kind)}) if kind != "plain" else None
    with ExitStack() as stack:
        if kinds is not None:
            stack.enter_context(
                shown.calling(MaskPolicy({"sonarr": kinds}, {"sonarr": OFFERED}), "sonarr")
            )
        call = (
            stack.enter_context(markers.numbering(markers.Table())) if "numbers" in mode else None
        )
        with holding(HeldSecrets(held)):
            answer = masked_text("sonarr", "item.title", text) or ""
        if call is not None and answer:
            answer = markers.Finisher(call).rewrite(answer)
    return html.unescape(answer.split(">>", 1)[-1].rsplit("<<", 1)[0])


def _most(answer: str, secret: str, least: int = 2) -> int:
    """The longest run of ``secret`` (at least ``least`` characters) that ``answer`` shows."""
    for size in range(len(secret), least - 1, -1):
        if any(secret[i : i + size] in answer for i in range(len(secret) - size + 1)):
            return size
    return 0


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("held", sorted(HELD))
def test_a_held_word_never_makes_a_secret_show_more(mode: str, held: str) -> None:
    for text, secret in _texts():
        # The yardstick is the more that nothing held shows: as the setting reads it, or as the
        # default does (a setting that masks paths reads a path by its shape, which a held word
        # glued to the front of what is no path splits: see ``test_shown_paths``).
        bar = max(_most(_answer(text, [], "plain"), secret), _most(_answer(text, [], mode), secret))
        got = _answer(text, HELD[held], mode)
        assert _most(got, secret) <= bar, (text, got)


def test_a_shown_kind_does_show_and_nothing_shown_is_the_default() -> None:
    held = HELD["short"]
    text = "from 192.0.2.7 and bob@example.com for jsmith, plex says no"
    default = _answer(text, held, "plain")
    assert "192.0.2.7" not in default
    assert "bob@example.com" not in default
    assert "192.0.2.7" in _answer(text, held, "address")
    assert "bob@example.com" in _answer(text, held, "email")
    everything = _answer(text, held, "all")
    assert "192.0.2.7" in everything
    assert "bob@example.com" in everything
    assert "[REDACTED] says" in everything
