"""A bare IPv6 address with a colon after it is masked, and a zone with punctuation in a bracketed
one (#359).

Yardstick: the issue's "Working definition" comment, three kinds of text that are masked whole
(a bare address that a ``:`` ends, the same after a login, a bracketed zone with punctuation) and
the kinds that stay as on main (clock times, MAC addresses, ``std::x:``, version and ratio text,
hashes, ports, paths, names with ``::`` twice). ``data/ipv6_colon_main_2871863.json`` holds 196
realistic lines (each with and without held values, 392 rows) and, for each, what ``redact()``,
``text()``, ``message()`` and the masker path gave on main (2871863) and what they give now. A
line that holds no address gives main's output. The corpus leaves out: ``2001:db8:1:2:3:4:5::`` (it
shows on main with and without a colon), a port of five digits after an address, a port after an
address of 8 groups, and text longer than a sentence.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from mcparr.kinds.common import message, text
from mcparr.safety.masker import Category, Declared, Literal
from mcparr.safety.redact import HELD_MARK, HeldSecrets, holding, redact, redact_strict_outputs

_ROWS: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "data" / "ipv6_colon_main_2871863.json").read_text(encoding="utf-8")
)
_HELD = {"hunter2x": Category.CREDENTIAL, "jsmith": Category.USER_NAME}


def _outputs(line: str, held: bool) -> dict[str, str | None]:
    declared = Declared(tuple(Literal(value, kind) for value, kind in _HELD.items()))

    def call() -> dict[str, str | None]:
        return {
            "redact": redact(line),
            "text": text("tool", "field", line),
            "message": message("tool", "field", line),
            "masker": text("tool", "field", line, declared=declared if held else None),
        }

    if not held:
        return call()
    with holding(HeldSecrets(list(_HELD), user_names=["jsmith"])):
        return call()


def test_the_corpus_has_the_lines_the_definition_names() -> None:
    assert len(_ROWS) == 392
    assert len({row["text"] for row in _ROWS}) == 196
    assert len({row["text"] for row in _ROWS if not row["holds_address"]}) == 84
    assert len({row["text"] for row in _ROWS if row["main"] != row["new"]}) == 66
    kept = {row["text"] for row in _ROWS if not row["holds_address"]}
    for line in ("std::x: bad", "12:30:45", "mac aa:bb:cc:dd:ee:ff: down", "ratio 16:9: wide"):
        assert any(line in other for other in kept)
    assert any(row["main"] != row["new"] for row in _ROWS)


@pytest.mark.parametrize("row", _ROWS, ids=[str(i) for i in range(len(_ROWS))])
def test_a_line_gives_what_the_corpus_holds(row: dict[str, Any]) -> None:
    got = _outputs(row["text"], row["held"])
    assert got == row["new"]
    if not row["holds_address"]:
        assert got == row["main"]


# --- the issue's rows, and the definition, with and without held values --------------------------
_MASKED: list[tuple[str, str]] = [
    ("dial 2001:db8::1: connection refused", "dial [REDACTED-IP]: connection refused"),
    ("dial tcp 2001:db8::1: i/o timeout", "dial tcp [REDACTED-IP]: i/o timeout"),
    ("host 2001:db8:0:1:2:3:4:5: down", "host [REDACTED-IP]: down"),
    ("dial 192.0.2.1: refused", "dial [REDACTED-IP]: refused"),
    ("2001:db8::1, refused", "[REDACTED-IP], refused"),
    ("2001:db8::1:", "[REDACTED-IP]:"),
    ("(2001:db8::1:)", "([REDACTED-IP]:)"),
    ("2001:db8::1:timeout", "[REDACTED-IP]:timeout"),
    ("2001:db8::1:8080: ok", "[REDACTED-IP]: ok"),
    ("2001:DB8::A: down", "[REDACTED-IP]: down"),
    ("::1: refused", "[REDACTED-IP]: refused"),
    ("2001:db8::1%eth0: no route", "[REDACTED-IP]: no route"),
    ("[REDACTED-EMAIL]@2001:db8::1: refused", "[REDACTED-EMAIL]@[REDACTED-IP]: refused"),
    ("[REDACTED-EMAIL]%402001:db8::1: refused", "[REDACTED-EMAIL]%40[REDACTED-IP]: refused"),
    ("john.smith@example.com@2001:db8::1: x", "[REDACTED-EMAIL]@[REDACTED-IP]: x"),
    ("name:hunter2x@2001:db8::1: refused", "name:[REDACTED-EMAIL]: refused"),
    ("name:hunter2x%402001:db8::1: refused", "name:[REDACTED-EMAIL]: refused"),
    ("jsmith@2001:db8::1: refused", "[REDACTED-EMAIL]: refused"),
    ("mysql://user:hunter2x@2001:db8::1: refused", "mysql://[REDACTED]@[REDACTED-IP]: refused"),
    ("mysql://user@2001:db8::1: refused", "mysql://[REDACTED]@[REDACTED-IP]: refused"),
    ("dial 2001:db8::: x", "dial [REDACTED-IP]: x"),
    ("[2001:db8::1%br-lan]", "[[REDACTED-IP]]"),
    ("[2001:db8::1%eth0.100]:8080", "[[REDACTED-IP]]:8080"),
    ("[2001:db8::1%wlan0_1]", "[[REDACTED-IP]]"),
    ("http://[2001:db8::1%25br-lan]/", "http://[[REDACTED-IP]]/"),
    ("http://user:hunter2x@[2001:db8::1%25br-lan]/", "http://[REDACTED]@[[REDACTED-IP]]/"),
]


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize(("line", "expected"), _MASKED)
def test_the_definitions_rows_are_masked(line: str, expected: str, held: bool) -> None:
    got = _outputs(line, held)
    assert got["redact"] == expected
    for name in ("text", "message", "masker"):
        assert got[name] == f"<<untrusted:tool.field>>{expected}<</>>"


_KEPT = [
    "at 12:30:45: started",
    "took 01:02:03:04: done",
    "mac aa:bb:cc:dd:ee:ff: down",
    "std::x: bad",
    "std::vector<int>: bad",
    "version 1:2:3: ok",
    "ratio 16:9: wide",
    "sha256:0123456789abcdef: layer",
    "localhost:8080: open",
    "/data/media/x: not found",
    "1:2:3:4:5:6:7: ok",
    "numbers 1:2:3:4:5:6:7:8:9: x",
    # Names with "::" twice, whose parts are all hex letters: Rust, Ruby, Perl, C++.
    "use Dead::Beef::Run;",
    "Add::Bad::Name: failed",
    "my $x = Bad::Dead::Fed->new;",
    "std::vector<int>::iterator: bad",
    "x: Face::Add::Bed: y",
    "1::2::x",
    "a::b::c",
    "[Add::Bad::Name]: x",
]


@pytest.mark.parametrize("line", _KEPT)
def test_text_that_is_not_an_address_stays_as_it_is(line: str) -> None:
    assert redact(line) == line


def test_a_word_that_is_a_hex_group_after_the_colon_is_read_as_the_longest_address() -> None:
    # ``2001:db8::1:face`` is a valid address, so it goes whole; ``2001:db8::1:timeout`` is the
    # address and a word.
    assert redact("from 2001:db8::1:face") == "from [REDACTED-IP]"
    assert redact("from 2001:db8::1:face: x") == "from [REDACTED-IP]: x"


def test_a_held_mark_after_the_colon_does_not_keep_the_address_showing() -> None:
    with holding(HeldSecrets(["hunter2x"])):
        assert (
            redact("dial 2001:db8::1:hunter2x refused") == "dial [REDACTED-IP]:[REDACTED] refused"
        )


def test_a_held_value_glued_before_the_address_does_not_keep_it_showing() -> None:
    with holding(HeldSecrets(["hunter2x"])):
        assert redact("hunter2x2001:db8::1: refused") == "[REDACTED][REDACTED-IP]: refused"


def test_the_passes_for_a_held_mark_read_the_colon_that_ends_the_address_too() -> None:
    # redact() gives the older pass set's output where it shows fewer words; the shape passes' own
    # output is the one the masker compares it with.
    outputs, _ = redact_strict_outputs(f"{HELD_MARK}2001:db8::1:timeout")
    assert "[REDACTED][REDACTED-IP]:timeout" in outputs


def test_the_mark_pass_reads_a_bracketed_zone_whole() -> None:
    outputs, _ = redact_strict_outputs(f"[{HELD_MARK}2001:db8::1%br-lan]")
    assert "[[REDACTED][REDACTED-IP]]" in outputs


def test_an_address_ending_in_two_colons_is_left_to_the_older_pattern() -> None:
    assert redact("2001:db8:1:2:3:4:5:: x") == "2001:db8:1:2:3:4:5:: x"
    assert redact("1:: x") == "[REDACTED-IP] x"


def test_the_text_after_the_colon_that_ends_the_address_is_kept() -> None:
    assert redact("2001:db8::1:%eth0 x") == "[REDACTED-IP]:%eth0 x"


def test_a_zone_with_punctuation_is_read_whole_only_where_a_bracket_closes_it() -> None:
    # A bare address keeps the letters-and-digits zone it had: the word after it is not known to
    # belong to it.
    assert redact("2001:db8::1%br-lan: x") == "[REDACTED-IP]-lan: x"
    assert redact("[2001:db8::1%br-lan]") == "[[REDACTED-IP]]"


@pytest.mark.timing
@pytest.mark.parametrize(
    "unit", ["2001:db8::1: ", "1:2:3:4:5:6:7:8:", "a::", "[2001:db8::1%a-", "u:p@2001:db8::1: "]
)
def test_the_time_stays_linear_in_the_length_of_the_text(unit: str) -> None:
    def seconds(count: int) -> float:
        line = unit * count
        best = 1e9
        for _ in range(3):
            start = time.perf_counter()
            redact(line, max_length=len(line) + 1)
            best = min(best, time.perf_counter() - start)
        return best

    small, large = seconds(4_000), seconds(32_000)
    # Eight times the text: a linear pass takes about eight times as long; a quadratic one 64.
    assert large < max(small, 0.005) * 24
