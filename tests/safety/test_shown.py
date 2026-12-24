"""What a service's settings show (#333, step 4b): the rules of ``mcparr.safety.shown``.

Yardsticks, in the words of the requirement: the default settings give what the masker gives; a
shown kind shows only runs the default hid as that kind; a credential is never shown, also where it
is an address, a user name or a host as well; a password before a shown address stays hidden; a
setting that cannot be used masks. The table over every service is in
``tests/test_masking_apply.py`` and the random oracle in ``tests/safety/test_shown_oracle.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext

import pytest

from mcparr.kinds.common import text, use_masker
from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.safety import shown
from mcparr.safety.fence import fence
from mcparr.safety.masker import Category, Declared, Literal, mask, mask_text
from mcparr.safety.redact import HeldSecrets, holding

use_masker("plex")
OFFERED = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK, V.FILE_PATH, V.TRACKER_NAME})
DEFAULT = frozenset({V.FILE_PATH, V.TRACKER_NAME})


def policy(*kinds: V, service: str = "plex", base: frozenset[V] = DEFAULT) -> MaskPolicy:
    return MaskPolicy({service: base | frozenset(kinds)}, {service: OFFERED})


@contextmanager
def under(
    pol: MaskPolicy | None, held: HeldSecrets | None = None, called: str = "plex"
) -> Iterator[None]:
    with (
        shown.calling(pol, called) if pol is not None else nullcontext(),
        holding(held) if held is not None else nullcontext(),
    ):
        yield


def masked(value: str, pol: MaskPolicy | None, held: HeldSecrets | None = None) -> str | None:
    with under(pol, held):
        return shown.seen("plex", value, None, lambda: mask_text(value))


# --- the default changes nothing ---------------------------------------------------------------

LINES = (
    "see 192.0.2.1:8080 and bob@example.com and 2001:db8::1",
    "user:hunter2x!tail@192.0.2.1 failed",
    "Missing root folder: /tv, see http://host.example.net/api/v3?apikey=abc123def456",
    "login admin with hunter2x! from 198.51.100.7",
    "X-Plex-Token:abc123def4567890",
)


@pytest.mark.parametrize("line", LINES)
def test_the_default_settings_give_what_the_masker_gives(line: str) -> None:
    held = HeldSecrets(["hunter2x!", "admin"], user_names=["admin"])
    with holding(held):
        expected = mask_text(line)
    for pol in (None, policy(), MaskPolicy(), policy(V.FILE_PATH)):
        # A policy that shows only what is shown by default, no policy, or one that knows no
        # service: no setting has anything to add, so the masker's answer is the answer.
        if pol is not None and pol.shown_for("plex") == DEFAULT:
            pol = MaskPolicy(pol.shown)  # a path is hidden only where the service offers one
        assert masked(line, pol, held) == expected


def test_a_path_is_hidden_only_where_the_service_offers_one_and_it_is_not_shown() -> None:
    line = "Missing root folder: /tv"
    assert masked(line, policy()) == line
    assert masked(line, policy(base=frozenset())) == "Missing root folder: [REDACTED]"
    assert masked(line, MaskPolicy({"plex": frozenset()})) == line  # the service offers none


# --- each kind shows only what the default hid as that kind -----------------------------------

TEXT = "a 192.0.2.1:80 b bob@example.com c 2001:db8::1 d"


def test_each_kind_shows_its_own_runs_and_no_other() -> None:
    plain = masked(TEXT, policy())
    assert plain == "a [REDACTED-IP]:80 b [REDACTED-EMAIL] c [REDACTED-IP] d"
    assert masked(TEXT, policy(V.ADDRESS)) == "a 192.0.2.1:80 b [REDACTED-EMAIL] c 2001:db8::1 d"
    assert masked(TEXT, policy(V.EMAIL)) == "a [REDACTED-IP]:80 b bob@example.com c [REDACTED-IP] d"
    assert masked(TEXT, policy(V.ADDRESS, V.EMAIL)) == TEXT
    assert masked(TEXT, policy(V.USER_NAME, V.IRC_NICK)) == plain


def test_a_held_user_name_is_shown_by_its_kind_and_a_credential_that_is_one_never() -> None:
    held = HeldSecrets(["hunter2x!", "admin", "root1"], user_names=["admin"])
    line = "admin and root1 and hunter2x!"
    assert masked(line, policy(), held) == "[REDACTED] and [REDACTED] and [REDACTED]"
    assert masked(line, policy(V.USER_NAME), held) == "admin and [REDACTED] and [REDACTED]"
    everything = policy(V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK)
    assert masked(line, everything, held) == "admin and [REDACTED] and [REDACTED]"


def test_a_value_held_as_a_user_name_and_as_a_credential_is_a_credential() -> None:
    held = HeldSecrets(["admin"], user_names=[])  # held as a password too: not only a user name
    shown_all = policy(V.USER_NAME, V.ADDRESS, V.EMAIL)
    assert masked("hi admin", shown_all, held) == "hi [REDACTED]"


def test_a_declared_value_of_a_shown_kind_is_shown_and_the_others_are_not() -> None:
    declared = Declared(
        (
            Literal("nas.example.net", Category.ADDRESS),
            Literal("bob", Category.USER_NAME),
            Literal("fake-key-0000", Category.CREDENTIAL),
        )
    )
    line = "nas.example.net bob fake-key-0000"
    with under(policy(V.ADDRESS)):
        got = shown.seen("plex", line, declared, lambda: mask(line, declared))
    assert got == "nas.example.net [REDACTED] [REDACTED]"
    with under(policy(V.ADDRESS, V.USER_NAME, V.EMAIL)):
        got = shown.seen("plex", line, declared, lambda: mask(line, declared))
    assert got == "nas.example.net bob [REDACTED]"


# --- a run is written back only if nothing of a hidden kind is in it ---------------------------

JSMITH = HeldSecrets(["jsmith", "admin"], user_names=["jsmith", "admin"])
KEY = HeldSecrets(["Zq9-fake-key-0000", "jsmith"], user_names=["jsmith"])
ADDRESS_NAME = HeldSecrets(["192.0.2.77"], user_names=["192.0.2.77"])
EMAIL_NAME = HeldSecrets(["bob@example.net"], user_names=["bob@example.net"])
NICK = Declared((Literal("QuillHarbor", Category.DISPLAY_NAME),))


@pytest.mark.parametrize(
    ("line", "kinds", "held", "wanted"),
    [
        # an address inside an email, a user name glued to one, a key glued to one
        ("the 203.0.113.40@example.com", (V.EMAIL,), None, "the [REDACTED-EMAIL]"),
        ("x%40192.0.2.5user:", (V.EMAIL, V.USER_NAME), None, "[REDACTED-EMAIL]:"),
        ("amy@example.com" + "jsmith", (V.EMAIL,), JSMITH, "[REDACTED-EMAIL]"),
        ("amy@example.comZq9-fake-key-0000", (V.EMAIL, V.ADDRESS, V.USER_NAME), KEY, None),
        ("bob@192.0.2.5", (V.EMAIL,), None, "[REDACTED-EMAIL]"),
        # a user name beside a shown run, in the same word
        ("jsmith@example.com", (V.EMAIL,), JSMITH, "[REDACTED-EMAIL]"),
        ("192.0.2.5jsmith", (V.ADDRESS,), JSMITH, "[REDACTED-IP]jsmith"),
        # a held user name that is an address or an email as well
        ("ip 192.0.2.77 up", (V.USER_NAME,), ADDRESS_NAME, "ip [REDACTED] up"),
        ("by bob@example.net", (V.USER_NAME,), EMAIL_NAME, "by [REDACTED]"),
        # what it is that is shown, when everything in the word is of a shown kind
        ("mail bob@example.com", (V.EMAIL,), None, "mail bob@example.com"),
        ("at 192.0.2.5:80 up", (V.ADDRESS,), None, "at 192.0.2.5:80 up"),
        ("user jsmith up", (V.USER_NAME,), JSMITH, "user jsmith up"),
        ("amy@192.0.2.5", (V.EMAIL, V.ADDRESS), None, "amy@192.0.2.5"),
        ("jsmith@example.com", (V.EMAIL, V.USER_NAME), JSMITH, "jsmith@example.com"),
        ("by 192.0.2.77", (V.ADDRESS, V.USER_NAME), ADDRESS_NAME, "by 192.0.2.77"),
    ],
)
def test_a_run_is_written_back_only_with_no_value_of_a_hidden_kind_in_its_word(
    line: str, kinds: tuple[V, ...], held: HeldSecrets | None, wanted: str | None
) -> None:
    got = masked(line, policy(*kinds), held)
    if wanted is None:
        assert got is not None
        assert "Zq9-fake-key-0000" not in got
        assert "[REDACTED" in got
    else:
        assert got == wanted


@pytest.mark.parametrize(
    "line",
    [
        "token=jsmith%40password=JSMITH",
        "key=JSMITH@JSMITH",
        "token=jsmith:jsmith",
        "key=admin_http://jsmith",
        "user:apikey=JSMITH_admin",
    ],
)
def test_a_run_that_is_more_than_user_names_is_not_written_back(line: str) -> None:
    # the masker hid all of it as the value of a credential's name; only its user names are spans
    assert masked(line, policy(V.USER_NAME), JSMITH) == masked(line, policy(), JSMITH)


@pytest.mark.parametrize("address", ["1::", "2001:db8::", "2001:db8::%eth0"])
def test_an_address_the_word_check_does_not_read_is_still_one_by_its_kind(address: str) -> None:
    line = f"mail bob@example.com bind {address} ok"
    assert masked(line, policy(V.EMAIL)) == "mail bob@example.com bind [REDACTED-IP] ok"


@pytest.mark.parametrize(
    "line",
    ["amy@mail.example.org" + "amy@198.51.100.22", "amy%40mail.example.org" + "amy@192.0.2.11"],
)
def test_an_email_the_last_step_reads_as_a_password_before_an_address_stays_hidden(
    line: str,
) -> None:
    everything = policy(V.ADDRESS, V.EMAIL, V.USER_NAME)
    assert masked(line, everything) == masked(line, policy(V.ADDRESS))
    assert "amy" not in (masked(line, everything) or "")


def test_a_layout_with_more_markers_than_runs_leaves_the_default_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = shown._laid  # type: ignore[attr-defined]

    def extra(text: str, answer: str, *, certain: bool = False) -> object:
        runs = real(text, answer, certain=certain)
        return None if runs is None else [*runs, (0, 0, ("[REDACTED]",))]

    monkeypatch.setattr(shown, "_laid", extra)
    line = "mail bob@example.com at 192.0.2.5"
    assert masked(line, policy(V.EMAIL, V.ADDRESS)) == masked(line, policy())


def test_a_declared_value_of_a_hidden_kind_in_a_shown_run_keeps_it_hidden() -> None:
    line = "amy@example.com" + "QuillHarbor"
    with under(policy(V.EMAIL)):
        got = shown.seen("plex", line, NICK, lambda: mask(line, NICK))
    assert got == "[REDACTED-EMAIL]"
    with under(policy(V.EMAIL)):
        got = shown.seen("plex", "amy@example.com", NICK, lambda: mask("amy@example.com", NICK))
    assert got == "amy@example.com"


def test_a_run_beside_a_shown_one_that_stays_hidden_does_not_hide_it() -> None:
    got = masked("bob@example.com from 192.0.2.5 and 192.0.2.6", policy(V.EMAIL), None)
    assert got == "bob@example.com from [REDACTED-IP] and [REDACTED-IP]"


# --- a credential is never shown ---------------------------------------------------------------


def test_a_credential_that_looks_like_an_address_or_an_email_is_not_shown() -> None:
    held = HeldSecrets(["192.0.2.77", "bob@example.com", "2001:db8::77"])
    everything = policy(V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK)
    for line in (
        "from 192.0.2.77 and 192.0.2.78",
        "mail bob@example.com and amy@example.com",
        "v6 2001:db8::77 and 2001:db8::78",
        "192.0.2.77:80 [2001:db8::77]:80 bob%40example.com",
    ):
        got = masked(line, everything, held) or ""
        for secret in ("192.0.2.77", "bob@example.com", "2001:db8::77", "bob%40example.com"):
            assert secret not in got, (line, got)
    assert (
        masked("from 192.0.2.77 and 192.0.2.78", everything, held)
        == "from [REDACTED] and 192.0.2.78"
    )


def test_a_password_before_a_shown_address_or_email_stays_hidden() -> None:
    line = "user:hunter2x!tail@192.0.2.1 failed"
    wanted = "user:[REDACTED-EMAIL] failed"
    for kinds in ((V.ADDRESS,), (V.EMAIL,), (V.ADDRESS, V.EMAIL)):
        got = masked(line, policy(*kinds)) or ""
        assert "hunter2x" not in got, (kinds, got)
        assert got == wanted, (kinds, got)
    for line in (
        "user:hunter2x!@192.0.2.1 failed",
        "user:hunter2x!tail@[2001:db8::1]:80 failed",
        "http://u:hunter2x!@192.0.2.1/x",
    ):
        got = masked(line, policy(V.ADDRESS, V.EMAIL)) or ""
        assert "hunter2x" not in got, (line, got)


@pytest.mark.parametrize(
    ("line", "wanted"),
    [
        ("mailto:bob@example.com", "mailto:bob@example.com"),
        ("MAILTO:bob@example.com?subject=x", "MAILTO:bob@example.com?subject=x"),
        ("write mailto:bob@example.com now", "write mailto:bob@example.com now"),
        # A word that is not the scheme before it is a login, with the password in it.
        ("user:hunter2x@example.com", "user:[REDACTED-EMAIL]"),
        ("mailto:hunter2x:bob@example.com", "mailto:hunter2x:[REDACTED-EMAIL]"),
    ],
)
def test_a_mailto_link_shows_its_email_and_a_login_that_looks_like_one_does_not(
    line: str, wanted: str
) -> None:
    assert masked(line, policy(V.EMAIL)) == wanted


def test_a_run_beside_a_credential_is_not_one_value_and_stays_hidden() -> None:
    held = HeldSecrets(["tokn"], user_names=[])
    # the held value ends the address: one run, two kinds
    got = masked("x 192.0.2.1tokn y", policy(V.ADDRESS), held) or ""
    assert "tokn" not in got


@pytest.mark.parametrize(
    "beside",
    [
        "amy%2540example.com",  # read once, an email written percent-encoded
        "amy&#64;example.com",
        "amy&#x40;example.com",
        "amy&commat;example.com",
    ],
)
def test_a_run_beside_an_email_written_encoded_stays_hidden(beside: str) -> None:
    """The word is read as written, percent-decoded and with its HTML references read, as the
    redactor reads an email: a run is not written back beside one that the default did not see."""
    for line in (f"192.0.2.1{beside}", f"{beside}192.0.2.1", f"x{beside}:192.0.2.1"):
        got = masked(line, policy(V.ADDRESS)) or ""
        assert "192.0.2.1" not in got, (line, got)
    # with a space between, the address is a word of its own and is written back
    assert masked(f"192.0.2.1 {beside}", policy(V.ADDRESS)) == f"192.0.2.1 {beside}"


def _cost(line: str, held: HeldSecrets) -> float:
    import time

    everything = policy(V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK)
    best = float("inf")
    for _ in range(3):
        start = time.process_time()
        masked(line, everything, held)
        best = min(best, time.process_time() - start)
    return best


GROWTH: dict[str, Callable[[int], str]] = {
    "runs in one word": lambda n: ",".join(f"192.0.2.{i % 250 + 1}" for i in range(n)),
    "runs with spaces": lambda n: " ".join(f"192.0.2.{i % 250 + 1}" for i in range(n)),
    "many words": lambda n: " ".join(f"word{i} jsmith bob@example.com" for i in range(n)),
    "one long word": lambda n: "x" * (n * 60) + "192.0.2.9" + "y" * (n * 60),
    "emails in one word": lambda n: ",".join(f"a{i}@example.com" for i in range(n)),
}


@pytest.mark.timing
@pytest.mark.parametrize("kind", sorted(GROWTH))
def test_the_work_grows_with_the_text_not_with_the_runs_in_it(kind: str) -> None:
    """Four times the text costs about four times the work (quadratic work would cost sixteen):
    the bar is eight, and a word of a megabyte is read in seconds."""
    held = HeldSecrets(["hunter2x!"], user_names=["jsmith"])
    small, large = _cost(GROWTH[kind](2_000), held), _cost(GROWTH[kind](8_000), held)
    assert large < 8 * max(small, 0.01), (small, large)
    assert large < 5


@pytest.mark.parametrize("name", ['"a"', "-bob-", "(me)", "[x1]"])
def test_a_declared_name_in_punctuation_is_found_glued_to_a_letter(name: str) -> None:
    declared = Declared(literals=(Literal(name, Category.DISPLAY_NAME),))
    for line in (f"say {name} now", f"x{name}y", f"{name}y", f"x{name}"):
        assert name not in (mask(line, declared) or ""), line
    # a word that only looks like one is still read as a word
    plain = Declared(literals=(Literal("bob", Category.DISPLAY_NAME),))
    assert mask("bobby and -bob-", plain) == "bobby and -[REDACTED]-"


def test_a_layout_that_cannot_be_read_leaves_the_default_answer() -> None:
    line = "x \u200b192.0.2.1 y"  # an invisible character: coordinates differ, nothing is restored
    assert masked(line, policy(V.ADDRESS)) == masked(line, policy())


def test_an_error_and_a_result_hold_no_credential_whatever_is_shown() -> None:
    held = HeldSecrets(["fake-key-0000"], user_names=[])
    everything = policy(V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK)
    got = masked("key fake-key-0000 at 192.0.2.5 for a@example.com", everything, held)
    assert got == "key [REDACTED] at 192.0.2.5 for a@example.com"


# --- file paths in free text ---------------------------------------------------------------------

PATHS = (
    ("Missing root folder: /tv", "Missing root folder: [REDACTED]"),
    ("Missing root folder: /tv/Show (2020)/S01", "Missing root folder: [REDACTED]"),
    # A letter without case begins a word of the path, as a capital does (#418).
    (
        "Missing root folder: /movies/\u65e5\u672c \u6620\u753b [Archiv]",
        "Missing root folder: [REDACTED]",
    ),
    ("Missing root folder: /movies/\ud55c\uad6d \uc601\ud654", "Missing root folder: [REDACTED]"),
    (
        "Missing root folder: /tv/\u0645\u0633\u0644\u0633\u0644 \u0642\u062f\u064a\u0645",
        "Missing root folder: [REDACTED]",
    ),
    (
        "Missing root folder: /tv/\u05e1\u05d3\u05e8\u05d4 \u05d9\u05e9\u05e0\u05d4",
        "Missing root folder: [REDACTED]",
    ),
    (
        "Missing root folder: /tv/\u041a\u0438\u043d\u043e \u0421\u0442\u0430\u0440",
        "Missing root folder: [REDACTED]",
    ),
    # Georgian is lower case for Python, but its letters have no capital in writing.
    (
        "Missing root folder: /media/\u10eb\u10d5\u10d4\u10da\u10d8 "
        "\u10e4\u10d8\u10da\u10db\u10d4\u10d1\u10d8 [\u10d0\u10e0\u10e5\u10d8\u10d5\u10d8]",
        "Missing root folder: [REDACTED]",
    ),
    # Thai has no capitals either.
    (
        "Missing root folder: /tv/\u0e0b\u0e35\u0e23\u0e35\u0e2a\u0e4c \u0e40\u0e01\u0e48\u0e32",
        "Missing root folder: [REDACTED]",
    ),
    # A bracket of any script begins one: lenticular, corner and full-width.
    (
        "Missing root folder: /tv/\u65e5\u672c \u3010\u6620\u753b\u3011",
        "Missing root folder: [REDACTED]",
    ),
    (
        "Missing root folder: /tv/\u65e5\u672c \u300c\u6620\u753b\u300d \uff08\u65e7\uff09",
        "Missing root folder: [REDACTED]",
    ),
    ("Missing root folder: /tv/Show (2020) {tvdb-1} [x]", "Missing root folder: [REDACTED]"),
    # A digit begins a word of a name, a mark that is no letter or digit does not.
    ("/tv/Show 2020 is gone", "[REDACTED] is gone"),
    ("/tv/Show - more ok", "[REDACTED] - more ok"),
    ("/tv/Show \u2014 more ok", "[REDACTED] \u2014 more ok"),
    # A word in small letters still ends it, in any script that has them.
    ("/movies/\u65e5\u672c not found", "[REDACTED] not found"),
    (
        "/tv/\u041a\u0438\u043d\u043e \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u043e",
        "[REDACTED] \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u043e",
    ),
    ("in C:\\media\\tv, then D:/x/y.", "in [REDACTED], then [REDACTED]."),
    ("share \\\\nas\\media\\tv ok", "share [REDACTED] ok"),
    ("home ~/media/x and ~/y", "home [REDACTED] and [REDACTED]"),
    ('{"path": "/mnt/a b"}', '{"path": "[REDACTED]"}'),
    ("at /a:/b", "at [REDACTED]"),
    # a path with spaces in its names: through its directories and its file name
    ("/mnt/media/tv/Show Name/S01E01.mkv failed", "[REDACTED] failed"),
    ("/mnt/media/tv/Show Name/My Show S01E01.mkv, retry", "[REDACTED], retry"),
    ("Missing: /tv/Show Name is gone", "Missing: [REDACTED] is gone"),
    ("in C:\\Media\\TV Shows\\My Show\\S01E01.mkv failed", "in [REDACTED] failed"),
    ("share \\\\nas\\media\\TV Shows\\x.mkv ok", "share [REDACTED] ok"),
    # a quoted path to its quote, with what the quote opens it for
    ('read "/mnt/a b/c d.mkv" now', 'read "[REDACTED]" now'),
    ("read '/mnt/a b' now", "read '[REDACTED]' now"),
    ("read `C:\\a b\\c` now", "read `[REDACTED]` now"),
    # more shapes: slashes for a UNC path, a file URL, a path written percent-encoded
    ("at //nas/share/x ok", "at [REDACTED] ok"),
    ("at file:///mnt/x ok", "at [REDACTED] ok"),
    ("at %2Fmnt%2Fmedia ok", "at [REDACTED] ok"),
    ("a /tv and /movies roots", "a [REDACTED] and [REDACTED] roots"),
    # a comma, a semicolon, a brace, a bracket, an apostrophe and a space in a directory's name
    ("/data/tv/Show, The/x.mkv failed", "[REDACTED] failed"),
    ("/data/tv/Show; The/x.mkv failed", "[REDACTED] failed"),
    ("/movies/{imdb-tt1} Film/x.mkv ok", "[REDACTED] ok"),
    ("/tv/Show [2020] Name/x.mkv ok", "[REDACTED] ok"),
    ("/tv/It's Time/x.mkv ok", "[REDACTED] ok"),
    ("/tv/It's Time ok", "[REDACTED] ok"),
    ("/tv/Show (2020) is gone", "[REDACTED] is gone"),
    # a Windows path written for JSON, with each backslash doubled
    ("C:\\\\Media\\\\TV\\\\x.mkv ok", "[REDACTED] ok"),
    ("\\\\\\\\nas\\\\share\\\\x ok", "[REDACTED] ok"),
    # what a word of its own closes is not the path's
    ("see (/tv) and [/movies] and {/x}", "see ([REDACTED]) and [[REDACTED]] and {[REDACTED]}"),
    ("Roots: /tv, /movies.", "Roots: [REDACTED], [REDACTED]."),
    ("path:/data/x", "path:[REDACTED]"),
    ("opened '/tv/It's Time/x.mkv' ok", "opened '[REDACTED]' ok"),
    ('{"path":"C:\\\\Media\\\\x"}', '{"path":"[REDACTED]"}'),
)
KEPT = (
    "GET /api/v3/system/status",
    "POST /api/v1/command and DELETE /queue/5",
    "GET http://host.example.net/api/v3/queue",
    "a fraction 3/4 and a date 2026/12/22 and 192.0.2.0/24",
    "a lone / and and/or and ~ and C:",
    "ratio 1/2 mb/s",
    "relative media/tv/x stays",
    "a // comment and http://a//b and a//b",
    "it's fine, 'ok' and \"quoted\"",
)


@pytest.mark.parametrize(("line", "wanted"), PATHS)
def test_a_path_is_found_by_its_shape(line: str, wanted: str) -> None:
    assert shown.hide_paths(line) == wanted


@pytest.mark.parametrize("line", KEPT)
def test_a_text_that_is_not_a_path_is_kept(line: str) -> None:
    assert shown.hide_paths(line) == line


def test_a_marker_inside_a_path_goes_with_it_and_the_others_stay() -> None:
    assert shown.hide_paths("[REDACTED-IP] at /data/[REDACTED]/x and [REDACTED-EMAIL]") == (
        "[REDACTED-IP] at [REDACTED] and [REDACTED-EMAIL]"
    )


def test_a_text_that_holds_every_stand_in_character_is_masked_whole() -> None:
    assert shown.hide_paths("\ue000\ue001\ue002\ue003 /tv") == "[REDACTED]"


# --- fields an app fills from a fixed list -----------------------------------------------------


def test_a_fixed_field_with_an_address_in_it_follows_the_address_setting() -> None:
    assert shown.fixed("192.0.2.5") is None  # no call: the default masks
    assert shown.fixed("1.5 Mbps 480p") == "1.5 Mbps 480p"
    assert shown.fixed("12:30:45") == "12:30:45"
    assert shown.fixed(None) is None
    for pol, wanted in ((policy(), None), (policy(V.ADDRESS), "plex://192.0.2.5/x")):
        with under(pol):
            assert shown.fixed("plex://192.0.2.5/x") == wanted
    with under(policy(V.EMAIL)):
        assert shown.fixed("2001:db8::5") is None


# --- the call's snapshot, the service called, and the line ----------------------------------------


def test_the_service_called_decides_not_the_name_a_text_carries() -> None:
    use_masker("sonarr")
    pol = MaskPolicy(
        {"seerr": DEFAULT | {V.ADDRESS}, "sonarr": DEFAULT}, {"seerr": OFFERED, "sonarr": OFFERED}
    )
    with shown.calling(pol, "seerr"):
        got = text("sonarr", "title", "Show at 192.0.2.9")
    assert got == fence("sonarr", "title", "Show at 192.0.2.9")
    with shown.calling(pol, "sonarr"):
        got = text("seerr", "x", "Show at 192.0.2.9")
    assert got == fence("seerr", "x", "Show at [REDACTED-IP]")


def test_a_call_keeps_the_policy_it_began_with() -> None:
    first, second = policy(V.ADDRESS), policy()
    with shown.calling(first, "plex"):
        before = masked("ip 192.0.2.1", None)  # outside `under`: read the call's policy
        with holding(HeldSecrets([])):
            assert shown.current_setting().restore  # nothing a reload does changes this
        after = shown.seen("plex", "ip 192.0.2.1", None, lambda: mask_text("ip 192.0.2.1"))
    assert before == after == "ip 192.0.2.1"
    with shown.calling(second, "plex"):
        assert shown.seen("plex", "ip 192.0.2.1", None, lambda: mask_text("ip 192.0.2.1")) == (
            "ip [REDACTED-IP]"
        )


def test_the_line_and_the_record_name_only_kinds_shown_beyond_the_default() -> None:
    assert shown.kinds_line() is None
    with shown.calling(policy(), "plex"):
        assert shown.kinds_line() is None
    with shown.calling(policy(V.EMAIL, V.ADDRESS), "plex"):
        assert shown.kinds_line() == "Kinds shown: address, email"
    assert shown.kinds_recorded(policy(V.EMAIL, V.ADDRESS), "plex") == "address,email"
    assert shown.kinds_recorded(policy(), "plex") is None
    assert shown.kinds_recorded(policy(V.EMAIL), None) is None
    assert shown.kinds_recorded(policy(V.EMAIL), "stack") is None
    never = " ".join(("enable", "change", "setting", "ask")).split()
    with shown.calling(policy(V.EMAIL, V.ADDRESS, V.USER_NAME, V.IRC_NICK), "plex"):
        line = shown.kinds_line() or ""
    assert not any(word in line for word in never)


def test_the_result_check_leaves_out_a_user_name_only_where_it_is_shown() -> None:
    held = HeldSecrets(["admin", "key-0000-abcd"], user_names=["admin"])
    with shown.calling(policy(V.USER_NAME), "plex"):
        assert shown.checked_for(held).values == ("key-0000-abcd",)
    with shown.calling(policy(V.ADDRESS), "plex"):
        assert shown.checked_for(held) is held
    assert shown.checked_for(held) is held
