"""Each rule of the last step (``redact._last_step``), one case or more, so that a break of the rule
changes a result (#357, #364).

The step runs over the output of the passes before it. Where a rule keeps text as the passes
gave it, the case says so. All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import pytest

from mcparr.kinds import autobrr
from mcparr.safety import redact as redactor
from mcparr.safety.redact import TRUNCATED, HeldSecrets, holding, redact

R = "[REDACTED]"
E = "[REDACTED-EMAIL]"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # A value with an "&" is masked whole, and so is one of nothing before an "&".
        ("password=a&b", f"password={R}"),
        ("password=abc&flag", f"password={R}"),
        ("password=&x", f"password={R}"),
        ("password = a&b", f"password = {R}"),
        ("password%3Da&b", f"password%3D{R}"),
        ("password" + " " * 8 + "=" + " " * 8 + "a&b", "password" + " " * 8 + "=" + " " * 8 + R),
        ("password=a&b password=c&d", f"password={R} password={R}"),
        # A secret's name of at most 64 characters before the credential word.
        ("x" * 60 + "password=a&b", "x" * 60 + f"password={R}"),
        ("x" * 80 + "password=a&b", "x" * 80 + "password=a&b"),
        ("x" * 60 + "password=&b", f"{'x' * 60}password={R}"),
        ("x" * 80 + "password=&b", "x" * 80 + "password=&b"),
        ("x" * 200 + "password=&b", "x" * 200 + "password=&b"),
        # More white space than a separator takes is as the passes give it.
        ("password" + " " * 9 + "=a&b", "password" + " " * 9 + "=a&b"),
        # An "&" that starts a next parameter, an HTML reference, a header or an encoded mark.
        ("password=abc&user=x", f"password={R}&user=x"),
        ("password=abc&amp;user=x", f"password={R}&amp;user=x"),
        ("password=a&Bearer x", f"password={R}&Bearer x"),
        ("password=a&Authorization: x", f"password={R}&Authorization: {R}"),
        ("password=a&b%26tail", f"password={R}%26tail"),
        ("password=a&b%3Btail", f"password={R}%3Btail"),
        # A next parameter's name of 128 characters is one, and of 129 is not.
        ("password=a&" + "n" * 128 + "=1", f"password={R}&" + "n" * 128 + "=1"),
        ("password=a&" + "n" * 129 + "=1", f"password={R}"),
        # Not a name of a secret.
        ("sid_8080=a&b", "sid_8080=a&b"),
        ("a=1 && b=2", "a=1 && b=2"),
    ],
)
def test_a_value_with_an_ampersand(value: str, now: str) -> None:
    assert redact(value) == now


def test_a_notice_of_a_cut_is_not_part_of_a_value() -> None:
    cut = redact("password=a&b" + "x" * 300, max_length=20)
    assert cut == f"password={R}{TRUNCATED}"
    assert redactor._last_step(f"password={R}&{TRUNCATED}") == f"password={R}{TRUNCATED}"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("user:p!w@192.0.2.1", f"user:{E}"),
        ("user:p!w@2001:db8::1", f"user:{E}"),
        ("user:p!@h.example.com", f"user:{E}"),
        ("user:p!@192.0.2.4", f"user:{E}"),
        ("user:p!@h.example.com.", f"user:{E}."),
        ("user:" + "a!" * 128 + "@h.example.com", f"user:{E}"),
        # A path, an address and a path, a package URL: as the passes give them.
        ("user:/pw@h.example.com", f"user:/{E}"),
        ("user:cafe/pw@h.example.com", f"user:cafe/{E}"),
        ("pkg:npm/foo@1.0.0", f"pkg:npm/{E}"),
        # A name read as an address, and a password after it, which the marker takes in.
        ("abc::ab!x@db.example.com", f"[REDACTED-IP]{E}"),
        ("abc::/x@db.example.com", f"[REDACTED-IP]/{E}"),
        # What follows a mark and an "@" that is no host: as the passes give it.
        ("user:p!@h.example.com@x", "user:p!@h.example.com@x"),
        ("user:p!@h.example.com%40x", "user:p!@h.example.com%40x"),
        ("user:p!@h.example.1", "user:p!@h.example.1"),
        # A marker written in the input is taken in with the password before it.
        ("x:hello![REDACTED-EMAIL]", f"x:{E}"),
    ],
)
def test_a_password_before_a_host(value: str, now: str) -> None:
    assert redact(value) == now


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("user:hunter2x@localhost", f"user:{E}"),
        ("user:hunter2x@localhost.example.com", f"user:{E}"),
        ("user:pw@db1:12345", f"user:{E}:12345"),
        ("user:pw@a-1:5432", f"user:{E}:5432"),
        ("user:hunter2x@" + "a-b" * 21 + ":5432", f"user:{E}:5432"),
        # No word host: a longer name, a name of a hash, a port of 6 digits or one with letters, a
        # name of digits only.
        ("user:hunter2x@localhostx", "user:hunter2x@localhostx"),
        ("user:pw@sha256:0123", "user:pw@sha256:0123"),
        ("user:pw@md5:0123", "user:pw@md5:0123"),
        ("user:pw@blake2:12", "user:pw@blake2:12"),
        ("user:pw@db1:123456", "user:pw@db1:123456"),
        ("user:pw@db1:12345a", "user:pw@db1:12345a"),
        ("user:pw@12:5432", "user:pw@12:5432"),
        ("user:hunter2x@" + "a-b" * 21 + "c:5432", "user:hunter2x@" + "a-b" * 21 + "c:5432"),
    ],
)
def test_a_password_before_localhost_or_one_word_and_a_port(value: str, now: str) -> None:
    assert redact(value) == now


def test_the_outputs_the_step_has_not_touched_follow_those_it_has_where_an_older_one_is_given() -> (
    None
):
    outputs, weaker = redactor.redact_strict_outputs("Bearer abc123!def&")
    assert weaker
    assert len(outputs) >= 2


def test_a_hit_inside_what_an_earlier_one_took_in_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No text found has a name before a marker inside a value that is taken in (a next parameter
    # ends that value), so a stand-in says there is one: the second marker must not be read.
    monkeypatch.setattr(redactor, "_is_secret_name_before", lambda text, pos: True)
    assert redactor._last_step(f"password={R}&b{R}&c") == f"password={R}"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # Each kind of marker the passes write may stand inside a password and inside a value.
        (f"user:p[REDACTED]x{E}", f"user:{E}"),
        (f"user:p[REDACTED-IP]x{E}", f"user:{E}"),
        (f"user:p[REDACTED-EMAIL]x{E}", f"user:{E}"),
        (f"user:p[REDACTED-HOST]x{E}", f"user:{E}"),
        (f"password={R}&b[REDACTED-IP]c[REDACTED-HOST]d", f"password={R}"),
        # Not one of the markers: the password stops at its brackets, as at any other.
        (f"user:p[REDACTED-OTHER]x{E}", f"user:p[REDACTED-OTHER]x{E}"),
    ],
)
def test_a_marker_stands_in_a_password_or_a_value(value: str, now: str) -> None:
    assert redactor._last_step(value) == now


def test_a_kind_that_reads_the_marks_is_given_the_text_before_the_step() -> None:
    assert redact("password=a&b", keep_marks=True) == f"password={R}&b"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # The host is a marker: a password with a mark an email's local part cannot hold is masked.
        ("ab:hun?ter2*x@[REDACTED]", f"ab:{E}"),
        ("ab:hunter/2x%40[REDACTED]:5432", f"ab:{E}:5432"),
        ("ab:hun$ter@[REDACTED-IP]", f"ab:{E}"),
        ("ab:hun$ter@[[REDACTED-IP]]:5432", f"ab:{E}:5432"),
        ("ab:hun$ter@my-[REDACTED]/path", f"ab:{E}/path"),
        ("ab:hun$ter@my-[REDACTED-IP]", f"ab:{E}"),
        # So is one that a marker is a part of: a held value in the password.
        ("ab:[REDACTED]!@[REDACTED-IP]", f"ab:{E}"),
        ("ab:x[REDACTED]_X!@[REDACTED]", f"ab:{E}"),
        ("ab:[REDACTED]x@[REDACTED]", "ab:[REDACTED]x@[REDACTED]"),
        # autobrr reads the "40" of an encoded "@" as the start of the host's name.
        ("ab:hun$ter!%[REDACTED-HOST]", f"ab:{E}"),
        ("disk 90%[REDACTED-HOST]", "disk 90%[REDACTED-HOST]"),
        ("ab:90%[REDACTED-HOST]", "ab:90%[REDACTED-HOST]"),
        ("ab:hun$ter!%[REDACTED-IP]", "ab:hun$ter!%[REDACTED-IP]"),
        ("ab:hun$ter!%[REDACTED]", "ab:hun$ter!%[REDACTED]"),
        # Letters, digits and dots only: an email's local part, as the passes give it.
        ("ab:hunter2x@[REDACTED]", "ab:hunter2x@[REDACTED]"),
        ("cc:bob.smith@[REDACTED]", "cc:bob.smith@[REDACTED]"),
        # A path start, or white space or a quote, ends the password as it does before a name.
        ("ab:/hun?ter@[REDACTED]", "ab:/hun?ter@[REDACTED]"),
        ("ab:hun?ter x@[REDACTED]", "ab:hun?ter x@[REDACTED]"),
    ],
)
def test_a_password_before_a_marker_for_the_host(value: str, now: str) -> None:
    assert redactor._last_step(value) == now


@pytest.mark.parametrize("at", ["@", "%40"])
@pytest.mark.parametrize("host", ["192.0.2.7", "2001:db8::1", "db.example.com", "localhost"])
@pytest.mark.parametrize("password", ["{}!", "!{}", "a!{}_X!", "{}x!y"])
def test_a_password_that_a_held_value_is_a_part_of_is_masked_whole(
    password: str, host: str, at: str
) -> None:
    value = "user:" + password.format("m07Gq") + at + host
    with holding(HeldSecrets(["m07Gq"])):
        outputs = [redact(value), *autobrr._errors("error", [value])]
    for output in outputs:
        assert "!" not in output
        assert "X" not in output
        assert "user:[REDACTED-EMAIL]" in output


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # A password that ends in a mark an email's local part can hold is read as one (or not at
        # all) by the passes before the step; one that ends in another mark is masked.
        ("jsmith::1347%40db.example.com x", "jsmith::1347%40db.example.com x"),
        ("jsmith::134!%40db.example.com x", f"jsmith::{E} x"),
        ("jsmith:13!47%40db.example.com x", f"jsmith:{E} x"),
    ],
)
def test_a_password_before_a_dotted_host_ends_in_a_mark_an_address_cannot_hold(
    value: str, now: str
) -> None:
    assert redact(value) == now


@pytest.mark.parametrize(
    "line",
    [
        "main.py:42:TODO/bob@example.com",
        "lib/x.rs:10:5:note/alice@example.com",
        "app.js:3:7:fix!bob@example.com",
        "a/b/c.go:1234:5:wip!/carol@example.com: declared and not used",
        "pkg/mod.ts:7:3:#hack$bob@example.com",
        "README.md:5:ping/dev@example.com",
        "tests/test_a.py:88:TODO(bob)/bob@example.com",
        "config.yaml:12:contact/alice@example.com",
        "src/app.c:120:15: error: undeclared identifier (reported by bob@example.com)",
        "src/main.py:42:TODO/bob@localhost",
        "big.log:123456:wip!bob@example.com",
        "big.log:12345:wip!bob@example.com",
        "big.log:1234:wip!bob@example.com",
    ],
)
def test_text_after_a_file_name_and_a_line_number_is_not_a_password(line: str) -> None:
    # Compilers, linters, stack traces and grep write ``file:line:`` before the text: it is
    # given as the passes give it, with nothing before the address taken into the marker.
    with redactor.unstepped():
        main = redact(line)
    assert redact(line) == main
    assert "TODO/" in redact("main.py:42:TODO/bob@example.com")


def test_a_login_still_starts_after_digits_that_no_line_number_ends() -> None:
    # Seven digits are not a line number, and a name with digits is not a file.
    assert redact("a.c:1234567:wip!bob@example.com") == f"a.c:1234567:{E}"
    assert redact("jsmith:1347!x@db.example.com") == f"jsmith:{E}"
