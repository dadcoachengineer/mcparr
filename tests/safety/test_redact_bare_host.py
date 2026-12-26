"""A password before a host of one word, with no scheme: ``user:Zq9xK3mV@nas`` (#562).

A dotless word is what a label's value, a release, a package's version and an image's digest look
like (``name:tag@latest``), so the rule reads a password only when it looks like one: 8 to 256
characters with no dot, a letter, and a digit or a mark that no word is written with. Its host is a
word, a number or nothing (a text that ends at the ``@``), and no name of a digest, no ``if14``
alias of an interface, and no digest after it.

1. The issue's rows, and the forms of ``@`` and ``:`` the dotted host's pass reads, through
   ``redact()``, ``text()``, ``message()`` and the shared masker, with the password held or not.
2. 243 made-up lines after the apps' logs (``data/bare_host_main_088e3d98.json``): ordinary text
   is as main at 088e3d98 shows it, but for the 4 lines listed in the data, and each of the 26
   logins in it hides its password. The 13 others are left as they were, on purpose: they have 7
   characters or fewer, one kind of character or a dot.
3. Each limit of the shape, one step on each side.
4. A text cut anywhere from the end of its ``@`` hides the password.
5. The time is linear on lines of ``:`` and ``@``.

All values are fake.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from time_limit import within

from mcparr.kinds.common import text
from mcparr.safety import markers
from mcparr.safety.redact import HELD_MARK, redact
from safety.test_hyp_held import answers, leak
from safety.test_redact_schemeless import _expected, _paths

DATA = json.loads(
    (Path(__file__).parent / "data" / "bare_host_main_088e3d98.json").read_text("utf-8")
)
ROWS: list[dict[str, Any]] = DATA["rows"]
PW = "Zq9xK3mV"
MARK = "[REDACTED]"  # a credential's marker: numbering leaves it and stores nothing


def _no_password(value: str, password: str) -> None:
    for held in (None, password):
        for path, output in _paths(value, held).items():
            assert password not in output, (held, path, output)


# --- the issue's rows and the forms of the dotted host --------------------------------------------


@pytest.mark.parametrize(
    ("value", "now"),
    [
        (f"user:{PW}@nas refused", f"user:{MARK} refused"),
        (f"remote=user:{PW}@192", f"remote=user:{MARK}"),
        (f"user:{PW}@nas/x", f"user:{MARK}/x"),
        (f"user:{PW}@nas.", f"user:{MARK}."),
        (f"user:{PW}@", f"user:{MARK}"),
        (f"user:{PW}%40nas ok", f"user:{MARK} ok"),
        (f"user:{PW}@nas:8080", "user:[REDACTED-EMAIL]:8080"),
        (f"user%3A{PW}@nas", f"user%3A{MARK}"),
        (f"user%3A{PW}%40nas", f"user%3A{MARK}"),
        (f"USER:{PW}@NAS", f"USER:{MARK}"),
        (f"user:{PW}\u200b@nas", f"user:{MARK}"),
        ("user:Zq9x\u200bK3mV@\u200bnas", f"user:{MARK}"),
        (f"user:{PW}@irc.", f"user:{MARK}."),
        (f"dial user:{PW}@my_host-2 failed", f"dial user:{MARK} failed"),
    ],
)
def test_the_password_before_a_word_host_is_masked_whole(value: str, now: str) -> None:
    for path, output in _paths(value).items():
        assert output == _expected(path, now), path
    _no_password(value, PW)


@pytest.mark.parametrize(
    "form",
    [
        "{}",
        "@ as %40",
        "uppercase",
        "a zero-width space in the password",
        "a zero-width space before the at sign",
    ],
)
def test_a_word_host_is_read_as_a_name_with_a_dot_is(form: str) -> None:
    """The yardstick: each way of writing a login that the pass for a dotted host reads, the pass
    for a word reads (not an oracle built from the new code)."""

    def write(host: str) -> str:
        value = f"dial user:{PW}@{host} refused"
        return {
            "{}": value,
            "@ as %40": value.replace("@", "%40"),
            "uppercase": value.upper().replace("DIAL", "dial"),
            "a zero-width space in the password": value.replace("Zq9x", "Zq\u200b9x"),
            "a zero-width space before the at sign": value.replace("@", "\u200b@"),
        }[form]

    secret = "K3MV" if form == "uppercase" else "K3mV"
    assert secret not in redact(write("irc.example.net"))
    assert secret not in redact(write("nas"))


def test_a_held_password_in_a_login_before_a_word_host_is_masked() -> None:
    for held in ("Tok3nValue9", "Zq9xK3mV"):
        for value in (f"remote=user:{held}@nas", f"remote=user:ab-{held}@nas", f"user:{held}@"):
            for path, output in _paths(value, held).items():
                assert held not in output, (path, output)


def test_a_host_that_another_pass_made_a_mark_is_not_read() -> None:
    """A 32-hex name or a long random-looking one is a secret's shape: its pass writes a mark, and
    what stands before a mark as a host is left as it was (``test_last_step_rules``)."""
    for host in ("ab" * 16, "Ab3dE5gH7jK9mN1pQ3sT5v"):
        assert PW in redact(f"dial user:{PW}@{host} refused")


def test_a_login_before_a_word_host_is_written_plain_and_stored_nowhere() -> None:
    table = markers.Table()
    with markers.numbering(table) as call:
        out = text("sonarr", "msg", f"x user:{PW}@nas y bob@example.com z")
        assert out is not None
        done = markers.Finisher(call).rewrite(out)
    assert PW not in done
    assert "user:[REDACTED] y" in done  # the login's marker is a credential's: plain
    assert "[REDACTED-EMAIL-1]" in done  # bob's address, the only one numbered
    values = [e.value for kind in markers.KINDS for e in table._entries[kind].values()]
    assert values == ["bob@example.com"]


# --- made-up lines after the apps' logs ----------------------------------------------------------


def test_the_data_is_main_s_and_wide_enough() -> None:
    assert DATA["commit"] == "088e3d98"
    ordinary = [row for row in ROWS if row["kind"] == "ordinary"]
    logins = [row for row in ROWS if row["kind"] == "login"]
    assert (len(ordinary), len(logins)) == (204, 39)
    assert sum(1 for row in ordinary if row["now"]) == 4
    assert sum(1 for row in logins if row["now"]) == 26


@pytest.mark.parametrize("row", ROWS, ids=[str(i) for i in range(len(ROWS))])
def test_a_line_is_as_main_shows_it_unless_listed(row: dict[str, Any]) -> None:
    assert redact(row["text"]) == (row["now"] or row["main"])


@pytest.mark.parametrize(
    "row", [r for r in ROWS if r["kind"] == "login" and r["now"]], ids=lambda r: r["text"][:40]
)
def test_a_login_in_the_lines_hides_its_password(row: dict[str, Any]) -> None:
    assert row["password"] in row["main"]
    assert row["password"] not in row["now"]
    _no_password(row["text"], row["password"])


def test_the_four_lines_of_ordinary_text_that_change_say_why() -> None:
    changed = [row["text"] for row in ROWS if row["kind"] == "ordinary" and row["now"]]
    # A compact label and a value of letters and digits, as a drive's model or a browser's version.
    assert changed == [
        "disk 2:WD40EFRX@bay3",
        "drive:WDC-WD40@bay3",
        "device:iPhone12@Home",
        "browser:Firefox120@Linux",
    ]


# --- the limits of the shape ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("password", "masked"),
    [
        ("Zq9xK3m", False),  # 7 characters
        ("Zq9xK3mV", True),  # 8
        ("Zq9xK3m.V", False),  # a dot
        ("zqxkpmvw", False),  # one kind of character
        ("12345678", False),
        ("ZQXKPMVW", False),
        ("zqxkpmv1", True),  # a digit
        ("zqxkpmv!", True),  # a mark
        ("zqxkpmv-", False),  # a hyphen is how a name is written
        ("zq_xkpmv", False),
        ("zq/xkpmv", False),
        ("z" * 255 + "1", True),
        ("z" * 256 + "1", False),  # over 256 characters
        ("1" * 255 + "z", True),
    ],
)
def test_the_password_has_the_shape_of_one(password: str, masked: bool) -> None:
    value = f"dial user:{password}@nas refused"
    assert (password in redact(value, max_length=1000)) is not masked


@pytest.mark.parametrize(
    ("host", "masked"),
    [
        ("nas", True),
        ("192", True),
        ("a-b" * 21, True),  # 63 characters
        ("a-b" * 21 + "c", False),  # 64: not a label
        ("nas-1", True),
        ("sha256", False),  # the name of a digest
        ("md5", False),
        ("blake3", False),
        ("if14", False),  # an interface's alias
        ("if", True),
        ("iface", True),
        ("sha256:" + "ab" * 32, False),  # followed by a digest
        ("ripemd:" + "ab" * 32, False),  # a digest of a name nobody lists
        ("ripemd:" + "ab" * 8, False),
        ("ripemd:" + "abc" * 5, True),  # 15 hex digits are no digest
        ("db_1.internal", True),  # a name the pass for a host with dots does not read
        ("nas:8080", True),
        ("nas:abcdef", True),
        ("nas.example.net", True),  # a dotted host is the older pass's
    ],
)
def test_the_host_is_a_word_that_is_no_digest_or_alias(host: str, masked: bool) -> None:
    value = f"dial user:{PW}@{host} refused"
    shown = PW in redact(value)
    assert shown is not masked


@pytest.mark.parametrize("mark", list("!#$%^*?~\\"))
def test_each_mark_that_no_word_is_written_with_is_a_second_kind_of_character(mark: str) -> None:
    assert redact(f"dial user:abcdefg{mark}h@nas") == f"dial user:{MARK}"


@pytest.mark.parametrize("mark", list("_-/+"))
def test_a_mark_that_words_are_written_with_is_not(mark: str) -> None:
    value = f"dial user:abcdefg{mark}h@nas"
    assert redact(value) == value


@pytest.mark.parametrize("mark", list(" \t\"'`@,;&=|<>()[]{}"))
def test_a_mark_that_ends_a_word_ends_the_password(mark: str) -> None:
    # No password starts after it: only one that follows a colon is read.
    value = f"x:abc{mark}Zq9xK3mV@nas"
    assert redact(value) == value


def test_a_colon_in_the_password_starts_it_again() -> None:
    assert redact(f"x:abc:{PW}@nas") == f"x:abc:{MARK}"


def test_a_line_number_a_path_and_a_package_url_start_no_password() -> None:
    for value in (
        f"main.py:42:{PW}@nas",
        f"user:/{PW}@nas",
        f"pkg:{PW}@nas",
        f"user:abcdef0123456789/{PW}@nas",
    ):
        assert PW in redact(value), value


@pytest.mark.parametrize("value", [f"http%3A%2F%2F{PW}@nas", f"C%3A%5C{PW}@nas"])
def test_an_encoded_scheme_or_drive_is_no_login(value: str) -> None:
    assert redact(value) == value


# --- a text cut by the app, or by MCParr ---------------------------------------------------------


@pytest.mark.parametrize("secret", [PW, "hunter2x", "p4ssw0rd!"])
@pytest.mark.parametrize("at", ["@", "%40"])
def test_a_text_cut_anywhere_from_the_end_of_the_at_sign_hides_the_password(
    secret: str, at: str
) -> None:
    value = f"dial user:{secret}{at}nas.example.net refused"
    start = value.index(secret) + len(secret) + len(at)
    for limit in range(start, len(value) + 3):
        for name, answer in answers([], value, limit).items():
            assert leak([secret], answer) is None, (name, limit, answer.text)
    # The same where the host is a word and the app cut the text.
    for cut in range(start, len(value) + 1):
        assert secret not in redact(value[:cut]), cut


# --- time -----------------------------------------------------------------------------------------

SIZES = (8 * 1024, 64 * 1024)
LINES = {
    "colons and at signs": ":@",
    "colons": ":",
    "logins": f"u:{PW}@",
    "logins and a word": f"u:{PW}@nas ",
    "a long password with no digit": ":" + "a" * 250 + "@",
    "a long password with no letter": ":" + "1" * 250 + "@",
    "a long password and a host": ":" + "Aa1" * 85 + "@w ",
    "marks": ":" + HELD_MARK + "@",
}


@pytest.mark.timing
@pytest.mark.parametrize("name", list(LINES))
def test_time_grows_no_faster_than_the_text(name: str) -> None:
    import time

    unit = LINES[name]
    best: list[float] = []
    for size in SIZES:
        value = (unit * (size // len(unit) + 1))[:size]
        took = []
        for _ in range(3):
            start = time.perf_counter()
            redact(value, max_length=2 * size)
            took.append(time.perf_counter() - start)
        best.append(min(took))
    # 8 times the text: a rule that grows with the square would take 64 times as long.
    assert best[1] < 24 * max(best[0], 0.002), (name, best)


def test_a_quarter_of_a_megabyte_of_logins_takes_seconds_at_most() -> None:
    value = f"u:{PW}@nas " * 25_000
    within(30.0, lambda: redact(value, max_length=2 * len(value)))
