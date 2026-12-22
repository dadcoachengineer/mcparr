"""An "&" in a secret's value is masked with it, and ends the value only where a next parameter
starts (#364).

``password=a&b`` is a password of three characters, and ``password=a&user=x`` is a password and
the next parameter. The value ends at a name and an ``=`` (or ``%3D``), at an HTML reference
(``&amp;`` between parameters in markup), and at each character that ended it before: white space,
``;``, ``,``, a quote, ``#`` and ``%26`` or ``%3B``. f2c9936's output, which ``redact_as_before``
gives, still ends it at every "&".

The yardstick for "nothing worse" is main (edff057): ``data/redact_ampersand_main_edff057.json``
holds what ``redact()``, ``text()``, ``message()`` and the masker gave for 483 lines (a query, a
form body, a connection string, an ``.env`` line, a Compose file, a shell command, JSON, a log of
a failed login, HTML with ``&amp;``), with no value held and with a password and a user name held.
No output now shows a character that main's output for the line hid. The lines leave out a form:
a value that is only percent-encoded (``%26``), a password with an "&" in a URL's user information
(#357), and a text over the redactor's length.
"""

from __future__ import annotations

import html
import json
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mcparr.kinds.common import message, text
from mcparr.safety import redact as redact_module
from mcparr.safety.masker import Category, Declared, Literal
from mcparr.safety.redact import (
    TRUNCATED,
    HeldSecrets,
    _characters,
    holding,
    redact,
    redact_as_before,
    redact_strict,
)
from safety.shapes_fuzz import HELD

_ROWS: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "data" / "redact_ampersand_main_edff057.json").read_text("utf-8")
)
_HELD = {"fake&heldpass9999": "credential", "alice": "user_name"}
_FENCE = ("<<untrusted:tool.field>>", "<</>>")


def _unfenced(value: str | None) -> str:
    assert value is not None
    return html.unescape(value.replace(_FENCE[0], "").replace(_FENCE[1], ""))


def _both(name: str, shown: str) -> str:
    return shown if name == "redact" else _unfenced(shown)


def _all(line: str, *, held: bool) -> dict[str, str]:
    """The four ways text is masked, as the comparison tool runs them."""
    secrets = HeldSecrets(list(_HELD), user_names=["alice"]) if held else None
    declared = Declared(tuple(Literal(v, Category(k)) for v, k in _HELD.items()) if held else ())
    with holding(secrets) if secrets is not None else nullcontext():
        return {
            "redact": redact(line),
            "text": text("tool", "field", line) or "",
            "message": message("tool", "field", line) or "",
            "masker": text("tool", "field", line, declared=declared) or "",
        }


# --- the table: what redact() gives (no value held) --------------------------------------------
_REDACTED = "[REDACTED]"
_VALUE = [
    # The value runs on through an "&", up to the end of the text or a character that ends it.
    ("password=a&b", f"password={_REDACTED}"),
    ("password=fake&pass0000", f"password={_REDACTED}"),
    ("password=abc&def&ghi", f"password={_REDACTED}"),
    ("password=a&&b", f"password={_REDACTED}"),
    ("password=a&&&b", f"password={_REDACTED}"),
    ("password=a&", f"password={_REDACTED}"),
    ("password=&&", f"password={_REDACTED}"),
    ("password=&fake0000", f"password={_REDACTED}"),
    ("PASSWORD=A&B&C", f"PASSWORD={_REDACTED}"),
    ("myapp.password=a&b&c", f"myapp.password={_REDACTED}"),
    ("password: a&b", f"password: {_REDACTED}"),
    ("password :a&b", f"password :{_REDACTED}"),
    ("password = a&b", f"password = {_REDACTED}"),
    ("token=Bearer a&b", f"token={_REDACTED}"),
    ("api_key=Basic YQ&b", f"api_key={_REDACTED}"),
    ("?apikey=fake&pass0000", f"?apikey={_REDACTED}"),
    ("X-Plex-Token=a&b", f"X-Plex-Token={_REDACTED}"),
    ("SONARR__AUTH__APIKEY=a&b", f"SONARR__AUTH__APIKEY={_REDACTED}"),
    ("secret=aaa\u200b&b", f"secret={_REDACTED}"),
    # A quoted value is read as it was.
    ('{"password": "a&b", "x": "y"}', f'{{"password": {_REDACTED}, "x": "y"}}'),
    ("export TOKEN='a&b' && ./run.sh", f"export TOKEN={_REDACTED} && ./run.sh"),
    ("token='a&b'&x=1", f"token={_REDACTED}&x=1"),
]
_NEXT_PARAMETER = [
    # The value ends where a name and "=" follow, as on main.
    ("password=abc&user=x", f"password={_REDACTED}&user=x"),
    ("?token=abc&page=2", f"?token={_REDACTED}&page=2"),
    ("password=abc&user%3Dx", f"password={_REDACTED}&user%3Dx"),
    ("password=abc&user%3dx", f"password={_REDACTED}&user%3dx"),
    ("password=abc&a=", f"password={_REDACTED}&a="),
    ("password=abc&_x=1", f"password={_REDACTED}&_x=1"),
    ("password=abc&1=1", f"password={_REDACTED}&1=1"),
    ("password=abc&b-c.d_e=f", f"password={_REDACTED}&b-c.d_e=f"),
    ("password=abc&=1", f"password={_REDACTED}"),  # no name: not a next parameter
    ("password=abc&&b=2", f"password={_REDACTED}&b=2"),
    ("password=abc&&&b=2", f"password={_REDACTED}&b=2"),
    # An "&" in the value, then a next parameter.
    ("password=a&b&user=x", f"password={_REDACTED}&user=x"),
    ("password=a&&b&user=x", f"password={_REDACTED}&user=x"),
    ("user=x&password=abc&def&ghi&remember=1", f"user=x&password={_REDACTED}&remember=1"),
    (
        "GET /login?token=fake&pass0000&page=2 HTTP/1.1",
        f"GET /login?token={_REDACTED}&page=2 HTTP/1.1",
    ),
    ("password=a&b=c", f"password={_REDACTED}&b=c"),  # a known limit: a next parameter
    ("password=a&b&c=d", f"password={_REDACTED}&c=d"),
    # A name of 128 characters is a name; a longer run is not, so it is part of the value.
    ("password=a&" + "n" * 128 + "=c", f"password={_REDACTED}&" + "n" * 128 + "=c"),
    ("password=a&" + "n" * 129 + "=c", f"password={_REDACTED}"),
    # A name is any run that holds no value character or separator: brackets, a dollar sign,
    # a percent-encoded bracket, a slash, another script.
    ("password=a&filter[x]=1", f"password={_REDACTED}&filter[x]=1"),
    ("password=a&b&columns[0][data]=1", f"password={_REDACTED}&columns[0][data]=1"),
    ("password=a&items[]=1", f"password={_REDACTED}&items[]=1"),
    ("password=a&$filter=x", f"password={_REDACTED}&$filter=x"),
    ("password=a&user%5Bname%5D=x", f"password={_REDACTED}&user%5Bname%5D=x"),
    ("password=a&A/B=1", f"password={_REDACTED}&A/B=1"),
    ("password=a&\u540d\u524d=1", f"password={_REDACTED}&\u540d\u524d=1"),
    # A word that a later pass reads past the value's end ends the value.
    (
        "token=k1&Bearer abc123def password=Tr0ub4dor&3xyz",
        f"token={_REDACTED}&Bearer {_REDACTED} password={_REDACTED}",
    ),
    ("password=a&&Bearer abc123def", f"password={_REDACTED}&Bearer {_REDACTED}"),
    ("password=a&Authorization: x", f"password={_REDACTED}&Authorization: {_REDACTED}"),
    # A reference with 7 digits ends the value, one with 8 does not; hex 6 digits, 7 digits.
    ("password=a&#1234567;b", f"password={_REDACTED}&#1234567;b"),
    ("password=a&#12345678;b", f"password={_REDACTED}#12345678;b"),
    ("password=a&#x10FFFF;b", f"password={_REDACTED}&#x10FFFF;b"),
    ("password=a&#x1234567;b", f"password={_REDACTED}#x1234567;b"),
    # A next parameter that is a secret is masked as one.
    ("password=a&b&token=c&d", f"password={_REDACTED}&token={_REDACTED}"),
    ("password=a&b&token=c", f"password={_REDACTED}&token={_REDACTED}"),
    ("secret=a&b&secret=c&d", f"secret={_REDACTED}&secret={_REDACTED}"),
    ("token=abc&page=2&api_key=fake-key-0000", f"token={_REDACTED}&page=2&api_key={_REDACTED}"),
    # Accepted: an ending with no "=" is hidden with the value.
    ("password=fake&pass0000&flag", f"password={_REDACTED}"),
    ("password=abc&x", f"password={_REDACTED}"),
]
_REFERENCES = [
    # An HTML reference ends the value, as the "&" did.
    ("password=a&amp;b", f"password={_REDACTED}&amp;b"),
    ("password=a&amp;&amp;b", f"password={_REDACTED}&amp;&amp;b"),
    ("token=a&lt;b", f"token={_REDACTED}&lt;b"),
    ("token=a&gt;", f"token={_REDACTED}&gt;"),
    ("token=a&quot;b", f"token={_REDACTED}&quot;b"),
    ("token=a&apos;b", f"token={_REDACTED}&apos;b"),
    ("token=a&nbsp;b", f"token={_REDACTED}&nbsp;b"),
    ("token=a&#38;b", f"token={_REDACTED}&#38;b"),
    ("token=a&#x26;b", f"token={_REDACTED}&#x26;b"),
    (
        '<a href="?x=1&amp;password=abc&amp;page=2">',
        f'<a href="?x=1&amp;password={_REDACTED}&amp;page=2">',
    ),
    (
        '<a href="?user=x&amp;apikey=a&b&amp;next=1">',
        f'<a href="?user=x&amp;apikey={_REDACTED}&amp;next=1">',
    ),
    # Not a reference: a name that markup does not use, no ";", or no number.
    ("password=a&ampx;b", f"password={_REDACTED};b"),
    ("password=a&amp", f"password={_REDACTED}"),
    ("password=a&#;b", f"password={_REDACTED}#;b"),
    ("password=a&#38", f"password={_REDACTED}#38"),
    ("Server=h;Password=a&b&flag;Encrypt=true", f"Server=h;Password={_REDACTED};Encrypt=true"),
]
# Each character that ended a value before ends it now, after an "&".
_ENDS = [
    (f"password=a&b{end}tail", f"password={_REDACTED}{end}tail")
    for end in (" ", "\t", ";", ",", '"', "'", "#", "%26", "%3B", "%3b")
]
_SHELL = [
    ("a=1 && b=2", "a=1 && b=2"),
    ("ls && password=abc && echo done", f"ls && password={_REDACTED} && echo done"),
    ("password=abc && echo done", f"password={_REDACTED} && echo done"),
    ("password=abc &", f"password={_REDACTED} &"),
    ("rm -rf x & token=a&b", f"rm -rf x & token={_REDACTED}"),
    ("Tom & Jerry password=abc", f"Tom & Jerry password={_REDACTED}"),
]
_NOT_SECRETS = [
    ("monkey=a&b", "monkey=a&b"),
    ("ratingKey=12&type=movie", "ratingKey=12&type=movie"),
    ("session_key=a&b", "session_key=a&b"),
    ("keyboard=a&b", "keyboard=a&b"),
    ("pass=a&b", "pass=a&b"),
    ("page=2&size=10", "page=2&size=10"),
    ("a&b&c", "a&b&c"),
]
_TABLE = [*_VALUE, *_NEXT_PARAMETER, *_REFERENCES, *_ENDS, *_SHELL, *_NOT_SECRETS]


@pytest.mark.parametrize(("line", "expected"), _TABLE)
def test_redact_masks_a_value_with_an_ampersand_to_where_a_next_parameter_starts(
    line: str, expected: str
) -> None:
    assert redact(line) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [row for row in _TABLE if _REDACTED in row[1]],
)
def test_text_message_and_the_masker_give_what_redact_gives(line: str, expected: str) -> None:
    for name, shown in _all(line, held=False).items():
        assert _both(name, shown) == expected.replace("\t", " " if name != "redact" else "\t"), name


def test_a_line_break_ends_the_value_and_the_fence_writes_it_as_a_space() -> None:
    assert redact("password=a&b\npage=2") == f"password={_REDACTED}\npage=2"
    assert _unfenced(text("tool", "field", "password=a&b\npage=2")) == (
        f"password={_REDACTED} page=2"
    )


def test_the_older_output_still_ends_the_value_at_every_ampersand() -> None:
    # redact_as_before is f2c9936's output, the bound for every text and for the kinds that
    # check their own output against it: it does not change (#364).
    assert redact_as_before("password=a&b&user=x") == f"password={_REDACTED}&b&user=x"
    assert redact_as_before("password=a&&b") == f"password={_REDACTED}&&b"
    assert redact_as_before("token=&fake0000") == "token=&fake0000"


# --- a session cookie, a held value, and what a later pass masks -------------------------------
def test_a_session_cookie_with_an_ampersand_is_masked_with_its_name() -> None:
    # redact() leaves this cookie as main does (a known gap: the masker hides it, below).
    assert (
        redact("QBT_SID_8080=fake&pass0000&user=alice") == "QBT_SID_8080=fake&pass0000&user=alice"
    )
    assert redact("QBT_SID_8080=a&&b") == "QBT_SID_8080=a&&b"


def test_a_value_that_runs_into_a_held_value_is_masked_to_its_end() -> None:
    with holding(HeldSecrets(list(_HELD), user_names=["alice"])):
        assert redact("token=a&fake&heldpass9999") == f"token={_REDACTED}&{_REDACTED}"
        assert redact("fake&heldpass9999&password=a&b") == f"{_REDACTED}&password={_REDACTED}"
        assert redact("password=a&b&user=alice&x=1") == f"password={_REDACTED}&user={_REDACTED}&x=1"


def test_a_value_that_runs_on_past_an_ampersand_shows_nothing_main_hid() -> None:
    # The value takes in "/Bearer", so no Bearer pass masks "198.51.100.7-": the "-" would show
    # where main masked it with the Bearer value. The output is main's.
    line = "apikey: a&b@c.example/Bearer 198.51.100.7-"
    main = f"apikey: {_REDACTED}&b@c.example/Bearer {_REDACTED}"
    shown = redact(line)
    assert not _characters(shown) - _characters(main)


# Texts found by a search of seeded ones (60,000 each, two seeds), each of which a break of one
# rule changes, with the values held that ``shapes_fuzz`` holds. They are what main gives. The
# first two are a session cookie after a ":" or "=" and an "&": where the cookie pass reads a
# value past the "&" with a held value's mark in the text, it shows what the older reading hid.
# The next two are a value that runs past an "&" and would show a piece that f2c9936 hid, so
# f2c9936's reading is given.
_HELD_SEARCH = [
    (
        "QBT_SID_8080:&-a2001:db8::1Bearer 192.0.2.1198.51.100.7jsmith",
        "QBT_SID_8080:&-a[REDACTED]Bearer [REDACTED]",
    ),
    (
        "qbt_sid_1:&&jsmithTok3nValue9a192.0.2.1Bearer hunter2xhunter2x-",
        "qbt_sid_1:&&jsmith[REDACTED]a[REDACTED]Bearer [REDACTED]",
    ),
    (
        "sid_1:&hunter2xAuthorization: .example&&x=1/example.com",
        "sid_1:&[REDACTED]Authorization: [REDACTED]",
    ),
    (
        "sid_1:%40:6697&2001:db8::1Authorization: /]",
        "sid_1:%40:6697&[REDACTED]Authorization: [REDACTED]",
    ),
    (
        "password=&&:66972001:db8::1Authorization: /irc.example.net198.51.100.7[&&",
        "password=&&:6697[REDACTED]Authorization: [REDACTED]",
    ),
]


@pytest.mark.parametrize(("line", "expected"), _HELD_SEARCH)
def test_a_value_that_runs_past_an_ampersand_with_values_held_shows_nothing_main_hid(
    line: str, expected: str
) -> None:
    with holding(HeldSecrets(HELD)):
        assert redact(line) == expected


def test_a_text_with_an_ampersand_the_rule_does_not_change_falls_back_as_it_did() -> None:
    # No name and "=" follows the "&", and no secret's value holds it: the output is main's, which
    # falls back to f2c9936's here, so redact_strict gives None (test_masker_words pins more).
    assert redact_strict("Bearer abc123!def&") is None


# --- the table of main's output ----------------------------------------------------------------
def test_the_table_of_main_is_wide_enough() -> None:
    assert len(_ROWS) == 483
    assert sum(row["held"] for row in _ROWS) > 60
    assert sum("&" in row["text"] for row in _ROWS) > 450
    for form in ("&amp;", "&&", "%3D", "QBT_SID_", "X-Plex-Token", "Bearer", "Authorization"):
        assert any(form in row["text"] for row in _ROWS), form


@pytest.mark.parametrize("row", _ROWS, ids=[str(i) for i in range(len(_ROWS))])
def test_no_output_shows_a_character_that_main_hid(row: dict[str, Any]) -> None:
    now = _all(row["text"], held=row["held"])
    for name, main in row["main"].items():
        assert main is not None
        assert not _characters(_both(name, now[name])) - _characters(_both(name, main)), name


def test_the_table_changes_where_it_should() -> None:
    changed = 0
    for row in _ROWS:
        now = _all(row["text"], held=row["held"])
        changed += any(now[name] != main for name, main in row["main"].items())
    # Measured at the head that added this: 278 of 483 lines are masked further than on main.
    assert 250 < changed < 330


# --- the time stays linear ---------------------------------------------------------------------
def _best(line: str) -> float:
    best = 1e9
    for _ in range(3):
        start = time.perf_counter()
        redact(line, max_length=len(line) + 1)
        text("tool", "field", line)
        best = min(best, time.perf_counter() - start)
    return best


@pytest.mark.parametrize(
    "part",
    [
        "password=" + "a&",
        "password=" + "&",
        "password=a" + "&" + "n" * 128,
        "password=a" + "&" + "n" * 129,
        "password=a&b&c=d ",
        "token=a&amp;b ",
        "&" * 128 + "=",
    ],
)
def test_the_time_is_linear_in_the_length(part: str) -> None:
    small, large = _best(part * 400), _best(part * 3200)
    # Eight times the text: linear is about 8; the limit is far from a square.
    assert large < 24 * max(small, 0.002), (small, large)


def test_an_ampersand_costs_a_bounded_look_ahead() -> None:
    line = "password=a" + "&" + "n" * 64 + "&" + "n" * 64 + "&" * 3000
    assert redact(line, max_length=len(line) + 1) == f"password={_REDACTED}"


def test_a_value_that_reaches_the_cut_leaves_the_truncation_notice_whole() -> None:
    text = "password=" + "a&b" * 30
    assert redact(text, max_length=len(text) - 5) == f"password={_REDACTED}{TRUNCATED}"


def test_the_second_reading_runs_only_where_a_value_runs_past_an_ampersand() -> None:
    calls: list[bool] = []
    real = redact_module._outputs_of

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls.append(redact_module._AMP_AS_BEFORE.get())
        return real(*args, **kwargs)

    with patch.object(redact_module, "_outputs_of", counting):
        redact("GET /a?x=1&y=2 HTTP/1.1 password=abc&amp;def")
        assert calls == [False]
        calls.clear()
        redact("password=a&b&c")
        assert calls == [False, True]


# A value that would run past an "&" into a word that a later pass masks is read as on main, where
# no "&" stands right before that word, so the look ahead of the pattern does not end it.
_RUNS_INTO_A_WORD = [
    "password=&ab/Bearer [REDACTED]",
    "apikey: [REDACTED]&[REDACTED-EMAIL]/Bearer [REDACTED]",
    "password=[REDACTED]&b/Bearer abc!def-",
    "token=&a/Authorization: [REDACTED]",
    "password=[REDACTED]&b&/Basic dXNlcjpwYXNz-",
    "password=&&b/MediaBrowser Token=[REDACTED] z-",
]
_RUNS_INTO_A_WORD_TEXTS = [
    "password=&ab/Bearer 198.51.100.7-",
    "apikey: a&b@c.example/Bearer 198.51.100.7-",
    "password=a&b/Bearer abc!def-",
    "token=&a/Authorization: x y",
    "password=a&b&/Basic dXNlcjpwYXNz-",
    'password=&&b/MediaBrowser Token="x" z-',
]


@pytest.mark.parametrize(
    ("given", "expected"), list(zip(_RUNS_INTO_A_WORD_TEXTS, _RUNS_INTO_A_WORD, strict=True))
)
def test_a_value_that_runs_into_a_later_word_is_read_as_on_main(given: str, expected: str) -> None:
    assert redact(given) == expected


def test_a_value_that_takes_in_the_start_of_an_address_gives_the_older_output() -> None:
    # The value would end inside an address that a later pass masks, and leave its end showing.
    given = (
        "Error: login failed for SONARR__AUTH__APIKEY=&fake00002001:db8::1%25br-lan"
        "\\u0040[2001:db8::1%br-lan]:6697Set-Cookie: fake-key-0000&"
    )
    assert redact(given) == (
        "Error: login failed for SONARR__AUTH__APIKEY=&fake00002001:db8::1%25br-lan"
        "\\u0040[[REDACTED-IP]]:6697Set-Cookie: [REDACTED]&"
    )
