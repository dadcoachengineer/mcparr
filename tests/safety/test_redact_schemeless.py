"""A password before an @ with no scheme: ``name:password@host`` (#357).

1. The three rows of the issue, and the password of ``name:password@host`` with each punctuation
   mark the issue lets it hold, before each host it names (a name with a dot, an IPv4 address, an
   IPv6 address bare or in brackets, ``localhost``, one word with a port), with ``@`` and ``%40``,
   in a few lines, with nothing held and with the password held, give ``name:[REDACTED-EMAIL]``
   through ``redact()``, ``text()``, ``message()`` and the shared masker.
2. 183 realistic lines (``data/schemeless_password_main_2871863.json``) are as main at 2871863
   shows them, unless one is in the data with an output of its own. Each of those holds a login
   and masks more. Package URLs and a digest cut short are as on main.
3. What the issue leaves out stays as on main: a password that does not look like one (7
   characters or fewer, one kind of character, a dot) before one word with no port (#562), a
   password with white space, a quote, or a mark that ends a word in a list, a query string or
   compact JSON.
4. The time is linear in the length of a hostile text.

All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from time_limit import within

from mcparr.kinds.common import message, text, unfenced
from mcparr.safety.fence import fence
from mcparr.safety.masker import Category, Declared, Literal, mask
from mcparr.safety.redact import HELD_MARK, HeldSecrets, holding, redact, shows_other

DATA = json.loads(
    (Path(__file__).parent / "data" / "schemeless_password_main_2871863.json").read_text("utf-8")
)
ROWS: list[dict[str, Any]] = DATA["rows"]
EMAIL = "[REDACTED-EMAIL]"
PASSWORD = "hunter2x"


def _shown(value: str) -> str:
    return unfenced(fence("s", "f", value, max_length=500))


def _expected(path: str, now: str) -> str:
    """What a path gives for ``now``: a fence escapes ``<``, ``>`` and ``&``."""
    return _shown(now) if path in ("text", "message", "masker text") else now


def _paths(value: str, secret: str | None = None) -> dict[str, str]:
    """The output of each way a free text is masked, with ``secret`` held and declared as a
    credential, or nothing held."""
    held = HeldSecrets([secret] if secret else [])
    declared = Declared((Literal(secret, Category.CREDENTIAL),) if secret else ())
    with holding(held):
        masked = mask(value, declared)
        return {
            "redact": redact(value),
            "text": unfenced(text("s", "f", value)),
            "message": unfenced(message("s", "f", value)),
            "masker text": unfenced(text("s", "f", value, declared=declared)),
            "masker": "" if masked is None else masked,
        }


# --- the issue's rows ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "main"),
    [
        ("user:hunter2x!tail@192.0.2.1", "user:hunter2x![REDACTED-EMAIL]"),
        ("user:hun$ter2x@irc.example.net", "user:hun$[REDACTED-EMAIL]"),
        ("user:hunter/2x@irc.example.net", "user:hunter/[REDACTED-EMAIL]"),
    ],
)
def test_the_rows_of_the_issue_are_masked_whole(value: str, main: str) -> None:
    password = value.split(":", 1)[1].split("@", 1)[0]
    for held in (None, password):
        for path, output in _paths(value, held).items():
            assert output == _expected(path, f"user:{EMAIL}"), (held, path)
    # The row is a real gap (main shows part of the password), and what shows now shows nothing
    # that main's output hides.
    assert main != f"user:{EMAIL}"
    assert not shows_other(f"user:{EMAIL}", main)


# --- the password's punctuation, before each host ------------------------------------------------

PASSWORDS = [
    "hunter2x!tail",
    "hun$ter2x",
    "hunter/2x",
    "hun#ter2x",
    "hun*ter2x",
    "hun~ter2x^9",
    "hun?ter2x",
    "hun\\ter2x",
    "hun+ter2x",
    "hun%ter2x",
    "hun!",
    "!hun",
    "$hun",
    "p%21ss",
    "hunter2x",
]
# (host as written, what stays after it)
HOSTS = [
    ("db.example.com", ""),
    ("db.example.com", ":5432/app"),
    ("192.0.2.1", ""),
    ("192.0.2.1", ":5432"),
    ("[2001:db8::1]", ":5432"),
    ("2001:db8::1", ""),
    ("localhost", ""),
    ("LOCALHOST", "/app"),
    ("localhost", ":5432"),
    ("postgres", ":5432"),
    ("my_db-1", ":5432/app"),
    ("db1", ":6379"),
    ("redis", ":1"),
    ("redis", ":65535"),
]
FRAMES = [
    "{}",
    "DATABASE_URL={}",
    "connecting to {}",
    "dsn: {} failed",
    "({})",
    '"dsn": "{}"',
    "-e DB={}",
]


def _cases() -> list[tuple[str, str]]:
    cases = []
    for password in PASSWORDS:
        for host, after in HOSTS:
            for at in ("@", "%40"):
                for frame in FRAMES:
                    value = frame.replace("{}", f"app:{password}{at}{host}{after}")
                    cases.append((value, frame.replace("{}", f"app:{EMAIL}{after}")))
    return cases


CASES = _cases()


def test_the_cases_are_the_size_asked_for() -> None:
    assert len(CASES) == len(PASSWORDS) * len(HOSTS) * 2 * len(FRAMES) == 2940


@pytest.mark.parametrize("held", [False, True])
def test_a_password_is_masked_whole_before_each_host(held: bool) -> None:
    for value, now in CASES:
        password = value.split("app:", 1)[1].split("@", 1)[0].split("%40", 1)[0]
        for path, output in _paths(value, password if held else None).items():
            assert output == _expected(path, now), (value, path)


# --- the corpus ---------------------------------------------------------------------------------


def _held() -> HeldSecrets:
    return HeldSecrets([PASSWORD, "fake-user-name"], user_names=["fake-user-name"])


def _by(held: HeldSecrets, value: str) -> str:
    """The masker's output for ``value``, with ``held`` held and nothing declared."""
    with holding(held):
        masked = mask(value, Declared())
    return "" if masked is None else masked


def _by_masker(value: str) -> str:
    declared = Declared((Literal(PASSWORD, Category.CREDENTIAL),))
    with holding(HeldSecrets([PASSWORD])):
        return unfenced(text("t", "f", value, declared=declared))


def test_the_data_is_main_s_and_wide_enough() -> None:
    assert DATA["commit"] == "2871863"
    assert len(ROWS) == 183
    kinds = {row["kind"] for row in ROWS}
    assert kinds == {"login", "accepted", "limit", "other"}
    assert sum(1 for row in ROWS if row["now"]) == 43


@pytest.mark.parametrize("row", ROWS, ids=[str(i) for i in range(len(ROWS))])
def test_a_realistic_line_is_as_main_shows_it_unless_listed(row: dict[str, Any]) -> None:
    value = row["text"]
    now = row["now"] or {"redact": row["redact"], "held": row["held"], "masker": row["masker"]}
    assert redact(value) == now["redact"]
    assert unfenced(text("t", "f", value)) == _shown(now["redact"])
    assert unfenced(message("t", "f", value)) == _shown(now["redact"])
    with holding(_held()):
        assert redact(value) == now["held"]
    # The data holds the masker's text as a fence shows it.
    assert _by_masker(value) == now["masker"]


@pytest.mark.parametrize("row", [r for r in ROWS if r["now"]], ids=lambda r: r["text"][:40])
def test_a_line_that_differs_masks_more_and_keeps_the_name_before_the_colon(
    row: dict[str, Any],
) -> None:
    value, main, now = row["text"], row["redact"], row["now"]["redact"]
    assert now != main
    # A password before a host of one word is the marker of a credential (#562).
    assert EMAIL in now or (row["kind"] == "limit" and "[REDACTED]" in now)
    # No character, and no piece of text, that main hides shows.
    assert not shows_other(now, main)
    assert not shows_other(row["now"]["held"], row["held"])
    assert now.startswith(value.split(":", 1)[0])


def test_only_logins_and_the_accepted_shape_differ() -> None:
    differing = [row for row in ROWS if row["now"]]
    assert {row["kind"] for row in differing} == {"login", "accepted", "limit"}
    # The three that #562 changed: a password of the shape of one, before a host of one word.
    limits = [row["text"] for row in differing if row["kind"] == "limit"]
    assert limits == ["user:hunter2x@nas", "user:hunter2x@nas.", "user:hunter2x@localhost2"]
    assert sum(1 for row in differing if row["kind"] == "login") == 37
    # ``word:word@word:port`` reads as a login (the issue's known limit).
    accepted = [row["text"] for row in differing if row["kind"] == "accepted"]
    assert accepted == ["service:web@backend:8080", "line:12@col:5", "node:rabbit@rabbitmq:5672"]


# --- what stays as on main ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # A mark that ends a word in a list, a query string or compact JSON ends the password.
        ("user:hun=ter2x@db.example.com", "user:hun=[REDACTED-EMAIL]"),
        ("user:hun&ter2x@db.example.com", "user:hun&[REDACTED-EMAIL]"),
        ("user:hun|ter2x@db.example.com", "user:hun|[REDACTED-EMAIL]"),
        ("user:hun;ter2x@db.example.com", "user:hun;[REDACTED-EMAIL]"),
        ("user:hun,ter2x@db.example.com", "user:hun,[REDACTED-EMAIL]"),
        ("user:hun:ter2x@db.example.com", "user:hun:[REDACTED-EMAIL]"),
        ("user:hun(ter)2x@db.example.com", "user:hun(ter)[REDACTED-EMAIL]"),
        ("user:hun[ter]2x@db.example.com", "user:hun[ter][REDACTED-EMAIL]"),
        ("user:hun{ter}2x@db.example.com", "user:hun{ter}[REDACTED-EMAIL]"),
        ("user:hun<ter>2x@db.example.com", "user:hun<ter>[REDACTED-EMAIL]"),
        ("cc:alice,bob@example.com", "cc:alice,[REDACTED-EMAIL]"),
        ("MAIL FROM:<bob@example.com>", "MAIL FROM:<[REDACTED-EMAIL]>"),
        ("/search?q=a:b&mail=x@example.com", "/search?q=a:b&mail=[REDACTED-EMAIL]"),
        ("{from:a,to:b@example.com}", "{from:a,to:[REDACTED-EMAIL]}"),
        # White space, and a quote, end it.
        ("user:hun ter2x@db.example.com", "user:hun [REDACTED-EMAIL]"),
        ("user:hun'ter2x@db.example.com", "user:hun'[REDACTED-EMAIL]"),
        ('user:hun"ter2x@db.example.com', 'user:hun"[REDACTED-EMAIL]'),
        # One word with no port, other than localhost, before a password that is no login's shape
        # (7 characters or fewer, one kind of character, or a dot) (#562).
        ("user:hunter2@nas", "user:hunter2@nas"),
        ("user:swordfish@localhost2", "user:swordfish@localhost2"),
        ("user:hunter.2x@localhost-1", "user:hunter.2x@localhost-1"),
        # A host that is not a name with a port, and a port that is not one.
        ("label:name@12:30", "label:name@12:30"),
        ("id:abc@1:2", "id:abc@1:2"),
        ("app:name@host:123456", "app:name@host:123456"),
        ("app:name@host:80abc", "app:name@host:80abc"),
        ("app:name@host:", "app:name@host:"),
        ("image:app@sha256:" + "3f1e9a8b" * 8, "image:app@sha256:[REDACTED]"),
        ("image:app@sha256:12345abcdef", "image:app@sha256:12345abcdef"),
        # No password at all, or a name before the at sign only.
        ("rabbit@rabbitmq:5672", "rabbit@rabbitmq:5672"),
        ("postgres@localhost:5432", "postgres@localhost:5432"),
        ("name:version@tag:latest", "name:version@tag:latest"),
    ],
)
def test_what_the_issue_leaves_out_stays_as_on_main(value: str, now: str) -> None:
    for path, output in _paths(value).items():
        assert output == _expected(path, now), path


EXCLUDED = [
    " ",
    '"',
    "'",
    "`",
    "@",
    ":",
    ",",
    ";",
    "&",
    "=",
    "|",
    "<",
    ">",
    "(",
    ")",
    "[",
    "]",
    "{",
    "}",
]


@pytest.mark.parametrize("mark", EXCLUDED, ids=[f"{mark!r}" for mark in EXCLUDED])
def test_each_excluded_mark_ends_the_password_as_on_main(mark: str) -> None:
    # Were the mark allowed, the whole of "a<mark>b" would be masked.
    value = f"x:a{mark}b@example.com"
    for path, output in _paths(value).items():
        assert output == _expected(path, f"x:a{mark}{EMAIL}"), path


# --- with the fix for an IPv6 address followed by a colon (#359) --------------------------------

_BOTH = [
    # a bare address, then the colon that ends the clause
    ("user:p!w@2001:db8::1: refused", f"user:{EMAIL}: refused"),
    ("user:p!w@2001:db8::1:", f"user:{EMAIL}:"),
    ("user:hunter/2x@2001:db8::1: refused", f"user:{EMAIL}: refused"),
    ("dial tcp user:p!w@2001:db8::1:8080: i/o timeout", f"dial tcp user:{EMAIL}: i/o timeout"),
    ("user:p!w%402001:db8::1: refused", f"user:{EMAIL}: refused"),
    # a zone with punctuation, bracketed or not, with a port after it
    ("user:p!w@[2001:db8::1%br-lan]:5432", f"user:{EMAIL}:5432"),
    ("user:p!w@2001:db8::1%br-lan: refused", f"user:{EMAIL}: refused"),
    ("remote=user:p!w@[2001:db8::1]:6697", f"remote=user:{EMAIL}:6697"),
    # an address of its own before a login
    ("2001:db8::1: user:p!w@db.example.com", f"[REDACTED-IP]: user:{EMAIL}"),
    # a name with :: twice is not an address: only the host is masked, as on main
    ("name:Dead::Beef@host.example.net", f"name:Dead::{EMAIL}"),
    ("name:Dead::Beef::Run@host.example.net", f"name:Dead::Beef::{EMAIL}"),
]


@pytest.mark.parametrize(("value", "now"), _BOTH)
def test_both_fixes_together(value: str, now: str) -> None:
    for path, output in _paths(value).items():
        assert output == _expected(path, now), path
    for path, output in _paths(value, "p!w").items():
        assert output == _expected(path, now), path


@pytest.mark.parametrize(
    ("start", "masked"),
    [
        # 16 hex digits and dots then a slash is the end of an address or a port (as on main);
        # 17 is a password.
        ("a" * 16, False),
        ("a" * 17, True),
        ("1." * 8, False),
        ("1." * 8 + "1", True),
        ("A1." * 5 + "b", False),
    ],
    ids=["16 digits", "17 digits", "16 with dots", "17 with dots", "16 mixed"],
)
def test_a_path_like_start_is_16_characters_at_most(start: str, masked: bool) -> None:
    value = f"name:{start}/x@db.example.com"
    now = f"name:{EMAIL}" if masked else f"name:{start}/{EMAIL}"
    for path, output in _paths(value).items():
        assert output == _expected(path, now), path


@pytest.mark.parametrize("space", ["\t", "\n", "\r", "\x0b", "\x0c", "\u00a0", "\u2003"])
def test_any_white_space_ends_the_password(space: str) -> None:
    assert redact(f"x:a{space}b@example.com") == f"x:a{space}{EMAIL}"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("see (cc:bob)@example.com", "see (cc:bob)@example.com"),
        ("cc:a@b@example.com", f"cc:a@{EMAIL}"),
        # No character of the old class at the end, so nothing is masked (as on main).
        ("user:p!@1.0.0", "user:p!@1.0.0"),
        ("pkg:npm/foo!@1.0.0", "pkg:npm/foo!@1.0.0"),
    ],
)
def test_a_mark_before_the_at_sign_leaves_what_main_leaves(value: str, now: str) -> None:
    for path, output in _paths(value).items():
        assert output == _expected(path, now), path


@pytest.mark.parametrize(
    ("password", "now"),
    [
        ("a!" * 32, f"user:{EMAIL}"),
        ("a!" * 32 + "b", f"user:{EMAIL}"),
        ("a!" * 128, f"user:{EMAIL}"),
        ("a!" * 128 + "b", f"user:{EMAIL}"),
        # 259 characters: longer than a password is read, so what is masked is as on main.
        ("a!" * 129 + "b", "user:" + "a!" * 129 + EMAIL),
    ],
    ids=["64", "65", "256", "257", "259"],
)
def test_a_password_is_read_to_256_characters(password: str, now: str) -> None:
    assert len(password) in (64, 65, 256, 257, 259)
    value = f"user:{password}@db.example.com"
    for path, output in _paths(value).items():
        assert output == _expected(path, now), path


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # The start of the password: not a slash or a backslash, not an address or a port and a
        # slash, so the text before it, and a path, are not read as one.
        ("file:/srv/backup@host.example.com", "file:/srv/[REDACTED-EMAIL]"),
        ("C:\\data\\x@y.z", "C:\\data\\[REDACTED-EMAIL]"),
        ("http://example.com:8080/a/b@c.example", "http://example.com:8080/a/[REDACTED-EMAIL]"),
        ("2001:db8::1/john@example.com", "[REDACTED-IP]/[REDACTED-EMAIL]"),
        (
            "2001:db8:0:0:0:0:192.0.2.1/john.smith@example.com",
            "[REDACTED-IP]/[REDACTED-EMAIL]",
        ),
        ("host.example.com:8080/a@b.example", "host.example.com:8080/[REDACTED-EMAIL]"),
    ],
)
def test_a_password_does_not_start_where_a_path_or_an_address_ends(value: str, now: str) -> None:
    for path, output in _paths(value).items():
        assert output == _expected(path, now), path


def test_a_password_that_starts_with_a_slash_or_hex_digits_and_a_slash_is_as_on_main() -> None:
    # A known limit: the guard above also reads these as a path.
    assert redact("user:/hunter2x@db.example.com") == "user:/[REDACTED-EMAIL]"
    assert redact("user:cafe/hunter2x@db.example.com") == "user:cafe/[REDACTED-EMAIL]"


def test_a_one_word_host_is_a_label_of_63_characters_at_most() -> None:
    word = "a-b" * 21
    assert redact("user:hunter2x@" + word + ":5432") == f"user:{EMAIL}:5432"
    # A longer word is no host name: it is as on main.
    assert redact("user:hunter2x@" + word + "c:5432") == "user:hunter2x@" + word + "c:5432"
    # A long run of one kind the token pass masks first, which leaves the password as on main.
    assert redact("user:hunter2x@" + "a" * 40 + ":5432") == "user:hunter2x@[REDACTED]:5432"


def test_a_password_with_punctuation_before_a_held_value_that_is_the_host_is_masked_whole() -> None:
    # Crafted: the pass for a held value's mark where a host stands, as the one for a host with
    # dots, reads the same password (so the two pass sets show the same, #335).
    with holding(HeldSecrets(["nas"])):
        assert redact("u:hun$ter2x!@nas") == f"u:{EMAIL}"
        assert redact("u:hunter/2x@nas.example.com") == f"u:{EMAIL}"
        # The masker reads the host as the word it is, and the password as a credential's (#562).
        assert _by(HeldSecrets(["nas"]), "u:hun$ter2x!@nas") == "u:[REDACTED]"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # A package URL: a version is not a host, so a "/" is not part of a password.
        ("pkg:npm/foo@1.0.0", "pkg:npm/[REDACTED-EMAIL]"),
        ("pkg:pypi/requests@2.31.0", "pkg:pypi/[REDACTED-EMAIL]"),
        ("pkg:npm/foo@1.0.0-rc.1", "pkg:npm/[REDACTED-EMAIL]"),
        ("pkg:docker/library/postgres@16.2", "pkg:docker/library/[REDACTED-EMAIL]"),
        ("pkg:npm/foo!bar@1.0.0", "pkg:npm/foo![REDACTED-EMAIL]"),
        # A host that can be one: an IPv4 address, or a last label with a letter.
        ("user:hunter/2x@irc.example.net", "user:[REDACTED-EMAIL]"),
        ("user:p!w@192.0.2.1", "user:[REDACTED-EMAIL]"),
        ("user:p!w@db.example.com", "user:[REDACTED-EMAIL]"),
        ("user:p!w@db.1a", "user:[REDACTED-EMAIL]"),
        # A run of 64 characters or fewer in the old class, as on main; not one longer.
        ("pkg:npm/" + "a." * 31 + "b@1.0.0", "pkg:npm/[REDACTED-EMAIL]"),
        ("pkg:npm/" + "a." * 32 + "@1.0.0", "pkg:npm/[REDACTED-EMAIL]"),
        ("pkg:npm/" + "a." * 32 + "b@1.0.0", "pkg:npm/" + "a." * 32 + "b@1.0.0"),
        ("pkg:npm/" + "a." * 33 + "b@1.0.0", "pkg:npm/" + "a." * 33 + "b@1.0.0"),
    ],
)
def test_a_version_after_a_mark_is_read_as_on_main(value: str, now: str) -> None:
    for path, output in _paths(value).items():
        assert output == _expected(path, now), path


HASHES = [
    "sha-256",
    "sha1",
    "sha224",
    "sha256",
    "sha384",
    "sha512",
    "sha3-256",
    "md5",
    "blake3",
    "blake2b",
]


@pytest.mark.parametrize("name", HASHES)
def test_a_digest_cut_short_is_as_on_main(name: str) -> None:
    for value in (
        f"ghcr.io/x/y:latest@{name}:0123",
        f"{name}:12345@{name}:12345",
        f"image: app:1.2@{name.upper()}:12345",
    ):
        for path, output in _paths(value).items():
            assert output == _expected(path, value), (value, path)


def test_the_name_before_the_colon_stays() -> None:
    assert redact("app-user.1:hunter2x!tail@postgres:5432") == f"app-user.1:{EMAIL}:5432"


def test_a_mark_before_the_host_does_not_let_the_word_pass_show_a_port() -> None:
    # The pass for one word with a port runs after the one that masks what a mark lets run on from
    # an address (#212): out of that order it showed ":65535" after two markers.
    value = "john.smith@example.com@192.0.2.1user:hunter2x@nas:65535"
    with holding(HeldSecrets([PASSWORD])):
        assert redact(value) == EMAIL


def test_a_held_mark_in_the_password_is_masked_with_it() -> None:
    with holding(HeldSecrets([PASSWORD])):
        assert redact(f"user:{HELD_MARK}!tail@postgres:5432") == f"user:{EMAIL}:5432"
        assert redact(f"user:hun$ter{HELD_MARK}@localhost") == f"user:{EMAIL}"
        assert redact(f"user:{HELD_MARK}/x@db.example.com") == f"user:{EMAIL}"


# --- linear time --------------------------------------------------------------------------------

HOSTILE_SIZE = 250_000  # a quarter of a megabyte: four times that took 4 s more (#379)


def _rep(unit: str) -> str:
    return (unit * (HOSTILE_SIZE // len(unit) + 1))[:HOSTILE_SIZE]


HOSTILE = {
    "many colons": ":" * HOSTILE_SIZE,
    "a:": _rep("a:"),
    "colon and 255 marks": _rep(":" + "!" * 255),
    "colon and 300 marks": _rep(":" + "!" * 300),
    "colon, 255 marks and @": _rep(":" + "!" * 255 + "@"),
    "colon and one long run": ":" + "!" * HOSTILE_SIZE,
    "colon, one long run and @": ":" + "!" * HOSTILE_SIZE + "@",
    "many at": _rep("@"),
    ":a@": _rep(":a@"),
    ":!@": _rep(":!@"),
    "logins and a host": _rep("user:hunter2x!tail@postgres:5432 "),
    "logins and localhost": _rep("u:p@localhost"),
    "a word and a port": _rep("u:p@" + "w" * 60 + ":1234x "),
    "slashes": _rep(":/"),
    "hex and a slash": _rep(":abcdef0123456789abcdef/"),
    "%40": _rep("u:p%40"),
    "marks": _rep(":" + HELD_MARK + "!"),
    "marks and a host": _rep("a:b!@" + HELD_MARK + " "),
    "colons and at signs": _rep(":@"),
    "logins and a word host": _rep("u:Zq9xK3mV@nas "),
    "a password of letters": _rep(":" + "a" * 250 + "@"),
    "a password of digits": _rep(":" + "1" * 250 + "@"),
    "a mixed password and a host": _rep(":" + "Aa1" * 85 + "@w "),
}


@pytest.mark.timing
@pytest.mark.parametrize("name", list(HOSTILE))
def test_redaction_time_is_linear_on_hostile_text_of_250_kilobytes(name: str) -> None:
    value = HOSTILE[name]

    def run() -> None:
        with holding(HeldSecrets([PASSWORD])):
            redact(value, max_length=2 * HOSTILE_SIZE)

    # About 0.3 second here; a search that grows with the square of the text takes minutes.
    within(30.0, run)
