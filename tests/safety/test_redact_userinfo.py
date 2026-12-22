"""A password before an address, in the shapes of #335, #338 and #339 (step 3 of #333, PR 1).

1. Every row of the three issues, and each variant they ask for (with and without a scheme,
   bracketed and bare IPv6, IPv4, a host name, ``@`` and ``%40``, glued to a key, with a port, a
   path or a trailing full stop), gives the exact output below through ``redact()``, ``text()``,
   ``message()`` and the shared masker. Neither the password nor the address shows (a host name
   after a scheme is shown, as everywhere).
2. A held user name, password or host in the text gives the same, in the pass set for text that
   holds a mark and in the one for text that does not, so the 0.4.1 bound never undoes the fix.
3. What is not an address stays as main at 91c1a08 shows it (``data/redact_shapes_main_91c1a08``):
   each realistic line that differs is in :data:`CHANGED`, with its reason, and hides more.
4. Time is linear in the length of hostile text.

All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from time_limit import within

from mcparr.kinds.common import message, text, unfenced
from mcparr.safety.fence import fence
from mcparr.safety.masker import Declared, mask
from mcparr.safety.redact import (
    HELD_MARK,
    HeldSecrets,
    holding,
    redact,
    redact_as_before,
    shows_other,
)

DATA = json.loads(
    (Path(__file__).parent / "data" / "redact_shapes_main_91c1a08.json").read_text("utf-8")
)
MAIN_ROWS: dict[str, str] = DATA["rows"]
LINES: dict[str, str] = DATA["lines"]

PASSWORD = "hunter2x"
EMAIL = "[REDACTED-EMAIL]"

# The rows as the three issues give them: input, and what main showed (91c1a08), and the output.
ISSUE_ROWS: list[tuple[str, str, str]] = [
    # #335
    ("user:hunter2x@192.0.2.1", "user:[REDACTED-EMAIL]", "user:[REDACTED-EMAIL]"),
    ("user:hunter2x@irc.example.net", "user:[REDACTED-EMAIL]", "user:[REDACTED-EMAIL]"),
    (
        "dial user:hunter2x@[2001:db8::1]:6697 refused",
        "dial user:hunter2x@[[REDACTED-IP]]:6697 refused",
        "dial user:[REDACTED-EMAIL]:6697 refused",
    ),
    ("user:hunter2x@2001:db8::1", "user:hunter2x@[REDACTED-IP]", "user:[REDACTED-EMAIL]"),
    (
        "https://user:hunter2x@[2001:db8::1]:6697/",
        "https://[REDACTED]@[[REDACTED-IP]]:6697/",
        "https://[REDACTED]@[[REDACTED-IP]]:6697/",
    ),
    # #338
    ("user:hunter2x%40192.0.2.1", "user:hunter2x%40192.0.2.1", "user:[REDACTED-EMAIL]"),
    (
        "https://user:hunter2x%40192.0.2.1/",
        "https://user:hunter2x%40192.0.2.1/",
        "https://user:[REDACTED-EMAIL]/",
    ),
    (
        "user:hunter2x%40[2001:db8::1]:6697",
        "user:hunter2x%40[2001:db8::1]:6697",
        "user:[REDACTED-EMAIL]:6697",
    ),
    ("user:hunter2x%402001:db8::1", "user:hunter2x%402001:db8::1", "user:[REDACTED-EMAIL]"),
    (
        "user:hunter2x%40irc.example.net",
        "user:hunter2x%40irc.example.net",
        "user:[REDACTED-EMAIL]",
    ),
    # #339
    (
        "remote=user:hunter2x@192.0.2.1:6697",
        "remote=user:[REDACTED-EMAIL]:6697",
        "remote=user:[REDACTED-EMAIL]:6697",
    ),
    (
        "remote=user:hunter2x@irc.example.net",
        "remote=user:[REDACTED-EMAIL]",
        "remote=user:[REDACTED-EMAIL]",
    ),
    (
        "remote=user:hunter2x@[2001:db8::1]:6697",
        "remote=user:hunter2x@[[REDACTED-IP]]:6697",
        "remote=user:[REDACTED-EMAIL]:6697",
    ),
    (
        "remote=user:hunter2x@2001:db8::1",
        "remote=user:hunter2x@[REDACTED-IP]",
        "remote=user:[REDACTED-EMAIL]",
    ),
    (
        "server=user:hunter2x%40192.0.2.1",
        "server=user:hunter2x%40192.0.2.1",
        "server=user:[REDACTED-EMAIL]",
    ),
]


def _shown(value: str) -> str:
    return unfenced(fence("s", "f", value, max_length=500))


def _paths(value: str) -> dict[str, str]:
    """The output of every way a free text is masked, with nothing held or with what the caller
    holds: the redactor, the adapters' ``text()`` and ``message()``, and the shared masker."""
    masked = mask(value, Declared())
    return {
        "redact": redact(value),
        "text": unfenced(text("s", "f", value)),
        "message": unfenced(message("s", "f", value)),
        "masker text": unfenced(text("s", "f", value, declared=Declared())),
        "masker": "" if masked is None else masked,
    }


@pytest.mark.parametrize(("value", "main", "now"), ISSUE_ROWS)
def test_the_rows_of_the_issues_are_masked(value: str, main: str, now: str) -> None:
    for path, output in _paths(value).items():
        assert output == now, path
    # The row is a real gap: main showed something, and for the rows that main already masked,
    # as many characters as now.
    assert not shows_other(now, main)


_HOST_MASKS = {
    "192.0.2.1": "[REDACTED-IP]",
    "irc.example.net": "irc.example.net",  # a host name after a scheme is shown, as ever
    "[2001:db8::1]": "[[REDACTED-IP]]",
    "2001:db8::1": "[REDACTED-IP]",
}


def _variants() -> list[tuple[str, str]]:
    """Each variant the issues ask for, with the output written out by rule, not captured: with
    a scheme and an ``@``, the user name and password are one marker and the address is masked on
    its own; without one, or with ``%40``, the password and the address are one marker. A port
    after a bare IPv6 address is part of it (``2001:db8::1:6697`` is an address)."""
    rows = []
    for host, host_mask in _HOST_MASKS.items():
        for at in ("@", "%40"):
            for scheme in ("", "https://"):
                for key in ("", "remote="):
                    for post in ("", ":6697", "/", ":6697/path", "."):
                        bare = host == "2001:db8::1"
                        if bare and post == ":6697":
                            continue
                        value = f"{key}{scheme}user:{PASSWORD}{at}{host}{post}"
                        after = post.removeprefix(":6697") if bare else post
                        if scheme and at == "@":
                            now = f"{key}{scheme}[REDACTED]@{host_mask}{after}"
                        else:
                            now = f"{key}{scheme}user:{EMAIL}{after}"
                        rows.append((value, now))
    return rows


VARIANTS = _variants()


@pytest.mark.parametrize(("value", "now"), VARIANTS)
def test_each_variant_has_its_exact_output(value: str, now: str) -> None:
    for path, output in _paths(value).items():
        assert output == now, path
    # What shows is what must not: neither the password nor any address, and main's output, with
    # what it showed, hides no more.
    assert PASSWORD not in now
    assert "192.0.2" not in now
    assert "db8" not in now
    assert not shows_other(now, MAIN_ROWS[value])


def test_the_variants_cover_what_the_issues_ask_for() -> None:
    values = {value for value, _ in VARIANTS}
    assert len(values) == len(VARIANTS) == 152
    for needed in (
        "user:hunter2x@[2001:db8::1]:6697",  # bracketed IPv6, with a port
        "user:hunter2x@2001:db8::1",  # bare IPv6
        "user:hunter2x@192.0.2.1",  # IPv4
        "user:hunter2x@irc.example.net",  # a host name
        "user:hunter2x%40[2001:db8::1]/",  # %40
        "https://user:hunter2x@[2001:db8::1]:6697/path",  # a scheme, a port, a path
        "remote=user:hunter2x@2001:db8::1.",  # glued to a key, a trailing full stop
        "remote=https://user:hunter2x%402001:db8::1/",  # all of them
        "user:hunter2x@2001:db8::1:6697/path",  # a bare address with what looks like a port
    ):
        assert needed in values, needed


@pytest.mark.parametrize(
    "value",
    [
        "dial user:hunter2x@2001:db8::1: connection refused",
        "dial user:hunter2x@[2001:db8::1]: connection refused",
        "dial user:hunter2x%402001:db8::1: connection refused",
        "dial user:hunter2x@192.0.2.1: connection refused",
        "dial user:hunter2x@irc.example.net: connection refused",
    ],
)
def test_an_address_an_error_text_ends_with_a_colon_is_masked_and_keeps_the_colon(
    value: str,
) -> None:
    for path, output in _paths(value).items():
        assert output == "dial user:[REDACTED-EMAIL]: connection refused", path


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # A boundary after a "%40" with no local part before it: the address is read as one.
        ("see %40192.0.2.1 now", "see %40[REDACTED-IP] now"),
        ("see %402001:db8::1 now", "see %40[REDACTED-IP] now"),
        ("x:%40192.0.2.1", "x:%40[REDACTED-IP]"),
    ],
)
def test_an_address_after_an_encoded_at_sign_is_masked_alone(value: str, now: str) -> None:
    for output in _paths(value).values():
        assert output == now


@pytest.mark.parametrize("length", [65, 100, 256])
@pytest.mark.parametrize("host", ["192.0.2.1", "irc.example.net", "[2001:db8::1]", "2001:db8::1"])
@pytest.mark.parametrize("at", ["@", "%40"])
def test_a_password_of_up_to_256_characters_is_masked_with_the_address(
    length: int, host: str, at: str
) -> None:
    # The local part reads as far as a URL's user information does; at 64 it was left showing.
    value = f"user:{'a' * length}{at}{host}"
    for path, output in _paths(value).items():
        assert output == "user:[REDACTED-EMAIL]", path


def test_an_ipv6_address_that_ends_in_an_ipv4_one_is_masked_with_the_password() -> None:
    for value in ("user@2001:db8::192.0.2.1", "user@::ffff:192.0.2.1", "user@[::ffff:192.0.2.1]"):
        assert redact(value) == "[REDACTED-EMAIL]"


def test_what_is_not_an_ipv6_address_after_an_at_sign_is_left_to_the_other_passes() -> None:
    for value in (
        "Meeting@12:30:45 in room 4",
        "user@12:30:45",
        "a@1:2:3",
        "a@[12:30:45]",
        "user@2001:db8::1.5x",  # a dot and a digit after what could be an address: a version
    ):
        assert redact(value) == value


@pytest.mark.parametrize(
    ("value", "held", "main"),
    [
        # An email used as a login before an IPv6 host: the address is read first, as on main.
        ("john.smith@example.com@2001:db8::1", [], "[REDACTED-EMAIL]@[REDACTED-IP]"),
        (
            "john.smith@example.com@2001:db8::1 hunter2x",
            ["hunter2x"],
            "[REDACTED-EMAIL] [REDACTED]",
        ),
        # An IPv6 address as a local part: it ends in what the shape would take.
        ("1:2:3:4:5:6:7:8@2001:db8::1", [], "[REDACTED-IP]@[REDACTED-IP]"),
        (
            "1:2:3:4:5:6:7:8@2001:db8::1 hunter2x",
            ["hunter2x"],
            "[REDACTED-IP]@[REDACTED-IP] [REDACTED]",
        ),
        ("1:2:3:4:5:6:7:8.ops@irc.example.net", [], "1:2:3:4:5:6:7:[REDACTED-EMAIL]"),
        (
            "1:2:3:4:5:6:7:8.ops@irc.example.net",
            ["irc.example.net"],
            "[REDACTED-IP].ops@[REDACTED]",
        ),
        ("1:2:3:4:5:6:7:8%40300.1.1.1@", [], "[REDACTED-IP]%40300.1.1.1@"),
        ("1:2:3:4:5:6:7:8:@2001:db8::1", [], "1:2:3:4:5:6:7:8:@[REDACTED-IP]"),
        # A local part of more than 64 characters is as main reads it, unless it follows a colon.
        ("ab" * 35 + "@2001:db8::1", [], "[REDACTED]@[REDACTED-IP]"),
        ("ab" * 35 + "@2x.example", [], "[REDACTED]@2x.example"),
        (
            "to a@b.example.orghunter22-" + "c" * 100 + "@example.com now",
            ["hunter22"],
            "to [REDACTED-EMAIL] now",
        ),
        (
            "to a@b.example.orghunter22_" + "c" * 100 + "@x.example now",
            ["hunter22"],
            "to [REDACTED-EMAIL] now",
        ),
        # An address after "-" is read as the host's label, as with an "@".
        ("x@example.org-2001:db8:1::a", [], "[REDACTED-EMAIL]:db8:1::a"),
        # A password with a percent-encoded character.
        ("user:p%21ss@irc.example.net", [], "user:[REDACTED-EMAIL]"),
        # A held host of more labels is masked whole, as a name, not to its first dot.
        ("u:hunter2x@nas.example.com", ["nas"], "u:[REDACTED-EMAIL]"),
        ("u:hunter2x@192.0.2.1.nip.example", ["192.0.2.1"], "u:[REDACTED-EMAIL]"),
        ("u:hunter2x@longhostname01.example.com", ["longhostname01"], "u:[REDACTED-EMAIL]"),
    ],
)
def test_what_main_masks_is_masked_as_it_is(value: str, held: list[str], main: str) -> None:
    with holding(HeldSecrets(held)):
        assert redact(value) == main
        assert unfenced(text("s", "f", value, declared=Declared())) == _shown(main)


def test_a_held_host_label_of_any_length_is_masked_with_its_password() -> None:
    # No limit on the label: the held host's mark and what is glued to it are one label.
    with holding(HeldSecrets(["longhostname01"])):
        value = "u:hunter2x@longhostname01" + "x" * 100
        assert redact(value) == "u:[REDACTED-EMAIL]"


def test_the_local_part_is_256_characters_only_after_a_colon() -> None:
    long = "ab" * 35
    assert redact(f"Release:{long}@2x.example") == "Release:[REDACTED-EMAIL]"
    assert redact(f"{long}@2x.example") == "[REDACTED]@2x.example"  # not an email: as main
    # An 80-character name before a file name with an at sign is not read as an address.
    assert redact("icon-" + "a" * 80 + "@2x.example") == LINES["icon-" + "a" * 80 + "@2x.example"]


# --- held values ---------------------------------------------------------------------------------


def _held_paths(value: str, held: HeldSecrets) -> dict[str, str]:
    with holding(held):
        paths = _paths(value)
        paths["as before"] = redact_as_before(value)
    return paths


@pytest.mark.parametrize(
    ("held", "user_names", "value", "now"),
    [
        # A held password: marked text, in the pass set for it.
        (["hunter2x"], [], "user:hunter2x@192.0.2.1", "user:[REDACTED-EMAIL]"),
        (["hunter2x"], [], "user:hunter2x@irc.example.net:6697", "user:[REDACTED-EMAIL]:6697"),
        (
            ["hunter2x"],
            [],
            "dial user:hunter2x@[2001:db8::1]:6697 refused",
            "dial user:[REDACTED-EMAIL]:6697 refused",
        ),
        (["hunter2x"], [], "user:hunter2x@2001:db8::1.", "user:[REDACTED-EMAIL]."),
        (["hunter2x"], [], "user:hunter2x%40192.0.2.1", "user:[REDACTED-EMAIL]"),
        (["hunter2x"], [], "user:hunter2x%40[2001:db8::1]:6697", "user:[REDACTED-EMAIL]:6697"),
        (["hunter2x"], [], "user:hunter2x%402001:db8::1", "user:[REDACTED-EMAIL]"),
        (["hunter2x"], [], "user:hunter2x%40irc.example.net", "user:[REDACTED-EMAIL]"),
        (["hunter2x"], [], "remote=user:hunter2x@[2001:db8::1]", "remote=user:[REDACTED-EMAIL]"),
        (["hunter2x"], [], "remote=user:hunter2x@2001:db8::1", "remote=user:[REDACTED-EMAIL]"),
        # A held user name, and the password it is held beside.
        (
            ["jsmith", "hunter2x"],
            ["jsmith"],
            "jsmith:hunter2x@[2001:db8::1]:6697 x",
            "[REDACTED]:[REDACTED-EMAIL]:6697 x",
        ),
        (
            ["jsmith"],
            ["jsmith"],
            "jsmith:hunter2x@2001:db8::1",
            "[REDACTED]:[REDACTED-EMAIL]",
        ),
        (
            ["jsmith"],
            ["jsmith"],
            "jsmith:hunter2x%40irc.example.net",
            "[REDACTED]:[REDACTED-EMAIL]",
        ),
        (["jsmith"], ["jsmith"], "jsmith:hunter2x@192.0.2.1", "[REDACTED]:[REDACTED-EMAIL]"),
        # A held host: the password is masked with it, which no value of main's did.
        (["irc.example.net"], [], "user:hunter2x@irc.example.net", "user:[REDACTED-EMAIL]"),
        (
            ["irc.example.net"],
            [],
            "user:hunter2x%40irc.example.net:6697 x",
            "user:[REDACTED-EMAIL]:6697 x",
        ),
        (["192.0.2.1"], [], "remote=user:hunter2x@192.0.2.1.", "remote=user:[REDACTED-EMAIL]."),
        (["2001:db8::1"], [], "user:hunter2x@2001:db8::1", "user:[REDACTED-EMAIL]"),
        (
            ["2001:db8::1"],
            [],
            "user:hunter2x@[2001:db8::1]:6697 x",
            "user:[REDACTED-EMAIL]:6697 x",
        ),
        (
            ["2001:db8::1"],
            [],
            "user:hunter2x%40[2001:db8::1]:6697 x",
            "user:[REDACTED-EMAIL]:6697 x",
        ),
        # A user name alone before a held host is not a password: shown as main shows it.
        (["irc.example.net"], [], "mail ops@irc.example.net", "mail ops@[REDACTED]"),
        (["irc.example.net"], [], "ops%40irc.example.net", "ops%40[REDACTED]"),
        # A held host that goes on into another address is that address's local part: as main.
        (
            ["fakeuser01_bot"],
            [],
            "user:hunter2x@fakeuser01_bot@example.org refused",
            "user:hunter2x@[REDACTED-EMAIL] refused",
        ),
    ],
)
def test_a_held_value_beside_the_shape_gives_the_same_output_in_both_pass_sets(
    held: list[str], user_names: list[str], value: str, now: str
) -> None:
    secrets = HeldSecrets(held, user_names=user_names)
    for path, output in _held_paths(value, secrets).items():
        assert output == now, path


@pytest.mark.parametrize(
    "value",
    [
        "to a@b.example.orghunter22-c@example.com now",
        "to a@b.example.orghunter22-c%40example.com now",
        "to a@z.example-hunter22%40x now",
        "to hunter22@z.example%40abc now",
    ],
)
def test_an_address_that_a_mark_let_run_on_into_the_next_leaves_no_part_of_it(value: str) -> None:
    # Where the next address starts with an "@" or a "%40", as after a masked address (#212).
    with holding(HeldSecrets(["hunter22"])):
        assert redact(value) == "to [REDACTED-EMAIL] now"


def test_a_mark_in_the_text_does_not_stop_the_shape_being_masked() -> None:
    # redact() on text that already holds a mark (a kind's own step before it) reads the marked
    # pass set: the same output as the same text with the held value in place.
    held = HeldSecrets(["hunter2x"])
    with holding(held):
        assert redact(f"user:{HELD_MARK}@[2001:db8::1]:6697 x") == "user:[REDACTED-EMAIL]:6697 x"
        assert redact(f"user:{HELD_MARK}%402001:db8::1") == "user:[REDACTED-EMAIL]"
        assert redact(f"user:hunter2x@{HELD_MARK}") == "user:[REDACTED-EMAIL]"
        assert redact(f"user:hunter2x%40[{HELD_MARK}]:6697") == "user:[REDACTED-EMAIL]:6697"


def test_the_masker_never_masks_the_whole_text_for_the_shape() -> None:
    # The 0.4.1 bound masks the whole text where the marked pass set shows more than the other: a
    # shape one set reads and the other does not made every held value in the text disappear.
    value = "dial user:hunter2x@[2001:db8::1]:6697 refused"
    with holding(HeldSecrets(["hunter2x"])):
        assert mask(value, Declared()) == "dial user:[REDACTED-EMAIL]:6697 refused"
    with holding(HeldSecrets(["2001:db8::1"])):
        assert mask(value, Declared()) == "dial user:[REDACTED-EMAIL]:6697 refused"


# --- what is not an address ----------------------------------------------------------------------

# The realistic lines whose output differs from main's, each with its reason. Every one masks
# more: a thing shaped like an address, or an address, that main shows.
CHANGED: dict[str, tuple[str, str]] = {
    "dial user:hunter2x@2001:db8::1: connection refused": (
        "a password before a bare IPv6 address that an error text ends with a colon",
        "dial user:[REDACTED-EMAIL]: connection refused",
    ),
    "dial user:hunter2x@[2001:db8::1]: connection refused": (
        "a password before a bracketed IPv6 address",
        "dial user:[REDACTED-EMAIL]: connection refused",
    ),
    "https://example.com/path?email=a%40example.com": (
        "an address written with %40 in a parameter",
        "https://example.com/path?email=[REDACTED-EMAIL]",
    ),
    "email=someone%40example.com&x=1": (
        "an address written with %40",
        "email=[REDACTED-EMAIL]&x=1",
    ),
    "dn=Some%40Name.Release.mkv": (
        "a release name with %40 in it reads as an address, as one with @ does",
        "dn=[REDACTED-EMAIL]",
    ),
    "user%40example.com logged in": (
        "an address written with %40",
        "[REDACTED-EMAIL] logged in",
    ),
    "Contact user%40example.com": ("an address written with %40", "Contact [REDACTED-EMAIL]"),
    "path/to%40file.txt": (
        "a path with %40 before a dotted name reads as an address, as @ does",
        "path/[REDACTED-EMAIL]",
    ),
    "cache:ab@cd:ef::01": (
        "an IPv6 address (cd:ef::01) after @: the part before it is masked with it",
        "cache:[REDACTED-EMAIL]",
    ),
    "user@2001:db8::1 failed": (
        "an IPv6 address after @: the part before it is masked with it",
        "[REDACTED-EMAIL] failed",
    ),
    "user@[2001:db8::1]:22 failed": (
        "a bracketed IPv6 address after @",
        "[REDACTED-EMAIL]:22 failed",
    ),
    "root@2001:db8::1%eth0": (
        "an IPv6 address with a zone after @",
        "[REDACTED-EMAIL]",
    ),
    "Tom%40Jerry.Cartoon": (
        "a name with %40 before a dotted name reads as an address, as @ does",
        "[REDACTED-EMAIL]",
    ),
    "Name%40Release.1080p": (
        "a name with %40 before a dotted name reads as an address, as @ does",
        "[REDACTED-EMAIL]",
    ),
    "foo%40198.51.100.4": ("an IPv4 address after %40", "[REDACTED-EMAIL]"),
    "x%40300.1.1.1": (
        "digits and dots after %40 read as a host name, as after @ (not an address)",
        "[REDACTED-EMAIL]",
    ),
}


@pytest.mark.parametrize("line", list(LINES))
def test_a_realistic_line_is_as_main_shows_it_unless_listed(line: str) -> None:
    main = LINES[line]
    expected = CHANGED[line][1] if line in CHANGED else main
    paths = _paths(line)
    assert paths["redact"] == expected
    # A fence escapes "<", ">" and "&": its text is the expected one as a fence shows it.
    for path in ("text", "message"):
        assert paths[path] == _shown(expected), path
    if line in CHANGED:
        assert not shows_other(expected, main)


def test_every_changed_line_is_in_the_corpus_and_differs() -> None:
    for line, (reason, now) in CHANGED.items():
        assert LINES[line] != now
        assert reason


def test_the_corpus_holds_what_must_not_be_masked() -> None:
    # Shapes that look like an address and are not one: shown whole, as main shows them.
    for kept in (
        "Started at 12:30:45 and ended at 13:00:01",
        "MAC aa:bb:cc:dd:ee:ff seen",
        "ratio 16:9 and 4:3",
        "version 1.2.3:4.5.6",
        "std::vector<int> v;",
        "use std::collections::HashMap;",
        "Meeting@12:30:45 in room 4",
        "alice@12:30",
        "Posted by @someuser on 2026-12-21",
        "100%40",
        "width=100%40height=20",
        "image:tag@sha256:abc",
    ):
        assert kept not in CHANGED
        assert LINES[kept] == kept, kept
        assert redact(kept) == kept, kept
    # And one that main masks, as it does: a package's version after an at sign reads as a host.
    assert LINES["@types/node@20.1.0"] == "@types/[REDACTED-EMAIL]"
    assert redact("@types/node@20.1.0") == "@types/[REDACTED-EMAIL]"


@pytest.mark.parametrize("value", list(LINES))
def test_the_masker_reads_a_realistic_line_as_the_redactor_does(value: str) -> None:
    assert unfenced(text("s", "f", value, declared=Declared())) == unfenced(text("s", "f", value))


# --- linear time ---------------------------------------------------------------------------------

MEGABYTE = 1_000_000


def _rep(unit: str) -> str:
    return (unit * (MEGABYTE // len(unit) + 1))[:MEGABYTE]


HOSTILE = {
    "many at": _rep("@"),
    "a@": _rep("a@"),
    "a@b.": _rep("a@b."),
    "many %40": _rep("%40"),
    "a%40b.": _rep("a%40b."),
    "run of local characters": "a" * MEGABYTE,
    "local characters": _rep("A-Za-z0-9._%+-"),
    "run then host": "a" * MEGABYTE + "@example.com",
    "run of percents": _rep("%"),
    "many colons": ":" * MEGABYTE,
    "a:": _rep("a:"),
    "a@:": _rep("a@:"),
    "hex and colons": _rep("dead:beef:"),
    "at then hex and colons": "a@" + _rep("1:"),
    "at then bracket": _rep("a@["),
    "at then bracketed hex": "a@[" + _rep("dead:"),
    "bracketed addresses": _rep("a@[1:2:3:4:5:6:7:8]"),
    "%40 then hex": _rep("%40dead:beef"),
    "%40 then ipv4": _rep("%401.2.3."),
    "addresses as local parts": _rep("1:2:3:4:5:6:7:8@2001:db8::1 "),
    "colons and at signs": _rep(":a@"),
    "trailing colons": _rep("user:pw@2001:db8::1: "),
    "held host with labels": _rep("u:hunter2x@" + HELD_MARK + ".example.com "),
    "password shapes": _rep("user:hunter2x@[2001:db8::1] "),
    "marks and at": _rep(HELD_MARK + "@"),
    "marks and %40": _rep(HELD_MARK + "%40"),
    "password at a mark": _rep("a:b@" + HELD_MARK + " "),
    "address after address": _rep("a@b.example" + HELD_MARK + "-c@d.example "),
}


@pytest.mark.parametrize("name", list(HOSTILE))
def test_redaction_time_is_linear_on_hostile_text_of_a_megabyte(name: str) -> None:
    value = HOSTILE[name]

    def run() -> None:
        with holding(HeldSecrets(["hunter2x"])):
            redact(value, max_length=2 * MEGABYTE)

    # About one second here; a search that grows with the square of the text takes minutes.
    within(30.0, run)
