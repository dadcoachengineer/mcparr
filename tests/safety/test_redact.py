"""Seeded secrets never survive the redactor. All values are fake; addresses are documentation
ones."""

import json
import time

import pytest

from mcparr.kinds import autobrr
from mcparr.safety import redact as redact_module
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_IP,
    REDACTED_URL,
    HeldSecrets,
    holding,
    marked,
    redact,
    redact_as_before,
    shows_more,
)

FAKE_HEX_KEY = "0123456789abcdef" * 2
FAKE_PLEX_TOKEN = "FakePlexTok3nXyZ0000"


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("GET /api/v2?apikey=fake-api-key-0000&cmd=get_activity", "fake-api-key-0000"),
        ("url /x?api_key=notreal123&y=1", "notreal123"),
        ("/library?X-Plex-Token=FAKEPLEX", "FAKEPLEX"),
        ("token=abc.def.ghi", "abc.def.ghi"),
        ("password=hunter2-fake", "hunter2-fake"),
        ("passkey: fakepasskey", "fakepasskey"),
        ("{'password': 'fake-pw'}", "fake-pw"),
        ('{"apiKey": "fake-key-with \\" quote"}', "fake-key-with"),
        ('{"Authorization": "Bearer fake.jwt.value"}', "fake.jwt.value"),
        ("Authorization: Bearer fake.jwt.value", "fake.jwt.value"),
        ("cookie: SID=fakesession; other=fakeother", "fakesession"),
        ("cookie: SID=fakesession; other=fakeother", "fakeother"),
        ("X-Api-Key: fake-api-key-0000", "fake-api-key-0000"),
        ("aax activation_bytes=1a2b3c4d done", "1a2b3c4d"),
        ("session_id=fake-sess done", "fake-sess"),
    ],
)
def test_secret_values_are_removed(text: str, secret: str) -> None:
    out = redact(text)
    assert secret not in out
    assert REDACTED in out


def test_parameter_names_and_other_parameters_survive() -> None:
    out = redact("/api/v2?cmd=get_activity&apikey=fake-api-key-0000&length=50")
    assert out == f"/api/v2?cmd=get_activity&apikey={REDACTED}&length=50"


def test_tracker_announce_urls_are_removed_whole() -> None:
    for url in [
        "https://tracker.example.com/fakepasskey0000/announce",
        "https://tracker.example.net/announce.php?passkey=fake",
        "udp://tracker.example.org:1337/announce",
        "http://tracker.example.com/scrape?info_hash=x",
    ]:
        out = redact(f"tracker {url} replied")
        assert out == f"tracker {REDACTED_URL} replied"


def test_url_userinfo_is_removed() -> None:
    out = redact("connecting to http://admin:fake-pw@192.0.2.10:8080/api")
    assert "admin" not in out
    assert "fake-pw" not in out
    assert out == f"connecting to http://{REDACTED}@{REDACTED_IP}:8080/api"


def test_email_addresses_are_removed() -> None:
    assert redact("requested by person@example.com today") == f"requested by {REDACTED_EMAIL} today"


# A held value before the text, so it holds a mark and takes the passes added for one (#212). Text
# with no mark takes the passes of f2c9936 as they were (see test_redact_unmarked).
_HELD = "hunter22"


def _redact_marked(text: str) -> str:
    with holding(HeldSecrets([_HELD])):
        found = redact(f"{_HELD} {text}")
    assert found.startswith(f"{REDACTED} ")
    return found.removeprefix(f"{REDACTED} ")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("mail a@b.example.org. Next", f"mail {REDACTED_EMAIL}. Next"),
        ("mail a@b.example.org:25 now", f"mail {REDACTED_EMAIL}:25 now"),
        ("mail a@b.example.org_x now", f"mail {REDACTED_EMAIL}_x now"),
        ("mail (a@b.example.org), now", f"mail ({REDACTED_EMAIL}), now"),
    ],
)
def test_an_address_within_its_limits_ends_where_it_did(text: str, expected: str) -> None:
    assert _redact_marked(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "mail a@b.example.org@c now",
        "mail a@b.example.org-c@example.com now",
        "mail a@b.example.org%-c.d@example.com now",
    ],
)
def test_a_run_from_a_masked_address_into_another_is_masked_with_it(text: str) -> None:
    # #212 review: no part of the second address is left beside the marker.
    assert _redact_marked(text) == f"mail {REDACTED_EMAIL} now"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "alice@example.com =k9X2mQ7vZp4R8sT1wY6uB3nC = hunter2pass",
            f"{REDACTED_EMAIL} ={REDACTED} = {REDACTED}",
        ),
        ("a@example.com =apikey=Zx81kq7 = p4ssword!", f"{REDACTED_EMAIL} ={REDACTED} = {REDACTED}"),
        # Round 5: the plain pass runs first, so the named one finds its value already masked.
        (
            "a@example.com =k9X2mQ7vZp4R8sT1wY6uB3nC= hunter2pass",
            f"{REDACTED_EMAIL} ={REDACTED}= {REDACTED}",
        ),
        # The plain pass runs first: run after the named one, it would find "x.[REDACTED]" taken
        # as the named marker's value, and nothing before "= hunter2pass" to start from.
        (
            "a@example.com =x.k9X2mQ7vZp4R8sT1wY6uB3nC= hunter2pass",
            f"{REDACTED_EMAIL} ={REDACTED} {REDACTED}",
        ),
        # A value that is itself a named marker, with an "=" after it: the value after that "="
        # is masked too.
        (
            "admin@example.com =u@c." + "a" * 63 + "Xk9mQ2vZp4R8sT1wY6uB3nC7 = hunter2pass",
            f"{REDACTED_EMAIL} ={REDACTED} = {REDACTED}",
        ),
    ],
)
def test_a_value_after_a_named_marker_leaves_the_chain_after_it_masked(
    text: str, expected: str
) -> None:
    # #212 review: the pass after a named marker runs on what the plain one left, so it cannot
    # take a marker that pass reads as its own value first.
    assert _redact_marked(text) == expected


def test_a_named_marker_taken_as_a_value_leaves_no_token_after_its_equals_sign() -> None:
    # #212 review, round 5: the token-shaped text after the second address is masked.
    text = (
        "a@example.com= u@c." + "a" * 63 + "Xk9mQ2vZp4R8sT1wY6uB3nC7= "
        "192.0.2.1:8080eyJnus1CRqjtG3d.RWoLCsUNJU4e.Yb4CXc end"
    )
    found = _redact_marked(text)
    assert "eyJnus1CRqjtG3d" not in found
    assert "RWoLCsUNJU4e" not in found


def test_text_that_held_a_mark_takes_its_passes_with_none_left() -> None:
    # #212 review, round 6: a kind's second redaction of text that held a mark.
    text = f"{REDACTED_EMAIL}= s3cretvalue"
    assert redact(text) == text
    with marked():
        assert redact(text) == f"{REDACTED_EMAIL}= {REDACTED}"
    assert redact(text) == text


def test_text_with_a_held_value_shows_no_run_that_the_redactor_before_masked() -> None:
    # #212 review, round 8: the mark lets "Bearer" take the run up to "pass", whose value
    # f2c9936 masked; where the passes for the mark would show such a run, f2c9936's output is
    # given.
    text = "hunter22Bearer ~-bYccYbX~0/hunter22c0ffee12yxBpass=*9c!b1XX"
    with holding(HeldSecrets(["hunter22"])):
        found = redact(text)
        assert found == redact_as_before(text)
        # A "Bearer" value now goes on through "$" and "!" (#285), so with one of those after the
        # "=" the passes for the mark mask it all.
        assert redact(text.replace("*", "$")) == f"{REDACTED}Bearer {REDACTED}"
    assert found == f"{REDACTED}Bearer ~-bYccYbX~0/{REDACTED}={REDACTED}"


@pytest.mark.parametrize(
    ("text", "before", "more"),
    [
        ("a [REDACTED] b", "a [REDACTED]x[REDACTED] b", False),
        # Words are compared whole: one inside a longer word was not shown on its own.
        ("abcd", "xabcdx", True),
        ("abcdef", f"abcd{REDACTED}", True),
        # At any length, if it holds a letter or a digit.
        ("Zq7", "", True),
        ("k9", "x", True),
        ("x9 x8 x7", "x9 x8", True),
        # Counted, not compared as a set: a word shown twice where it showed once (#296).
        ("x9 x9", "x9 9x", True),
        ("-- ;", "", True),
        # Punctuation at a word's ends is not part of it (but is counted as characters).
        ("/Bearer", "Bearer x/", False),
        ("(administrator)", "administrator ()", False),
        ("ab.cd", "ab cd", True),
        ("ab@cd:x", "ab cd x", True),
        ("XD:", "[REDACTED]", True),
        # Punctuation a value may be made of is part of a word, and makes one on its own.
        ("http://:$$!!*~@", "http", True),
        ("$$!!*~", "", True),
        ("x+@", "x", True),
        ("+@", "", True),
        ("u_1%", "u_1", True),
        ("_u1", "u1", True),
        # Punctuation that makes no word is counted as characters.
        ("Cookie: ;;==;;", "Cookie: ", True),
        ("Cookie: ;;==;;", "Cookie: ;=;=;=;", False),
        ("x;; y", "x; y", True),
        ("http://::@h", "http://[REDACTED]@h", True),
        ("x.@h", f"x{REDACTED}@h", True),
        ("x..@h", "x.[REDACTED]@h", True),
        ("[REDACTED]-[REDACTED]", "-", False),
        # Markers, a held value's mark and any Unicode whitespace separate words.
        (f"abcd{HELD_MARK}efgh", "abcd [REDACTED-EMAIL] efgh", False),
        (f"a{REDACTED_URL}b{REDACTED_IP}c[REDACTED-HOST]d", "a b c d", False),
        # Only MCParr's own markers: one an app wrote itself is text like any other (#296).
        ("Authorization: [REDACTED-PW]", "Authorization: [REDACTED]", True),
        ("x[REDACTED-PW]", "x [REDACTED-PW]", True),
        ("abc\u3000def\u00a0ghi", "ghi def abc", False),
        # A word shown more times than before.
        ("Bearer x Bearer", "Bearer x", True),
        ("Bearer x Bearer", "Bearer x Bearer y", False),
    ],
)
def test_shows_more_compares_every_word_and_character_and_how_often_each_shows(
    text: str, before: str, more: bool
) -> None:
    assert shows_more(text, before) is more


def test_a_json_web_token_right_after_a_held_value_is_masked_whole() -> None:
    # #284: the mark's letters were read as part of a longer word, so the token's start was no
    # edge, and its payload and signature were left.
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIz"
    text = f"auth hunter22{jwt} end, ab1hunter22{jwt} end"
    with holding(HeldSecrets(["hunter22"])):
        # With the run the value ends, as the token pass masked it with the token's start.
        assert redact(text) == f"auth {REDACTED} end, {REDACTED} end"
        assert "c2lnbmF0dXJlMTIz" in redact_as_before(text)
        prepared = redact_module._prepared(text, 1000)
    # By the passes for the mark, and by those for text with no mark, which the guard may give in
    # their place.
    for passes in (redact_module._redact_marked, redact_module._redact_unmarked):
        assert passes(prepared, keep_marks=False) == f"auth {REDACTED} end, {REDACTED} end"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The passes for the mark read "http" apart from the hex run before the value, so the
        # word "h.example.com" would show on its own (#284).
        (
            "id 0123456789abcdef0123456789abcdef0hunter22http://h.example.com/ "
            "hunter22eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIz end",
            f"id 0123456789abcdef0123456789abcdef0{REDACTED}http://h.example.com/ {REDACTED} end",
        ),
        # Round 9's "Bearer" shown twice, with a value through "$" after it (#285).
        (
            "failed Bearer bobhunter22/Bearer abc123tokenXYZ rejected, Bearer abcdef123456$rest99",
            f"failed Bearer {REDACTED} abc123tokenXYZ rejected, Bearer {REDACTED}",
        ),
    ],
)
def test_text_whose_passes_for_the_mark_show_more_still_takes_the_fixes(
    text: str, expected: str
) -> None:
    # Where the passes for the mark would show more, the passes for text with no mark are given,
    # with the fixes since f2c9936 where those show no more than it.
    with holding(HeldSecrets(["hunter22"])):
        assert redact(text) == expected
        assert redact(text) != redact_as_before(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Bearer abcdef123456!rest-of-token", f"Bearer {REDACTED}"),
        ("Bearer abcdef123456$rest99", f"Bearer {REDACTED}"),
        ("x Bearer abc1!def$ghi y", f"x Bearer {REDACTED} y"),
        # Not through one that starts an address, which the email pass masks whole.
        ("x Bearer abcdef123!ops@mail.example.com y", f"x Bearer {REDACTED}!{REDACTED_EMAIL} y"),
        # So the output with it shows no more than f2c9936's, and the value after is masked too.
        (
            "x Bearer abcdef123!ops@mail.example.com y Bearer abcdef123456$rest99",
            f"x Bearer {REDACTED}!{REDACTED_EMAIL} y Bearer {REDACTED}",
        ),
    ],
)
def test_an_unkeyed_bearer_value_goes_on_through_bang_and_dollar(text: str, expected: str) -> None:
    # #285: the value stopped at "!" or "$", and the rest of it was left.
    assert redact(text) == expected
    assert _redact_marked(text) == expected


def test_text_with_no_mark_shows_no_more_than_f2c9936_with_the_fixes_since() -> None:
    # A "Bearer" value read on through "!" stops in an IPv6 address that f2c9936 masked whole,
    # and the rest of it would show: f2c9936's output is given (#285).
    text = "x Bearer abcdef123!2001:db8::1 y"
    fixed = redact_module._redact_unmarked(text, keep_marks=False)
    assert fixed == f"x Bearer {REDACTED}:db8::1 y"
    assert redact(text) == redact_as_before(text) == f"x Bearer {REDACTED}!{REDACTED_IP} y"


@pytest.mark.parametrize(
    "text",
    [
        "apikey=k = https://t.example/announce?u=https://inner.example/a&u=jsmith end",
        "token=abc = https://t.example/announce?next=https://cdn.example/dl?id=7&u=jsmith"
        "&p=Summer2026 end",
    ],
)
def test_a_nested_tracker_url_after_a_keyed_value_is_masked_whole(text: str) -> None:
    # #288: the value after the marker took the tracker URL's open marker in, and stopped at "&",
    # so the rest of the nested URL showed; it now stops before it, and the URL is masked whole.
    expected = f"{text.split('=')[0]}={REDACTED} = {REDACTED_URL} end"
    assert redact(text) == expected
    assert _redact_marked(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Unquoted, with its name: the name alone would be a word f2c9936 did not show.
        ("login ok, QBT_SID_8080=fakeSessIdValue01 set", f"login ok, {REDACTED} set"),
        ("curl -b qbt_sid_65535:fakeSessIdValue01", f"curl -b {REDACTED}"),
        ('QBT_SID_8080="fakeSessIdValue01"; HttpOnly', f"{REDACTED}; HttpOnly"),
        ('{"QBT_SID_8080": "fakeSessIdValue01"}', f'{{"QBT_SID_8080": {REDACTED}}}'),
        ("QBT_SID_8080 = fakeSessIdValue01", REDACTED),
        # Spelled as an IGNORECASE pattern also reads it.
        ("login ok, QBT_S\u0130D_8080=fakeSessIdValue01 set", f"login ok, {REDACTED} set"),
        # Any key that ends in sid_ and a port-like number, qBittorrent's or not: its value.
        ("my_sid_42 = fakeSessIdValue01", f"my_sid_42 = {REDACTED}"),
        ("session_sid_1 = fakeSessIdValue01", f"session_sid_1 = {REDACTED}"),
        # Six digits are past any port: f2c9936's output.
        ("my_sid_123456 = fakeSessIdValue01", "my_sid_123456 = fakeSessIdValue01"),
        (
            "login ok, QBT_SID_123456=fakeSessIdValue01 set",
            "login ok, QBT_SID_123456=fakeSessIdValue01 set",
        ),
    ],
)
def test_qbittorrent_s_session_cookie_named_for_its_port_is_masked(
    text: str, expected: str
) -> None:
    # qBittorrent 5.2 names its cookie QBT_SID_ and the Web UI's port (webapplication.cpp), so
    # the name no longer ends in "sid"; 5.1 and before named it SID.
    assert redact(text) == expected
    assert _redact_marked(text) == expected
    assert redact_module._redact_marked(text, keep_marks=False) == expected
    assert "fakeSessIdValue01" in redact_as_before(text)


_ROOM_HEAD = "x" * 4080


@pytest.mark.parametrize(
    "text",
    [
        f"password={_ROOM_HEAD}hunter22tail99 end",
        f'password = "{_ROOM_HEAD}hunter22tail99" end',
        f'{{"password": "{_ROOM_HEAD}hunter22tail99"}} end',
        f'{{"Authorization": "{_ROOM_HEAD}hunter22tail99"}} end',
        f"x Bearer 1{_ROOM_HEAD}hunter22tail99 end",
    ],
)
def test_a_value_within_its_limit_as_written_is_masked_whole_with_a_mark_in_it(text: str) -> None:
    # #134 item 17: within 4096 characters as written, but longer with a held value's mark in
    # place of the value, so the end of it was left past the limit.
    with holding(HeldSecrets(["hunter22"])):
        found = redact(text)
        assert "il99" in redact_as_before(text)
        prepared = redact_module._prepared(text, 10_000)
    assert "il99" not in found
    assert found.endswith(" end")
    # By the passes for the mark, and by those for text with no mark, which the guard may give in
    # their place.
    for passes in (redact_module._redact_marked, redact_module._redact_unmarked):
        assert "il99" not in passes(prepared, keep_marks=False)


def test_a_scheme_right_after_a_mark_starts_a_url_with_user_information() -> None:
    # #212 review, round 10: the mark is letters, so a scheme glued to it was read as part of a
    # longer word, and the user information after it was not masked.
    text = f"dial 1{HELD_MARK}http://$$:!!pw7@h.example.com failed"
    found = redact_module._redact_marked(text, keep_marks=True)
    assert found == f"dial 1{HELD_MARK}http://{REDACTED}@h.example.com failed"


def test_a_word_shown_more_often_than_before_gives_the_output_before() -> None:
    # #212 review, round 9: the mark lets "Bearer" mask the run up to the second "Bearer", which
    # then shows twice where f2c9936 showed it once (and took it in with the value before), so
    # f2c9936's output is given, with the token it showed.
    text = "failed Bearer bobhunter22/Bearer abc123tokenXYZ rejected"
    with holding(HeldSecrets(["hunter22"])):
        assert redact(text) == redact_as_before(text)
        assert redact(text) == f"failed Bearer {REDACTED} abc123tokenXYZ rejected"


def test_a_taken_value_that_starts_with_a_marker_is_masked_whole() -> None:
    # #212 review, round 7: a value after an "=" that a pass took as part of an earlier value,
    # which starts with a marker, is masked whole; the marker does not hide the rest of it.
    text = f"8a6ca79fd4e025a1e15249e9b28a4ca272f2cce82b3c873{HELD_MARK}password = x ="
    assert redact(f"{text}[REDACTED-HOST]secretvalue123") == f"{REDACTED} = {REDACTED} ={REDACTED}"
    # A marker that is the value alone stays.
    assert redact(f"{text}{REDACTED_EMAIL} end") == f"{REDACTED} = {REDACTED} ={REDACTED_EMAIL} end"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("items[0] = ready, [b] =go", "items[0] = ready, [b] =go"),
        ("198.51.100.7 items[0] = ready", f"{REDACTED_IP} items[0] = ready"),
        (f"{REDACTED_IP} items[0] = ready", f"{REDACTED_IP} items[0] = ready"),
        (f"{REDACTED} items[0] = ready", f"{REDACTED} items[0] = ready"),
    ],
)
def test_a_value_after_a_bracket_that_is_no_marker_is_left(text: str, expected: str) -> None:
    # #212 review, rounds 5 and 6: only a marker's own "=" is read again after the passes above,
    # not one after a bracket a little way past a marker.
    assert _redact_marked(text) == expected


_LONG_LABEL = "org-" + "0123456789abcdef" * 4 + "V7EKgtdvuMD6"


@pytest.mark.parametrize(
    "rest", ["", "_Xk9Qw8Rt2L", ".198.51.100.7", ":fe80::1", "@example.com", "%40y+z"]
)
def test_a_last_label_past_its_limit_is_masked_with_the_run_it_ends_in(rest: str) -> None:
    # #212 review: no tail of the label is left too short for the token-like pass to read.
    assert _redact_marked(f"to ops@mail.example.{_LONG_LABEL}{rest} failed") == (
        f"to {REDACTED_EMAIL} failed"
    )


@pytest.mark.parametrize(
    "address",
    ["192.0.2.10", "198.51.100.255", "203.0.113.0", "8.8.8.8", "127.0.0.1"],
)
def test_ipv4_addresses_are_removed(address: str) -> None:
    assert redact(f"from {address}:443 ok") == f"from {REDACTED_IP}:443 ok"


@pytest.mark.parametrize(
    "address",
    ["2001:db8::1", "2001:db8:0:1::5", "2001:db8::1%eth0", "::1", "2001:db8:1:2:3:4:5:6"],
)
def test_ipv6_addresses_are_removed(address: str) -> None:
    assert redact(f"peer {address} up") == f"peer {REDACTED_IP} up"


def test_bracketed_ipv6_with_port() -> None:
    assert redact("http://[2001:db8::5]:443/") == f"http://[{REDACTED_IP}]:443/"


@pytest.mark.parametrize(
    "text",
    [
        "Sonarr 4.0.20.3014 started",
        "version 1.2.3.4.5",
        "build 10.0.19045.1234",
        "not an address 999.1.1.1",
        "at 10:30:00 and 1:2:3",
        "std::vector and ::",
        "Some.Show.S01E02.1080p.WEB-DL.x264-GROUP",
        "[Info] DownloadDecisionMaker: Processing 50 releases",
        "Supercalifragilisticexpialidocious",
        "lowercaseanddigits0123456789abcdef",
        "sort=title&page=2&monitored=true",
        "Show_Name_S01E01_1080p_WEB_DL.mkv",
        "Spider-Man-No-Way-Home-2021-1080p",
        "Movie.Title.2019.2160p.UHD.BluRay.REMUX.HDR.HEVC.Atmos-GROUP",
        "12:30:45.123 and Class::method",
    ],
)
def test_ordinary_text_is_left_intact(text: str) -> None:
    assert redact(text) == text


def test_long_hex_runs_are_removed() -> None:
    assert redact(f"key {FAKE_HEX_KEY} end") == f"key {REDACTED} end"


def test_token_like_runs_are_removed() -> None:
    assert redact(f"plex {FAKE_PLEX_TOKEN} end") == f"plex {REDACTED} end"


def test_redaction_is_idempotent() -> None:
    text = f"apikey={FAKE_HEX_KEY} user@example.com 192.0.2.1 {FAKE_PLEX_TOKEN}"
    once = redact(text)
    assert redact(once) == once


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("SONARR__AUTH__APIKEY=FAKE1abc", "FAKE1abc"),
        ("MY_API_KEY=fakevalue", "fakevalue"),
        ("QBT_PASSWORD=fakepw", "fakepw"),
        ("PLEX_TOKEN=fakeplex", "fakeplex"),
        ("x-api-key=fakehdr", "fakehdr"),
        ("radarr-apikey=fakeradarr", "fakeradarr"),
        ("PHPSESSID=fakesess", "fakesess"),
        ("config.apikey: fakecfg", "fakecfg"),
        ("{'Authorization': 'Bearer fake.single.quote'}", "fake.single.quote"),
        ("authorization=Bearer-fakebearer", "fakebearer"),
        ("password = 'hunter 2 fake'", "2 fake"),
        ('"api_key": "fake with spaces"', "with spaces"),
        ("apikey%3DFAKEENC%26next=1", "FAKEENC"),
        (
            "magnet:?xt=urn:btih:x&tr=http%3A%2F%2Ft.example.com%2Fannounce%3Fpasskey%3DFAKEPK&dn=x",
            "FAKEPK",
        ),
        (
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.ZmFrZXNpZ25hdHVyZQ end",
            "ZmFrZXNpZ25hdHVyZQ",
        ),
    ],
)
def test_prefixed_quoted_and_encoded_credentials_are_removed(text: str, secret: str) -> None:
    assert secret not in redact(text)


def test_encoded_magnet_tracker_keeps_the_rest_of_the_link() -> None:
    out = redact("magnet:?xt=urn:btih:x&tr=udp%3A%2F%2Ft.example.org%3A1337%2Fannounce&dn=Name")
    assert out == f"magnet:?xt=urn:btih:x&tr={REDACTED_URL}&dn=Name"


def test_ipv4_mapped_ipv6_is_removed_whole() -> None:
    assert redact("peer ::ffff:192.0.2.1 up") == f"peer {REDACTED_IP} up"


# User information with no scheme: before a host name or an IPv4 address the email pattern masks
# the password with the host; before an IPv6 address the whole word goes, as f2c9936 showed it
# whole, and an output that showed part of it ("user", a port) would be bound to it (#335).
_USERINFO_BEFORE_A_HOST = [
    ("user:hunter2x@192.0.2.1", f"user:{REDACTED_EMAIL}"),
    ("user:hunter2x@irc.example.net", f"user:{REDACTED_EMAIL}"),
    ("dial user:hunter2x@[2001:db8::1]:6697 refused", f"dial {REDACTED_EMAIL} refused"),
    ("user:hunter2x@2001:db8::1", REDACTED_EMAIL),
    ("user:hunter2x@2001:db8::1%eth0", REDACTED_EMAIL),
    ("user:hunter2x@[2001:db8::1%eth0]:6697", REDACTED_EMAIL),
    ("user:hunter2x@::ffff:192.0.2.1", REDACTED_EMAIL),
    ("user:hunter2x@[::ffff:192.0.2.1]:6697", REDACTED_EMAIL),
    ("user:hunter2x@[2001:db8::1]:443/x", REDACTED_EMAIL),
    ("user:hunter2x@[2001:db8::1]\tx", f"{REDACTED_EMAIL}\tx"),
    ("user:hunter2x@[2001:db8::1]/" + "x" * 2047, REDACTED_EMAIL),
    # A later pass of f2c9936's would mask the start of a value in a part left (#335 review).
    (
        "dial user:dGhpc2lzYXNlY3JldGtleTE2Zg==@[2001:db8::1]:6697 refused",
        f"dial {REDACTED_EMAIL} refused",
    ),
    ("user:p!ss$w0rd:x@[2001:db8::1]", REDACTED_EMAIL),
    (
        '{"msg":"dial user:hunter2x@[2001:db8::1] failed"}',
        f'{{"msg":"dial {REDACTED_EMAIL} failed"}}',
    ),
    ("(user:hunter2x@[2001:db8::1])", f"({REDACTED_EMAIL}"),
    ("{user:hunter2x@[2001:db8::1]}", f"{{{REDACTED_EMAIL}"),
    ("bob.smith:hunter2x@[2001:db8::1]", REDACTED_EMAIL),
    ("a%2Eb:hunter2x@[2001:db8::1]", REDACTED_EMAIL),
    ("~ident:hunter2x@[2001:db8::1]", REDACTED_EMAIL),
    ("alice+tag:hunter2x@[2001:db8::1]", REDACTED_EMAIL),
    ("svc-arr:hunter2x@[2001:db8::1]", REDACTED_EMAIL),
    ("user@192.0.2.1", REDACTED_EMAIL),
    ("user@[2001:db8::1]", REDACTED_EMAIL),
    ("user@2001:db8::1", REDACTED_EMAIL),
]


@pytest.mark.parametrize(("text", "expected"), _USERINFO_BEFORE_A_HOST)
def test_schemeless_user_information_before_a_host_is_masked(text: str, expected: str) -> None:
    out = redact(text)
    assert out == expected
    assert "hunter2x" not in out
    # Masking more, it shows no word or character more often than f2c9936, so the bound on
    # every text keeps it.
    assert not shows_more(out, redact_as_before(text))


def test_schemeless_user_information_before_an_ipv6_address_is_masked_beside_a_held_form() -> None:
    # A held value in a form f2c9936 did not hold bounds the text by f2c9936's output with that
    # form shown: both mask the user information, so the text is not masked whole.
    text = "dial user:hunter2x@[2001:db8::1]:6697 refused, p%40ss%20w0rd%21"
    with holding(HeldSecrets(["p@ss w0rd!"])):
        assert redact(text) == f"dial {REDACTED_EMAIL} refused, {REDACTED}"


def test_schemeless_user_information_before_an_ipv6_address_is_masked_in_text_with_a_mark() -> None:
    # The passes for text with a held value's mark mask it too, so they still give the address
    # beside the mark masked, which the passes for text with none leave.
    text = "peer hunter2x2001:db8::5 up, dial user:pw@[2001:db8::1]:6697"
    with holding(HeldSecrets(["hunter2x"])):
        assert redact(text) == f"peer {REDACTED}{REDACTED_IP} up, dial {REDACTED_EMAIL}"


# User information with a password before a percent-encoded "@": no other pass reads it as one,
# so f2c9936 showed the word whole, address and all, and it is masked whole (#338).
_USERINFO_BEFORE_AN_ENCODED_AT = [
    ("user:hunter2x%40192.0.2.1", REDACTED_EMAIL),
    ("https://user:hunter2x%40192.0.2.1/", REDACTED_URL),
    ("user:%40192.0.2.1", REDACTED_EMAIL),
    ("user:hunter2x%40192.0.2.1\tx", f"{REDACTED_EMAIL}\tx"),
    ("user:hunter2x%40192.0.2.1\nx", f"{REDACTED_EMAIL}\nx"),
    ("dial user:hunter2x%40192.0.2.1:6697 refused", f"dial {REDACTED_EMAIL} refused"),
    ("https://user:hunter2x%40192.0.2.1:8080/api?x=1", REDACTED_URL),
    ("GET https://user:hunter2x%40192.0.2.1/api?apikey=0123456789abcdef", f"GET {REDACTED_URL}"),
    (
        "GET https://user:hunter2x%40192.0.2.1/api?t=caps&apikey=0123456789abcdef: 401",
        f"GET {REDACTED_URL} 401",
    ),
    ("(https://user:hunter2x%40192.0.2.1/x?apikey=abc&y=1).", f"({REDACTED_URL}"),
    (
        "https://user:hunter2x%40192.0.2.1/?apikey=abcdef&token=abcdefgh12345678",
        REDACTED_URL,
    ),
    # A later pass of f2c9936's would mask the start of a value in a part left (#338 review).
    ("x https://user:hunter2x%40irc.example.net/x@example.com- y", f"x {REDACTED_URL} y"),
    (
        "dial x:aGVsbG8gd29ybGQgdGhpcyBpcyBsb25nZXI==%40192.0.2.1/0123456789abcdef0123456789abcdef-"
        " refused",
        f"dial {REDACTED_EMAIL} refused",
    ),
    ("user:hunter2x%40irc.example.net", REDACTED_EMAIL),
    ("user:hunter2x%40example.com", REDACTED_EMAIL),
    ("https://user:hunter2x%40irc.example.net/", REDACTED_URL),
    ("user:hunter2x%40" + "a" * 63 + ".example", REDACTED_EMAIL),
    ("user:hunter2x%40[2001:db8::1]:6697", REDACTED_EMAIL),
    ("user:hunter2x%402001:db8::1", REDACTED_EMAIL),
    ("user:hunter2x%40[2001:db8::1%eth0]", REDACTED_EMAIL),
    ("https://user:hunter2x%40[2001:db8::1]:6697/", REDACTED_URL),
    ("user:p%40hunter2x%40192.0.2.1", REDACTED_EMAIL),
    ('("user:hunter2x%40192.0.2.1"),', f'("{REDACTED_EMAIL}'),
    # The limits: 8 punctuation characters before, a 64-character user name, a 256-character
    # password and a 32-character scheme.
    ("((((((((user:hunter2x%40192.0.2.1", f"(((((((({REDACTED_EMAIL}"),
    ("u" * 64 + ":hunter2x%40192.0.2.1", REDACTED_EMAIL),
    ("user:hunter2x" + "p" * 248 + "%40192.0.2.1", REDACTED_EMAIL),
    ("s" * 32 + "://user:hunter2x%40192.0.2.1/", REDACTED_URL),
    ("bob.smith:hunter2x%40192.0.2.1", REDACTED_EMAIL),
    ("svc-arr:hunter2x%40192.0.2.1", REDACTED_EMAIL),
    # The longest end a word may have past the host: 2048 characters.
    ("user:hunter2x%40192.0.2.1/" + "x" * 2047, REDACTED_EMAIL),
]


@pytest.mark.parametrize(("text", "expected"), _USERINFO_BEFORE_AN_ENCODED_AT)
def test_user_information_before_an_encoded_at_is_masked_to_the_word_end(
    text: str, expected: str
) -> None:
    out = redact(text)
    assert out == expected
    assert "hunter2x" not in out
    assert "192.0.2.1" not in out
    assert not shows_more(out, redact_as_before(text))


def test_user_information_before_an_encoded_at_is_masked_in_text_with_a_mark() -> None:
    text = "peer hunter2x2001:db8::5 up, dial user:pw%40192.0.2.1:6697"
    with holding(HeldSecrets(["hunter2x"])):
        assert redact(text) == f"peer {REDACTED}{REDACTED_IP} up, dial {REDACTED_EMAIL}"


@pytest.mark.parametrize(
    ("held", "text", "expected"),
    [
        # A held value's form after a "user:" the text supplies: with f2c9936's forms the passes
        # do not run, so the bound is as it was and the text is not masked whole (#338 review).
        ("P@ss.w0rd!", "login user:P%40ss.w0rd! failed", "login user:[REDACTED] failed"),
        ("P@ss.W0rd/x", "login user:P%40ss.W0rd%2fx failed", "login user:[REDACTED] failed"),
        (
            "S3cret@home.example/x",
            "login bob:S3cret%40home.example%2fx:6697 failed",
            "login bob:[REDACTED]:6697 failed",
        ),
        # The same where a form f2c9936 held is found too, so the bound's text holds a mark.
        (
            "P@ss.w0rd!",
            "login user:P%40ss.w0rd! failed, again P@ss.w0rd!",
            "login user:[REDACTED] failed, again [REDACTED]",
        ),
        (
            "S3cret@home.example/x",
            "login S3cret%40home.example%2fx:6697 failed",
            "login [REDACTED]:6697 failed",
        ),
        (
            "Pass/w@rd.2024",
            "SASL failed for Pass%2fw%40rd.2024:6697",
            "SASL failed for [REDACTED]:6697",
        ),
    ],
)
def test_a_held_value_with_an_encoded_at_is_not_masked_whole(
    held: str, text: str, expected: str
) -> None:
    # #338: a user name alone before a percent-encoded "@" is not read as user information, and
    # with f2c9936's forms neither pass runs, so a held value's form that looks like one leaves
    # the bound as it was, with the text around it.
    with holding(HeldSecrets([held])):
        assert redact(text) == expected


_AS_BEFORE = [
    "Listening on http://[2001:db8::1]:8989",
    "peer 2001:db8::1 connected, mail to user@example.com",
    "2026-12-21T10:30:00Z [Info] Sonarr 4.0.20.3014 started on [REDACTED-IP]",
    "user@10:30:00 and x@1:2:3 at 12:30:45.123",
    "user:hunter2x@[REDACTED-IP]:6697",
    "user@[192.0.2.1]",
    "user:hunter2x@[2001:db8::zz] and user:hunter2x@[2001:db8::1",
    # An "@" in a password is not user information's: an address's.
    "user:p@ss@[2001:db8::1]",
    # Not at a word's start: f2c9936 showed the word whole, so these are as before.
    ":nick!~ident@2001:db8::1 PRIVMSG #chan :hi",
    "remote=user:hunter2x@[2001:db8::1]:6697",
    # Not at a word's start, with no password, not before an address or a host name, or with
    # more than 2048 characters after the host (#338).
    "remote=user:hunter2x%40192.0.2.1",
    "/data/alice%40198.51.100.23",
    "q?email=alice%40example.com",
    "user%40example.com",
    '"Movie%40Name.2024.mkv"',
    "user:hunter2x%40[2001:db8::zz] and a%40b",
    "user:hunter2x%4010:30:00 and user:hunter2x%40[1:2:3]",
    "user:hunter2x%41192.0.2.1",
    "user:hunter2x%40nas user:hunter2x%40nas:8080 user:hunter2x%40localhost",
    "user:hunter2x%402001:db8::1g",
    "user:hunter2x@2001:db8::1g",
    "user:hunter2x@[2001:db8::1]/" + "x" * 2048,
    # Past the limits above.
    "(((((((((user:hunter2x%40192.0.2.1",
    "u" * 65 + ":hunter2x%40192.0.2.1",
    "user:hunter2x" + "p" * 249 + "%40192.0.2.1",
    "s" * 33 + "://user:hunter2x%40192.0.2.1/",
    "user:hunter2x%40" + "a" * 64 + ".example",
    "user:hunter2x%40192.0.2.1/" + "x" * 2048,
]


@pytest.mark.parametrize("text", _AS_BEFORE)
def test_text_that_is_not_user_information_at_an_ipv6_word_start_is_as_before(text: str) -> None:
    assert redact(text) == redact_as_before(text)


_COOKIE = "QBT_SID_8080=fakeSessIdValue01"


@pytest.mark.parametrize(
    "text",
    [
        *(text for text, _ in _USERINFO_BEFORE_A_HOST),
        *(text for text, _ in _USERINFO_BEFORE_AN_ENCODED_AT),
        *_AS_BEFORE,
    ],
)
def test_user_information_keeps_a_fix_since_f2c9936_in_the_same_text(text: str) -> None:
    # #335, #338: what the passes give shows nothing f2c9936 did not, so the bound on every text
    # keeps the fixes since then, such as qBittorrent's cookie, in the rest of the text.
    for paired, expected in (
        (f"{text} {_COOKIE}", f"{redact(text)} {REDACTED}"),
        (f"{_COOKIE} {text}", f"{REDACTED} {redact(text)}"),
    ):
        assert redact(paired) == expected


def test_f2c9936_passes_read_no_user_information() -> None:
    # The bound for every text is f2c9936's output, which neither pass is part of (#335, #338).
    assert redact_as_before("dial user:hunter2x@[2001:db8::1]:6697 refused") == (
        f"dial user:hunter2x@[{REDACTED_IP}]:6697 refused"
    )
    assert redact_as_before("dial user:hunter2x%40192.0.2.1:6697 refused") == (
        "dial user:hunter2x%40192.0.2.1:6697 refused"
    )


def test_whole_jwt_is_removed() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.ZmFrZXNpZ25hdHVyZQ"
    assert redact(f"token {jwt} end") == f"token {REDACTED} end"


def test_long_input_is_cut_before_redaction() -> None:
    out = redact("a" * 100, max_length=10)
    assert out == "a" * 10 + "…[truncated before redaction]"


@pytest.mark.parametrize(
    "text",
    [
        "1." * 100_000,
        "aA1" * 70_000,
        "a.b" * 70_000 + "@",
        "http://" * 30_000,
        "http%3A%2F%2F" * 16_000,
        "a@" * 100_000,
        "x" + "=" * 200_000,
        "apikey=" + "%41" * 70_000,
        '"password": "' + "a" * 200_000,
        "::" * 100_000,
        "eyJ" + "a" * 200_000,
        "http://t/announce?n=" + "http://x=" * 40_000,
        "http://announce=" * 40_000,
        "http%3A%2F%2Ft%2Fannounce%3Fn%3D" + "http%3A%2F%2Fx%3D" * 20_000,
        ("http://t/announce?n=http://" + "a" * 3000 + " ") * 100,
        'http://t/announce?p= "' + "a" * 200_000,
        ('http://t/announce?p= "' + "a" * 50) * 4000,
        "http://t/announce?p=bearer" * 10_000,
        ("http://t/announce?p=bearer\t" + "\t" * 60 + "\n") * 3000,
        ("http://t/announce?" + "<" * 10) * 10_000,
        ("http%3A%2F%2Ft%2Fannounce%3Fp%3D '" + "a" * 50) * 4000,
        "http://t/announce" + ":" * 200_000,
        # About 400 KB each for the user information before an IPv6 address (#335).
        " a:b@[" * 68_000,
        (" a:b@[" + "0:" * 16) * 10_400,
        (" a:b@" + "0:" * 7) * 10_400 + " a:" * 66_000,
        # And before a percent-encoded "@" (#338).
        " a:b%40" * 57_000,
        (" a:b%40" + "0:" * 7) * 19_000,
        (" a:b%40c.d" + "x" * 2100) * 190,
    ],
)
def test_redaction_time_is_linear_on_hostile_input(text: str) -> None:
    started = time.perf_counter()
    redact(text, max_length=len(text))
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    ("encoded", "fragment"),
    [
        *((False, f) for f in [" a:b@[", " a:b@[" + "0:" * 16, " a:b@" + "0:" * 7, " a:"]),
        (False, " a@[::1"),
        *((True, f) for f in [" a:b%40", " a:b%40[" + "0:" * 16, " a:b%40" + "0:" * 7]),
        (True, " a:b%40c.d" + "x" * 2100),
    ],
)
def test_the_user_information_passes_take_time_linear_in_their_input(
    encoded: bool, fragment: str
) -> None:
    # #335, #338: four times the input takes about four times as long, far under the sixteen
    # times a quadratic scan would; the best of two runs of each, so a pause does not count.
    pattern, replace = (
        (redact_module._USERINFO_ENCODED_AT, redact_module._userinfo_encoded_at)
        if encoded
        else (redact_module._USERINFO_AT_IPV6, redact_module._userinfo_at_ipv6)
    )

    def best(size: int) -> float:
        text = fragment * (size // len(fragment))
        times = []
        for _ in range(2):
            started = time.perf_counter()
            pattern.sub(replace, text)
            times.append(time.perf_counter() - started)
        return min(times)

    small, large = best(125_000), best(500_000)
    assert large < 8 * small + 0.05
    assert large < 1.0


PASSKEY = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"


@pytest.mark.parametrize("joiner", [",", ";", "|", "&tr=", " , ", ",x"])
def test_every_url_in_a_joined_tracker_list_is_redacted(joiner: str) -> None:
    text = f"https://t1.example/announce{joiner}https://t2.example/{PASSKEY}/announce"
    out = redact(text)
    assert PASSKEY not in out
    assert "t2.example" not in out


def test_a_url_inside_a_tracker_url_query_does_not_end_redaction_early() -> None:
    out = redact(f"https://t2.example/{PASSKEY}/announce.php?x=https://y.example")
    assert PASSKEY not in out


@pytest.mark.parametrize(
    "text",
    [
        "x http://t.example/announce?next=http://b.example/KEYPART end",
        "x http://t.example/announce?a=1&next=https://b.example/KEYPART end",
        "x http://t.example/announce?n=http://b.example/?m=https://c.example/KEYPART end",
        "x http%3A%2F%2Ft.example%2Fannounce%3Fnext%3Dhttp%3A%2F%2Fb.example%2FKEYPART end",
    ],
)
def test_a_url_nested_in_a_tracker_url_query_is_redacted_with_it(text: str) -> None:
    # #4: the inner URL's scheme ended the span, and its path was left.
    out = redact(text)
    assert "KEYPART" not in out
    assert "b.example" not in out
    assert out.startswith("x ")
    assert out.endswith(" end")


@pytest.mark.parametrize("joiner", [",", ";", "|", ", "])
def test_a_joined_list_still_keeps_a_plain_url_after_a_tracker_url(joiner: str) -> None:
    # Only a URL after "=" is taken as nested; the joiner itself is a URL character.
    out = redact(f"https://t1.example/announce{joiner}https://docs.example/page")
    assert out.startswith("[REDACTED-URL]")
    assert out.endswith("https://docs.example/page")


@pytest.mark.parametrize(
    "rest",
    [
        # A secret's shape where a 2048-character cap would have fallen in a nested URL (#4). In
        # the tracker URL's own text, a token cut there keeps its tail: a known gap.
        "a" * 2030 + "&password=FAKEPASSWORD",
        "a" * 2040 + "/0123456789abcdef0123456789abcdef01234567",
        "a" * 2045 + "/ops@mail.example.com",
    ],
)
def test_a_long_nested_url_is_redacted_to_its_end(rest: str) -> None:
    url = "http://t.example/announce?next=http://b.example/"
    out = redact(f"x {url}{rest} end", max_length=10_000)
    assert out.startswith(f"x {REDACTED_URL}")
    assert out.endswith(" end")
    for part in ("PASSWORD", "SWORD", "234567", "mail.example", "ops@"):
        assert part not in out


@pytest.mark.parametrize(
    "key", ["password=FAKEPW1", "apikey :FAKEPW1", "token%3DFAKEPW1", "Bearer FAKEPW1FAKE"]
)
def test_a_key_just_past_the_tracker_bound_is_still_redacted(key: str) -> None:
    # The bound cuts the tracker URL in its padding (``aaa…password``): the key passes must still
    # read the key after it. The bearer case has the bound fall just before its word.
    pad = "a" * (2047 if key.startswith("Bearer") else 2050)
    out = redact(f"x http://t.example/announce?{pad}{key} end", max_length=10_000)
    assert "PW1" not in out


@pytest.mark.parametrize(
    ("text", "out"),
    [
        *(
            (
                f"x http://t.example/announce?u=https://a.example/x{sep}"
                "https://docs.example/page end",
                "x [REDACTED-URL]https://docs.example/page end",
            )
            for sep in (",", ";", "|")
        ),
        (
            "x http%3A%2F%2Ft.example%2Fannounce%3Fu%3Dhttp%3A%2F%2Fa.example%2Fx"
            "%2Chttp%3A%2F%2Fdocs.example%2Fpage end",
            "x [REDACTED-URL]http%3A%2F%2Fdocs.example%2Fpage end",
        ),
    ],
)
def test_a_joined_list_keeps_a_plain_url_after_a_nested_tracker_url(text: str, out: str) -> None:
    # The nested URL is masked to the next URL in the list, not past it, raw or encoded.
    assert redact(text) == out


@pytest.mark.parametrize("keep_marks", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "http://t.example/announce?n=http://b.example/x",
        "http://t.example/announce?n=",
        "http://t.example/announce?n= http://b.example/x",
        "http://t.example/announce?n=http://b.example/announce?m=http://c.example/KEYPART",
        "http%3A%2F%2Ft.example%2Fannounce%3Fn%3Dhttp%3A%2F%2Fb.example%2FKEYPART",
        "passkey=http://t.example/announce?n=http://b.example/x",
    ],
)
def test_the_open_marker_never_shows(text: str, keep_marks: bool) -> None:
    out = redact(f"x {text} end", keep_marks=keep_marks)
    assert "\ue000" not in out
    if not keep_marks:  # with keep_marks, the nested URL is left for the later pass
        assert "KEYPART" not in out
        assert "b.example/x" not in out or "n= http" in text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A nested tracker URL's own marker joins its parent's, raw or encoded, at any depth.
        ("http://t.example/announce?n=http://b.example/announce?m=http://c.example/K", ""),
        ("http://t.example/announce?n=http%3A%2F%2Fb.example%2Fannounce%3Fm%3Dhttp%3A%2F%2Fc", ""),
        ("http%3A%2F%2Ft.example%2Fannounce%3Fn%3Dhttp://b.example/scrape?m=http://c.example", ""),
        # What follows an "=" that is not a URL is read as before.
        ("http://t.example/announce?n=", ""),
        ("http://t.example/announce?n= docs", " docs"),
        ("http://t.example/announce?n=,http://docs.example/p", "http://docs.example/p"),
    ],
)
def test_nested_tracker_urls_leave_one_marker(text: str, expected: str) -> None:
    assert redact(f"x {text} end") == f"x {REDACTED_URL}{expected} end"


@pytest.mark.parametrize(
    "text",
    [
        "http%3A%2F%2Ft.example%2Fannounce%3Fn%3Dhttp%3A%2F%2Fb.example%2F%3Fm%3D"
        "http%3A%2F%2Fc.example%2FKEYPART",
        "http%3A%2F%2Ft.example%2Fannounce%3fn%3dhttp%3A%2F%2Fb.example%2FKEYPART",
    ],
)
def test_an_encoded_nested_url_is_redacted_deep_and_in_lower_case(text: str) -> None:
    assert redact(f"x {text} end") == "x [REDACTED-URL] end"


def test_a_long_encoded_nested_url_is_redacted_to_its_end() -> None:
    url = "http%3A%2F%2Ft.example%2Fannounce%3Fnext%3Dhttp%3A%2F%2Fb.example%2F"
    out = redact(f"x {url}{'a' * 2030}%26password%3DFAKEPASSWORD end", max_length=10_000)
    assert out == "x [REDACTED-URL] end"


@pytest.mark.parametrize("depth", [1, 8, 9, 40])
def test_nested_urls_are_taken_however_deep(depth: int) -> None:
    # A cap left the next level bare, and lost the key-based redaction of "password=" there (#4).
    chain = "".join(f"n=http://h{level}.example/?" for level in range(depth))
    text = f"x http://t.example/announce?{chain}password=http://z.example/KEYPART end"
    assert redact(text) == "x [REDACTED-URL] end"
    encoded = text.replace("://", "%3A%2F%2F").replace("=", "%3D").replace("/", "%2F")
    encoded = encoded.replace("?", "%3F")
    assert redact(encoded) == "x [REDACTED-URL] end"


_SPAN_PREFIXES = {
    "nested": "http://t.example/announce?next=http://b.example/?",
    "deep": "http://t.example/announce?" + "n=http://h.example/?" * 40,
    "long": "http://t.example/announce?" + "a" * 2100 + "&",
}


@pytest.mark.parametrize("prefix", _SPAN_PREFIXES.values(), ids=_SPAN_PREFIXES.keys())
@pytest.mark.parametrize(
    "keyed",
    [
        'password="FAKEPW1"',
        "password='FAKEPW1'",
        "password= FAKEPW1",
        "password=\tFAKEPW1",
        "password=FA<KEPW1",
        "auth=Bearer FAKEPW1",
        "password= Bearer FAKEPW1",
        "password=\tToken 'FAKEPW1'",
        "token: FAKEPW1",
    ],
)
def test_a_value_after_a_key_that_ends_a_tracker_url_is_redacted(prefix: str, keyed: str) -> None:
    # #4: a nested or long URL keeps a key after it, and its value, for the key passes. At a
    # tracker URL's own end, see the tests for #216 below.
    for text in (prefix + keyed, _encoded(prefix + keyed)):
        out = redact(f"x {text} end", max_length=20_000)
        assert "PW1" not in out
        assert out.endswith(" end")


@pytest.mark.parametrize(
    "keyed",
    [
        "password= FAKEPW1",
        "password=\tFAKEPW1",
        "passkey=  FAKEPW1",
        "auth=Bearer FAKEPW1",
        "password= Bearer FAKEPW1",
        "token: FAKEPW1",
        "apikey%3D FAKEPW1",
        "password=<FAKEPW1>",
    ],
)
def test_a_value_after_a_key_at_a_tracker_urls_end_is_redacted(keyed: str) -> None:
    # #216: the tracker URL's span took the key, so the key passes never saw the value after it.
    for url in ("http://t.example/announce?", "udp://t.example:80/scrape&n=1&"):
        for text in (url + keyed, _encoded(url + keyed)):
            out = redact(f"x {text} end")
            assert "PW1" not in out
            assert out.startswith("x [REDACTED-URL]")
            assert out.endswith(f"{REDACTED} end")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The space or tab between key and value is kept as it was.
        ("http://t.example/announce?password=\tFAKEPW1", f"{REDACTED_URL}\t{REDACTED}"),
        ("http://t.example/announce?password=  FAKEPW1", f"{REDACTED_URL}  {REDACTED}"),
        # Through a nested tracker URL whose own end is a key, raw or after a ":".
        (
            "http://a.example/announce?n=http://b.example/announce?passkey=http://c.example/PW1",
            REDACTED_URL,
        ),
        (
            "http://a.example/announce?n=http://b.example/announce?token: FAKEPW1",
            f"{REDACTED_URL} {REDACTED}",
        ),
        # A credential key before the tracker URL masks the URL, and the value after it still is.
        ("password=http://t.example/announce?passkey= FAKEPW1", f"password={REDACTED} {REDACTED}"),
        ("token: http://t.example/announce?passkey= FAKEPW1", f"token: {REDACTED} {REDACTED}"),
        ("api_key=http://t.example/announce?token: FAKEPW1", f"api_key={REDACTED} {REDACTED}"),
        # Two in a row: the first value is not the second marker.
        (
            "http://a.example/announce?passkey= http://b.example/announce?password= FAKEPW2",
            f"{REDACTED_URL} {REDACTED_URL} {REDACTED}",
        ),
        (
            "http://a.example/announce?passkey= http://b.example/announce?token: FAKEPW2",
            f"{REDACTED_URL} {REDACTED_URL} {REDACTED}",
        ),
        # A value that runs into the next marker stops at it, so that marker's value is masked.
        (
            "http://a.example/announce?passkey= Ahttp://b.example/announce?password= FAKEPW2",
            f"{REDACTED_URL} {REDACTED}] {REDACTED}",
        ),
        # A tag's end is not a value.
        ("<a href=http://t.example/announce?passkey=>link</a>", f"<a href={REDACTED_URL}>link</a>"),
    ],
)
def test_the_value_after_a_key_at_a_tracker_urls_end_in_context(text: str, expected: str) -> None:
    assert redact(f"x {text} end") == f"x {expected} end"


def test_a_value_after_a_key_at_a_tracker_urls_end_after_a_marker_pass() -> None:
    # The pass for a value after a marker and an "=" keeps the key's character too.
    out = redact("token = Token token = http://t.example/announce?passkey= FAKEPW1 end")
    assert "PW1" not in out
    assert out.endswith(f" {REDACTED} end")


def test_a_value_after_an_open_marker_a_key_masked_is_taken_whole() -> None:
    # The key masks the tracker URL; the value after its marker is read as after any marker,
    # backslash included, as before #216.
    out = redact("password=http://t.example/announce?token: =FAKEPW1\\ end")
    assert out == f"password={REDACTED} {REDACTED} end"


@pytest.mark.parametrize(
    "value",
    [
        "0123456789abcdef0123456789abcdef:FAKEPW1",
        "S3cr3tV4lueAbCdEf9876xyz.FAKEPW1",
        "192.0.2.4:FAKEPW1",
        "hunter2pwFAKEPW1",
    ],
)
def test_a_value_another_pass_masked_in_part_is_masked_whole(value: str) -> None:
    # An address, a hex or random-looking run, or a held value at its start is masked first; the
    # rest is still the key's value.
    with holding(HeldSecrets(["hunter2pw"])):
        out = redact(f"x http://t.example/announce?passkey= {value} end")
    assert out == f"x {REDACTED_URL} {REDACTED} end"


def test_the_truncation_notice_is_not_taken_as_a_value() -> None:
    text = "x http://t.example/announce?passkey= " + "y" * 50
    out = redact(text, max_length=len(text) - 50)
    assert out.endswith("…[truncated before redaction]")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Not a credential key: what follows is read as before.
        ("http://t.example/announce?ratingKey= 12345", "[REDACTED-URL] 12345"),
        ("http://t.example/announce?n= plain", "[REDACTED-URL] plain"),
        # A nested URL right after the key is masked with the tracker URL, as before.
        ("http://t.example/announce?passkey=https://b.example/x", "[REDACTED-URL]"),
        # A line break ends the value's search.
        ("http://t.example/announce?passkey=\nnext line", "[REDACTED-URL]\nnext line"),
    ],
)
def test_only_a_credential_keys_value_is_taken_after_a_tracker_url(
    text: str, expected: str
) -> None:
    assert redact(f"x {text} end") == f"x {expected} end"


@pytest.mark.parametrize(
    "document",
    [
        {"u": "x http://t.example/announce?passkey=", "next": "FAKEPW1"},
        {"u": "see udp://t.example:80/announce&passkey:", "n": "plain"},
        {"u": 'see https://t.example/scrape&passkey: x\\"', "n": "plain"},
        {"u": "x https://t.example/announce?password=bearer<x>\\", "n": 1},
        # After a ":" or a scheme word a URL is a value, not a nested URL that takes a backslash.
        {"u": 'see http://t.example/announce?auth=Bearerhttp://n.example/x\\"', "n": "plain"},
        {"u": 'see http://t.example/announce&passkey:http://n.example/x\\"', "n": "plain"},
    ],
)
def test_a_key_at_a_tracker_urls_end_never_breaks_json(document: dict[str, object]) -> None:
    # A quote or backslash after the URL is as likely the string's end or an escape as a value.
    out = redact(json.dumps(document))
    assert json.loads(out).keys() == document.keys()


def test_a_quoted_value_after_a_key_at_a_tracker_urls_end_is_left_as_before() -> None:
    # A known gap (see the module's docstring): the quote could end the string the URL is in.
    text = 'x http://t.example/announce?password="FAKEPW1" end'
    assert redact(text) == 'x [REDACTED-URL]"FAKEPW1" end'


def test_an_encoded_url_after_an_encoded_bracket_is_not_read_as_nested() -> None:
    out = redact("http%3A%2F%2Ft1.example%2Fannounce%3Chttp%3A%2F%2Fdocs.example%2Fpage")
    assert out.endswith("http%3A%2F%2Fdocs.example%2Fpage")


@pytest.mark.parametrize(
    "text",
    [
        # #4 round 4: a value that a key after the tracker URL holds, outside it.
        '{"tracker":"http://t.example/announce?a=","password":"FAKEPW1"}',
        '{"tracker":"http://t.example/announce?a=", "password":"FAKEPW1"}',
        'x http://t.example/announce?x= "password": "FAKEPW1" end',
        'x http://t.example/announce>password="FAKEPW1" end',
        "x http://t.example/announce>password = FAKEPW1 end",
        '{"url":"https://t.example/announce%3D\npassword = Basic "FAKEPW1"}',
        # A key alone at the span's end, its separator after a space.
        "x http://t.example/announce?n=http://b.example/?password =FAKEPW1 end",
        "x http://t.example/announce?n=http://b.example/?apikey :FAKEPW1 end",
        "x http://t.example/announce?" + "a" * 2100 + "&password =FAKEPW1 end",
        # A scheme word that is the key itself, and a key in a nested URL with no path.
        'x http://t.example/scrape?n=http://b.example//;token : Token "FAKEPW1" end',
        "x http://t.example/announce?n=https://auth%3DToken FAKEPW1 end",
        "x http://t.example/announce?n=http://b.example/?password=FA>KEPW1 end",
    ],
)
def test_a_key_after_a_tracker_url_keeps_its_redaction(text: str) -> None:
    assert "PW1" not in redact(text, max_length=20_000)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # #4 round 4: nothing after a tracker URL is taken with it but a secret.
        (
            "Tracker http://t.example/announce: connection refused by peer",
            f"Tracker {REDACTED_URL} connection refused by peer",
        ),
        (
            "see http://t.example/announce: ftp://docs.example/page",
            f"see {REDACTED_URL} ftp://docs.example/page",
        ),
        (
            "see http://t.example/announce?x= and https://docs.example/page",
            f"see {REDACTED_URL} and https://docs.example/page",
        ),
        ("see http://t.example/announce?token is down", f"see {REDACTED_URL} is down"),
        # A key whose value ended before a "&" keeps the URL whole.
        ("x http://t.example/announce?password=FAKEPW1&y<z end", f"x {REDACTED_URL}<z end"),
        (
            "x http%3A%2F%2Ft.example%2Fannounce%3Fpassword%3DFAKEPW1%26y<z end",
            f"x {REDACTED_URL}<z end",
        ),
    ],
)
def test_text_after_a_tracker_url_is_kept(text: str, expected: str) -> None:
    assert redact(text) == expected


def _encoded(text: str) -> str:
    for plain, encoded in (("://", "%3A%2F%2F"), ("=", "%3D"), (":", "%3A"), ("/", "%2F")):
        text = text.replace(plain, encoded)
    return text.replace("?", "%3F").replace("&", "%26")


def test_an_encoded_joined_list_keeps_a_plain_url_after_a_tracker_url() -> None:
    out = redact("http%3A%2F%2Ft1.example%2Fannounce%2Chttp%3A%2F%2Fdocs.example%2Fpage")
    assert out.startswith("[REDACTED-URL]")
    assert out.endswith("http%3A%2F%2Fdocs.example%2Fpage")


def test_every_url_in_an_encoded_tracker_list_is_redacted() -> None:
    text = (
        "magnet:?xt=urn:btih:x&tr=https%3A%2F%2Ft1.example%2Fannounce"
        f"&tr=https%3A%2F%2Ft2.example%2F{PASSKEY}%2Fannounce"
    )
    assert PASSKEY not in redact(text)


@pytest.mark.parametrize(
    "text",
    ["ratingKey=12345", "rating_key=12345", "session_key=7", "hotkey: F5", '"ratingKey": "123"'],
)
def test_identifier_keys_are_left_intact(text: str) -> None:
    assert redact(text) == text


def test_jwt_scan_is_fast_on_repeated_headers() -> None:
    started = time.perf_counter()
    redact("eyJ-" * 50_000, max_length=200_000)
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("token=Bearer fake-abc123", "fake-abc123"),
        ("password=Basic fake-xyz", "fake-xyz"),
        ("apikey: Token fake-tok-1", "fake-tok-1"),
        ('auth="Bearer fake-abc123"', "fake-abc123"),
        ("x_auth=fake-auth-0000", "fake-auth-0000"),
        ("upstream said: bearer fake-bearer-0000 was rejected", "fake-bearer-0000"),
        ("Authorization: Bearer fake-abc123", "fake-abc123"),
        ('{"token": "Bearer fake-abc123"}', "fake-abc123"),
        ("token=Bearer%20fake-abc123", "fake-abc123"),
        ("token=Bearer" + " " * 40 + "fake-abc123", "fake-abc123"),
        ("rejected: Bearer QWxhZGRpbjpvcGVu==", "QWxhZGRpbjpvcGVu"),
        ("rejected: Bearer abc.defghijk", "defghijk"),
        ("rejected: Bearer " + "abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstuvwxyz"),
        ("rejected: Bearer YnfOLePIcBJusBbFCVtYUDs=.", "YnfOLePIcBJusBbFCVtYUDs"),
        (
            'X-Emby-Authorization: MediaBrowser Token="fake-SECRETtok0123", Client="x"',
            "fake-SECRETtok",
        ),
        (
            'x-emby-authorization=MediaBrowser Token="fake-SECRETtok0123", Client="x"',
            "fake-SECRETtok",
        ),
        ('emby_authorization: MediaBrowser Token="fake-SECRETtok0123"', "fake-SECRETtok"),
        ('auth: MediaBrowser Token="fake-SECRETtok0123"', "fake-SECRETtok"),
        ('authorization=MediaBrowser Token="fake-SECRETtok0123"', "fake-SECRETtok"),
        ('authorization=Token token="fake-SECRETtok0123"', "fake-SECRETtok"),
        ("X-Emby-Token: fake-SECRETtok0123", "fake-SECRETtok"),
        ("token=Bearer\tfake-abc123", "fake-abc123"),
        ("password=Basic ZmFrZTpmYWtlcGFzcw==", "ZmFrZTpmYWtlcGFzcw"),
        ("password=Basic ZmFrZTpmYWtlcGFzcw=", "ZmFrZTpmYWtlcGFzcw"),
        ("token=Bearer Zk3xQ9vLm2Rt8==", "Zk3xQ9vLm2Rt8"),
        ("token=Basic ZmFrZTpmYWtlcGFzcw==&b=2", "ZmFrZTpmYWtlcGFzcw"),
        ('auth=MediaBrowser Client="a", Token="fake-SECRETtok0123"', "fake-SECRETtok"),
        ("login failed (password=Basic ZmFrZTpmYWtlcGFzcw=)", "ZmFrZTpmYWtlcGFzcw"),
        ("login failed: password=Basic ZmFrZTpmYWtlcGFzcw=.", "ZmFrZTpmYWtlcGFzcw"),
        ("[token=Bearer Zk3xQ9vLm2Rt8=]", "Zk3xQ9vLm2Rt8"),
        ("url=http://h/?token=Bearer Zk3xQ9vLm2Rt8=)", "Zk3xQ9vLm2Rt8"),
        ("token=Bearer Zk3xQ9vLm2Rt8='", "Zk3xQ9vLm2Rt8"),
        ("token=Bearer abcdefgh=ijklmnopqrstuvwx", "ijklmnopqrstuvwx"),
        ("(token=Token Zk3xQ9vLm2Rt8=)", "Zk3xQ9vLm2Rt8"),
        # A key with spaces on both sides of its "=" is a key, not the scheme's value.
        ("auth=Token token = fake-SECRETtok0123", "fake-SECRETtok"),
        ('auth=MediaBrowser Token = "fake-SECRETtok0123", Client="x"', "fake-SECRETtok"),
        ("authorization=Token\ttoken\t=\tfake-SECRETtok0123", "fake-SECRETtok"),
        ('auth=Digest username="u", response = "' + "a" * 32 + '"', "a" * 32),
        ('authorization: Token token = "fake-SECRETtok0123"', "fake-SECRETtok"),
        # A word with spaces after its "=" may itself be the secret: both go.
        ("token=Token fake-SECRETtok01 = fake-OTHERtok02", "fake-SECRETtok01"),
        ("token=Token fake-SECRETtok01 = fake-OTHERtok02", "fake-OTHERtok02"),
        # A value after a word that is a scheme or a key is still found by its own pass.
        ("auth=Token abc = Bearer fake-SECRETtok0123", "fake-SECRETtok"),
        ("auth=token key =   token =fake-SECRETtok0123", "fake-SECRETtok"),
        ("sid=Digest user= abc=token= fake-SECRETtok0123", "fake-SECRETtok"),
        # Base64 padding then text: the value is still the scheme's.
        ("token=Token Zk3xQ9vLm2Rt8= x", "Zk3xQ9vLm2Rt8"),
        ("token=Token Zk3xQ9vLm2Rt8=  then", "Zk3xQ9vLm2Rt8"),
    ],
)
def test_a_credential_after_an_auth_scheme_is_removed(text: str, secret: str) -> None:
    assert secret not in redact(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("the bearer of bad news", "the bearer of bad news"),
        ("Basic settings saved", "Basic settings saved"),
        ("token=Bearer", f"token={REDACTED}"),
        ("Basic auth: enabled", f"Basic auth: {REDACTED}"),
        ("Bearer authentication failed", "Bearer authentication failed"),
        ("the bearer instrument was issued", "the bearer instrument was issued"),
        ("bearer certificates expire tomorrow.", "bearer certificates expire tomorrow."),
        ("the pall bearer remembered everything", "the pall bearer remembered everything"),
        ("Bearer authentication.", "Bearer authentication."),
        (
            "WWW-Authenticate: Bearer\n2026-12-16T12:00:00 INFO started",
            "WWW-Authenticate: Bearer\n2026-12-16T12:00:00 INFO started",
        ),
    ],
)
def test_scheme_words_in_ordinary_text(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_bearer_scan_is_fast_on_adversarial_input() -> None:
    for text in ("bearer " * 15_000, "Bearer " + " " * 100_000, "Bearer " + "a" * 100_000 + "1"):
        started = time.perf_counter()
        redact(text, max_length=200_000)
        assert time.perf_counter() - started < 1.0


_AFTER_A_NESTED_MARKER = (
    "x https://t.example/announce?next=https://h.example/?auth=Token token = FAKEPW1XYZ end"
)


def test_a_value_after_a_marker_at_a_nested_urls_end_is_redacted() -> None:
    # Round 6 of #4: masking the nested URL before the after-marker pass took the marker with it,
    # and left the value after it.
    assert "FAKEPW1XYZ" not in redact(_AFTER_A_NESTED_MARKER)
    assert "FAKEPW1XYZ" not in redact(redact(_AFTER_A_NESTED_MARKER, keep_marks=True))


def test_a_value_after_a_held_mark_at_a_nested_urls_end_is_redacted() -> None:
    text = "x https://t.example/announce?n=https://h.example/?a=fakeheldvalue1 = FAKEPW1XYZ end"
    with holding(HeldSecrets(["fakeheldvalue1"])):
        once = redact(text)
        kept = redact(text, keep_marks=True)
        twice = redact(kept)
    assert "FAKEPW1XYZ" not in once
    assert "FAKEPW1XYZ" not in twice
    assert "fakeheldvalue1" not in kept


def test_an_autobrr_error_with_a_nested_tracker_url_keeps_its_redaction() -> None:
    # autobrr redacts with keep_marks, then again in message().
    [error] = autobrr._errors("network.error", [f"irc: {_AFTER_A_NESTED_MARKER}"])
    assert "FAKEPW1XYZ" not in error


def test_text_redacted_again_later_keeps_its_nested_url_for_that_pass() -> None:
    # With keep_marks the nested URL is left, its marker closed, so the later pass reads its keys.
    kept = redact(
        "x https://t.example/announce?n=https://h.example/?password=FAKEPW1XYZ end",
        keep_marks=True,
    )
    assert kept == f"x {REDACTED_URL}https://h.example/?password={REDACTED} end"


@pytest.mark.parametrize("before", range(4080, 4100))
def test_a_pass_that_takes_part_of_an_open_marker_leaves_no_private_character(
    before: int,
) -> None:
    # A bounded pass can stop inside an open marker; its "]" is then given, as on main.
    text = f"password={'a' * before}https://t.example/announce?x=https://h.example/KEYPART end"
    for each in (
        text,
        text.replace("?x=https://h.example/KEYPART", "?passkey= FAKEPW1"),
        text.replace("?x=https://h.example/KEYPART", '?token:"FAKEPW1"'),
    ):
        for out in (
            redact(each, max_length=20_000),
            redact(each, max_length=20_000, keep_marks=True),
        ):
            assert not set(out) & {"\ue000", "\ue001", "\ue002"}


@pytest.mark.parametrize("before", range(2025, 2050))
def test_an_encoded_tracker_url_cut_at_its_bound_leaves_no_private_character(before: int) -> None:
    text = f"x http%3A%2F%2Ft.example%2Fannounce{'a' * before}http://h.example/announce=http://k"
    assert "\ue000" not in redact(text, max_length=20_000)
