"""A character the fence removes cannot hide a secret from the redactor (#167, PRD R4): the
redactor sees a value as the fence will show it. All values are fake."""

from __future__ import annotations

import pytest

from mcparr.kinds.common import text
from mcparr.safety.fence import clean_text
from mcparr.safety.redact import HeldSecrets, holding, redact

# One of each kind the fence removes: format (Cf), control (Cc), private use (Co), surrogate (Cs),
# unassigned (Cn), and the blank and selector characters it removes by name.
HIDDEN = [
    "​",
    "­",
    "﻿",
    "⁠",
    "‮",
    "\x01",
    "\x7f",
    "\x9f",
    "",
    "\ud800",
    "͸",
    "︀",
    "\U000e0100",
    "ㅤ",
    "ᅟ",
]

# A secret in each shape the redactor knows; "|" is where a hidden character goes, inside the word
# that makes the shape, then the secret as it would show once the fence has removed it.
SHAPED = [
    ("http://trk.example.net/ann|ounce/Ab3dEfGh12", "Ab3dEfGh12"),
    ("http://trk.example.net/announce.php?pass|key=Ab3dEfGh12", "Ab3dEfGh12"),
    ("GET /api?api|key=fake-api-key-0000&x=1", "fake-api-key-0000"),
    ("pass|word=hunter2-fake", "hunter2-fake"),
    ("X-Plex-To|ken: FakePlexTok3nXyZ0000", "FakePlexTok3nXyZ0000"),
    ("Authorization: Bea|rer fake.jwt.value", "fake.jwt.value"),
    ("http://user:fake-pw@192.0.2.10:8080/", "fake-pw"),
    ("mail user@exam|ple.com now", "user@example.com"),
    ("from 192.0.|2.10 now", "192.0.2.10"),
    ("key 0123456789ab|cdef0123456789abcdef", "0123456789abcdef0123456789abcdef"),
]


@pytest.mark.parametrize("hidden", HIDDEN, ids=lambda c: f"U+{ord(c):04X}")
@pytest.mark.parametrize(("shaped", "secret"), SHAPED)
def test_a_hidden_character_inside_a_secrets_shape_does_not_hide_it(
    shaped: str, secret: str, hidden: str
) -> None:
    value = shaped.replace("|", hidden)
    assert secret not in clean_text(redact(value))
    # End to end, as a tool returns a service's text: redacted, then fenced.
    shown = text("qbittorrent", "tracker", value)
    assert shown is not None
    assert secret not in shown


@pytest.mark.parametrize("hidden", HIDDEN, ids=lambda c: f"U+{ord(c):04X}")
def test_a_held_value_split_by_a_hidden_character_is_removed(hidden: str) -> None:
    with holding(HeldSecrets(["s3cretValue99"])):
        out = text("calibreweb", "message", f"login failed for s3cret{hidden}Value99 here")
    assert out is not None
    assert "s3cretValue99" not in out


def test_line_breaks_stay_so_a_log_record_keeps_its_lines() -> None:
    record = "Traceback (most recent call last):\n  File x\r\n\tValueError: nope"
    assert redact(record) == record


def test_text_with_nothing_hidden_is_unchanged() -> None:
    assert redact("Séance 日本 🎬 plain words") == "Séance 日本 🎬 plain words"


def test_a_held_value_holding_a_hidden_character_is_removed_before_it_is_stripped() -> None:
    held = "pa​ss-Word9"
    with holding(HeldSecrets([held])):
        out = text("calibreweb", "message", f"login failed for {held} here")
    assert out is not None
    assert "pass-Word9" not in out
