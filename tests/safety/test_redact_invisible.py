"""A character the fence removes cannot hide a secret from the redactor (#167, PRD R4): the
redactor sees a value as the fence will show it. All values are fake."""

from __future__ import annotations

import pytest

from mcparr.kinds.common import text
from mcparr.safety.fence import clean_text
from mcparr.safety.redact import HeldSecrets, holding, redact, scrub_held

# One of each kind the fence removes: format (Cf), control (Cc), private use (Co), surrogate (Cs),
# unassigned (Cn), and the blank and selector characters it removes by name.
HIDDEN = [
    "\u200b",
    "\xad",
    "\ufeff",
    "\u2060",
    "\u202e",
    "\x01",
    "\x7f",
    "\x9f",
    "\ue000",
    "\ud800",
    "\u0378",
    "\ufe00",
    "\U000e0100",
    "\u3164",
    "\u115f",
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


def test_a_held_value_holding_a_hidden_character_is_removed() -> None:
    held = "pa\u200bss-Word9"
    with holding(HeldSecrets([held])):
        out = text("calibreweb", "message", f"login failed for {held} here")
    assert out is not None
    assert "pass-Word9" not in out


# Every character the fence turns into a space, where a space goes in a shape the redactor knows.
BREAKS = ["\n", "\r", "\t", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
BROKEN = [
    ("Bearer|abcdefgh1234", "abcdefgh1234"),
    ("Authorization: Bearer|abcdefgh1234", "abcdefgh1234"),
    ("token=Bearer|abcdefghXYZ", "abcdefghXYZ"),
    ("auth=Basic|dXNlcjpwYXNzd29yZA", "dXNlcjpwYXNzd29yZA"),
    ('"password": "abc|defsecret"', "defsecret"),
]


@pytest.mark.parametrize("brk", BREAKS, ids=lambda c: f"U+{ord(c):04X}")
@pytest.mark.parametrize(("shaped", "secret"), BROKEN)
def test_a_line_break_the_fence_makes_a_space_does_not_hide_a_secret(
    shaped: str, secret: str, brk: str
) -> None:
    shown = text("qbittorrent", "message", shaped.replace("|", brk))
    assert shown is not None
    assert secret not in shown


# redact() on its own, as MCParr's log, a tool's error and the interface call it: it must find
# held values as written and with hidden characters taken out, not lean on text().
@pytest.mark.parametrize("hidden", HIDDEN, ids=lambda c: f"U+{ord(c):04X}")
def test_redact_removes_a_held_value_split_by_a_hidden_character(hidden: str) -> None:
    with holding(HeldSecrets(["s3cretValue99"])):
        out = redact(f"login failed for s3cret{hidden}Value99 here")
    assert "s3cretValue99" not in out
    assert "Value99" not in out


# A credential is read as UTF-8, so a held value never holds a lone surrogate.
@pytest.mark.parametrize(
    "hidden", [c for c in HIDDEN if c != "\ud800"], ids=lambda c: f"U+{ord(c):04X}"
)
def test_redact_removes_a_held_value_holding_a_hidden_character(hidden: str) -> None:
    held = f"pa{hidden}ss-Word9"
    with holding(HeldSecrets([held])):
        out = redact(f"login failed for {held} here")
    assert "ss-Word9" not in out


def test_a_held_value_written_with_tabs_for_its_spaces_is_removed() -> None:
    # The fence turns these tabs into the value's spaces: the value is found in that line.
    with holding(HeldSecrets(["correct horse battery"])):
        out = text("calibreweb", "message", "login failed for correct\thorse\tbattery")
    assert out is not None
    assert "horse" not in out


# Held values that hold or overlap one another: a shorter one found first must not leave a part
# of a longer one once a hidden character or a line break is gone (round 3 of #169's review).
@pytest.mark.parametrize(
    ("held", "written", "hidden_part"),
    [
        (["fakeuser", "fakeuser-Pw-77"], "auth fakeuser\u200b-Pw-77 rejected", "Pw-77"),
        (["correct", "correct horse battery"], "failed for correct\thorse\tbattery", "horse"),
        (["abcdefgh12", "gh12XYZ-secret9"], "x abcdefgh12XY\u200bZ-secret9 y", "secret9"),
        # A value holding a hidden character, written with another one (or none).
        (["pa\u200bss-Word9"], "failed for pa\u200css-Word9 here", "ss-Word9"),
        (["pa\u200bss-Word9"], "failed for pass-Word9 here", "ss-Word9"),
    ],
)
def test_held_values_are_found_whole_in_the_text_as_the_fence_shows_it(
    held: list[str], written: str, hidden_part: str
) -> None:
    with holding(HeldSecrets(held)):
        shown = text("calibreweb", "message", written)
        logged = redact(written.replace("\t", " "))
    assert shown is not None
    assert hidden_part not in shown
    assert hidden_part not in logged


@pytest.mark.parametrize("brk", BREAKS, ids=lambda c: f"U+{ord(c):04X}")
def test_a_held_value_holding_a_line_break_is_removed_from_the_line_the_fence_shows(
    brk: str,
) -> None:
    # The fence turns the value's own line break into a space: it is found in that form too.
    held = f"pass{brk}word-99xyz"
    with holding(HeldSecrets([held])):
        shown = text("calibreweb", "message", f"failed for {held} here")
    assert shown is not None
    assert "word-99xyz" not in shown


# What was caught as written stays caught (round 4 of #169's review): a long value is matched
# anywhere even when its cleaned form is short, and a hidden character that bounded a short value
# as a word still does.
@pytest.mark.parametrize(
    ("held", "written", "hidden_part"),
    [
        ("ab\xadcd\xadefg", "loginXab\xadcd\xadefgY", "abcd"),
        ("ab\x81cd\x82efg", "xxab\x81cd\x82efgyy", "abcd"),
        ("abcdef", "x abcdef\u200bghi y", "abcdef"),
    ],
)
def test_a_held_value_caught_as_written_is_still_caught(
    held: str, written: str, hidden_part: str
) -> None:
    with holding(HeldSecrets([held])):
        shown = text("calibreweb", "message", written)
        logged = redact(written)
    assert shown is not None
    assert hidden_part not in shown
    assert hidden_part not in logged


def test_scrub_held_before_a_rewrite_finds_a_value_split_by_a_hidden_character() -> None:
    # A kind that rewrites text (a path cut to its last part, a nick taken out) scrubs first:
    # a hidden character must not split the value so the rewrite keeps a part of it.
    with holding(HeldSecrets(["fakenick1", "fakenick1-Pw-77zz"])):
        scrubbed = scrub_held("auth fakenick1\u200b-Pw-77zz rejected")
    assert "Pw-77zz" not in scrubbed
    assert "fakenick1" not in scrubbed


def test_a_long_held_value_found_only_in_a_short_cleaned_form_is_matched_anywhere() -> None:
    # Written with another hidden character, only its cleaned form (7 characters) is found: it
    # is a long value, so it is matched glued to other letters too.
    with holding(HeldSecrets(["ab\xadcd\xadefg"])):
        logged = redact("loginXab\u200bcdefgY")
    assert "abcdefg" not in logged


def test_a_held_value_with_a_hidden_character_and_a_line_break_is_found_in_a_log() -> None:
    # MCParr's own log keeps line breaks: the value is found with only the hidden one taken out.
    with holding(HeldSecrets(["fake\u200bpw\nline-2-secret"])):
        logged = redact("got fake\u200cpw\nline-2-secret back")
    assert "line-2-secret" not in logged


# The exact output: the span found in the stripped text maps back to the whole value, its first
# and last characters included, wherever it stands (round 5 of #169's review).
@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("login failed for s3cret\u200bValue99 here", "login failed for [REDACTED] here"),
        ("s3cret\u200bValue99 tail", "[REDACTED] tail"),
        ("head s3cret\u200bValue99", "head [REDACTED]"),
        ("\u200bs3cret\u200bValue99\u200b", "[REDACTED]"),
        ("x\u200b s3cret\u2060Value99 \u200by", "x [REDACTED] y"),
        ("s\u200b3cretValue9\u200b9", "[REDACTED]"),
    ],
)
def test_a_value_found_only_with_hidden_characters_out_is_removed_whole(
    written: str, shown: str
) -> None:
    with holding(HeldSecrets(["s3cretValue99"])):
        assert redact(written) == shown


@pytest.mark.parametrize("held", [["abcdefg", "ab\xadcdefg"], ["ab\xadcdefg", "abcdefg"]])
def test_a_form_two_values_share_is_matched_anywhere_if_either_is_long(held: list[str]) -> None:
    with holding(HeldSecrets(held)):
        assert redact("loginXabcdefgY") == "loginX[REDACTED]Y"
