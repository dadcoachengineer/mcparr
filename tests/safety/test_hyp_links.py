"""Rule C (#367): the newer masking code, with strategies of its own.

- ``links.py`` (#444): the key in a tracker's download link, built from parts: a scheme or none, a
  host, a word of a download, a number, the key as a path part or a ``passkey`` parameter; written
  plain, percent-encoded once or twice, JSON-escaped once or twice, nested in another link, inside
  JSON, with text before and after, and cut at any place.
- ``logins.py`` (#476): the user name and the password in an IPTV link's path or query, in the same
  forms.
- ``release_names.py`` (#384, #443): a host name next to a release's name is not shown.

The planted values are never held: only the shape of the text finds them. The oracle is
``hyp_gen.leaked``, a piece of 2 characters or more.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mcparr.kinds.common import message, text
from mcparr.safety.redact import redact
from mcparr.safety.release_names import HOST_NAME, keep_known_names
from safety.hyp_gen import (
    download_links,
    hosts_among_releases,
    leaked,
    login_links,
    tuned,
    words_at_cut,
)


def _leak(secrets: list[str], value: str, limit: int) -> tuple[str, str] | None:
    """The way that shows a piece of ``secrets`` in ``value`` cut at ``limit``, and the piece."""
    ways = {
        "redact": (redact(value, max_length=limit), limit),
        "text": (text("svc", "f", value, max_length=limit) or "", limit),
        "message": (message("svc", "f", value) or "", 500),
    }
    for name, (answer, cut) in ways.items():
        piece = leaked(secrets, answer, words_cut=words_at_cut(value, cut))
        if piece is not None:
            return name, piece
    return None


@tuned(500)
@given(download_links(), st.data())
def test_a_key_in_a_download_link_shows_at_no_cut(
    case: tuple[str, str], data: st.DataObject
) -> None:
    value, key = case
    limit = data.draw(st.integers(1, len(value) + 8))
    assert _leak([key], value, limit) is None, (value, limit)


@tuned(500)
@given(login_links(), st.data())
def test_a_login_in_a_stream_link_shows_at_no_cut(
    case: tuple[str, list[str]], data: st.DataObject
) -> None:
    value, secrets = case
    limit = data.draw(st.integers(1, len(value) + 8))
    assert _leak(secrets, value, limit) is None, (value, limit)


@tuned(300)
@given(hosts_among_releases())
def test_a_host_name_beside_a_release_name_is_not_shown(case: tuple[str, list[str]]) -> None:
    value, labels = case
    assert leaked(labels, keep_known_names(HOST_NAME, value)) is None, value


def test_a_user_name_in_a_percent_encoded_query_link_is_hidden() -> None:
    """A link written whole in percent-encoding (as a redirect's parameter holds one) has its
    password hidden and its user name shown. The plain link hides both."""
    link = "redirect=http%3A%2F%2Ftv.example.net%2Fget.php%3Fusername%3Dbgbgq%26password%3Dqzq3z"
    assert "bgbgq" not in redact(link)


def test_a_login_in_a_stream_link_with_an_ipv6_host_nested_in_a_link_is_hidden() -> None:
    """The same link with a host name, or not nested, hides both parts."""
    link = "https://r.example/go?u=https://[2001:db8::1]:9091/live/bgbgq/qzq3z/1"
    assert "bgbgq" not in redact(link)


def test_a_key_in_a_link_with_an_ipv6_host_nested_in_a_link_is_hidden_at_a_cut() -> None:
    """The key's first characters show where the text is cut inside the key: the nested link is
    not read, so only the key's shape (32 hex digits) hides it, and a cut one is shorter."""
    key = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    link = f"https://r.example/go?u=https://[2001:db8::1]:9091/rss/{key}/1.torrent"
    assert "a1b2c3" not in redact(link, max_length=60)


def test_a_login_in_a_stream_link_with_an_address_and_no_scheme_is_hidden() -> None:
    """With a host name for the host, or with a scheme, both parts of the login are hidden: here
    the user name and the password show, the address alone is masked."""
    link = "connecting 192.0.2.19:8080/live/bgbgq/qzq3z/12345.ts failed"
    assert "bgbgq" not in redact(link)
    assert "qzq3z" not in redact(link)


def test_a_key_in_a_download_link_with_an_address_and_a_port_and_no_scheme_is_hidden() -> None:
    """The same link with a host name, a scheme, or no port hides the key."""
    assert "bbbbq3z9z3j3g9z3" not in redact("192.0.2.19:9091/download/1/bbbbq3z9z3j3g9z3")
    assert "bbbbq3z9z3j3g9z3" not in redact("//[2001:db8::1]:9091/download/1/bbbbq3z9z3j3g9z3")


def test_a_link_whose_host_a_pass_hid_is_read_as_a_link_whatever_the_host_was() -> None:
    """The address is hidden before the rules for links look (#527): a marker is a host, with a
    port, in brackets, numbered, a sentinel's, and a held host with no dot, with or without a
    scheme. The rules never depend on what the host was."""
    key = "bbbbq3z9z3j3g9z3"
    for host in (
        "[REDACTED-IP]:9091",
        "[REDACTED-IP-3]:9091",
        "[[REDACTED-IP]]:9091",
        "[REDACTED-HOST]",
        "[REDACTED-IP~0123abcd]",
        "[REDACTED-USER^0123abcd]",
        "zqmcparrheldzq",
        "zqmcparrheldzq:9091",
    ):
        for front in ("", "x ", "GET ", "//", "https://"):
            link = f"{front}{host}/download/1/{key}"
            assert key not in redact(link), link
            login = f"{front}{host}/live/bgbgq/qzq3z/1.ts"
            found = redact(login)
            assert "bgbgq" not in found, login
            assert "qzq3z" not in found, login


def test_a_marker_is_not_a_host_in_a_text_that_is_no_link() -> None:
    for line in ("[REDACTED]/live/", "see [REDACTED]/x and live", "[REDACTED-IP] live/a/b"):
        assert redact(line) == line


def test_a_cut_inside_a_key_in_a_nested_link_with_an_ipv6_host_is_hidden_at_every_length() -> None:
    key = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    link = f"https://r.example/go?u=https://[2001:db8::1]:9091/rss/{key}/1.torrent"
    for limit in range(1, len(link) + 1):
        assert "a1b2" not in redact(link, max_length=limit), limit


def test_a_query_is_read_as_deeply_as_a_path_is() -> None:
    for line in (
        "http://tv.example/get.php%3Fusername%3Dbgbgq%26password%3Dqzq3z",
        "http%253A%252F%252Ftv.example%252Fget.php%253Fusername%253Dbgbgq%2526password%253Dqzq3z",
        "http%3A%2F%2Ftv.example%2Fget.php%3Fusername%3Dbgbgq%26amp%3Bpassword%3Dqzq3z",
        "http%3A%2F%2Ftv.example%2Fget.php%3Fusername%3Dbgbgq%5Cu0026password%3Dqzq3z",
        "https%3A%2F%2Ftv.example%2Fget.php%3Fpassword%3Dqzq3z%3Busername%3Dbgbgq",
    ):
        found = redact(line)
        assert "bgbgq" not in found, line
        assert "qzq3z" not in found, line


def test_a_key_in_a_percent_encoded_link_with_no_scheme_or_a_double_encoded_d_is_hidden() -> None:
    key = "bbbbq3z9z3j3g9z3"
    for line in (
        f"tv.example.net%2Fdownload%2F1%2F{key}",
        f"192.0.2.19%3A9091%2Fdownload%2F1%2F{key}",
        f"%5B2001%3Adb8%3A%3A1%5D%3A9091%2Fdownload%2F1%2F{key}",
        f"https%253A%252F%252Fhost.example%252Fd%252F1%252F{key}",
    ):
        assert key not in redact(line), line


@pytest.mark.parametrize(
    "host",
    [
        "192.0.2.1.nip.io:8080",
        "192.0.2.1.sslip.io",
        "tv.192.0.2.5",
        "2001-db8--1.sslip.io",
        "[2001:db8::1].example.net",
        "[REDACTED-IP][REDACTED-IP]",
        "[REDACTED-USER-1]@[REDACTED-IP]",
        "[REDACTED-IP]\\u003a8080",
    ],
)
def test_a_host_that_has_a_marker_in_its_name_is_still_a_host(host: str) -> None:
    found = redact(f"{host}/live/bgbgq/qzq3z/1.ts")
    assert "bgbgq" not in found, found
    assert "qzq3z" not in found, found
    query = redact(f"{host}/get.php?username=bgbgq&password=qzq3z")
    assert "bgbgq" not in query, query
    assert "qzq3z" not in query, query


def test_a_name_in_a_query_that_is_encoded_deeper_than_it_is_read_has_its_value_hidden() -> None:
    def name(word: str, times: int) -> str:
        # The first letter, percent-encoded ``times`` times (``%75``, ``%2575``, ``%252575``).
        return "%" + "25" * (times - 1) + f"{ord(word[0]):02x}" + word[1:]

    for times in range(1, 11):
        user, password = name("username", times), name("password", times)
        for line in (
            f"http://tv.example/get.php?{user}=bgbgq&{password}=qzq3z",
            f"http%3A%2F%2Ftv.example%2Fget.php%3F{user}%3Dbgbgq%26{password}%3Dqzq3z",
        ):
            found = redact(line)
            assert "bgbgq" not in found, (times, found)
            assert "qzq3z" not in found, (times, found)


def test_the_depth_of_a_name_is_read_to_the_end_and_not_one_level() -> None:
    found = redact("http://tv.example/get.php?%2575sername=bgbgq&%2570assword=qzq3z")
    assert "bgbgq" not in found, found
    assert "qzq3z" not in found, found


@pytest.mark.parametrize("glue", ["%3B", ";", "&amp%3B", "&amp;", "%26amp%3B", "\\u0026"])
def test_the_separators_of_a_query_in_every_form_split_its_items(glue: str) -> None:
    for encoded in (False, True) if "\\" not in glue else (False,):
        eq = "%3D" if encoded else "="
        mark = "%3F" if encoded else "?"
        line = f"http://tv.example/get.php{mark}username{eq}bgbgq{glue}password{eq}qzq3z"
        found = redact(line)
        assert "bgbgq" not in found, found
        assert "qzq3z" not in found, found


def test_a_query_start_written_as_a_json_escape_is_looked_for() -> None:
    found = redact("http://tv.example/get.php%5Cu003fusername=bgbgq&password=qzq3z")
    assert "bgbgq" not in found, found


def test_a_name_encoded_a_few_times_is_read_and_a_name_that_is_no_secret_stays() -> None:
    # Read three times it is ``page``: no login, so nothing changes. Past the depth that is read,
    # the value is hidden (see the test above).
    line = "http://tv.example/get.php?username=5&%252570age=2&sort=asc"
    assert redact(line) == line


def test_an_encoded_ipv6_host_after_a_hidden_user_name_is_a_host() -> None:
    key = "bbbbq3z9z3j3g9z3"
    found = redact(f"[REDACTED-USER-1]@%5B2001%3Adb8%3A%3A1%5D%3A9091%2Fdownload%2F1%2F{key}")
    assert key not in found, found
    found = redact(
        "[REDACTED-USER-1]@%5B2001%3Adb8%3A%3A1%5D%2Fget.php%3Fusername%3Dbgbgq%26password%3Dx"
    )
    assert "bgbgq" not in found, found


def test_a_name_that_is_no_secret_is_read_up_to_six_times_and_hidden_past_that() -> None:
    """``_MOST_DECODED``: ``page`` written with its first letter percent-encoded 1 to 6 times is
    read, and so is no secret and its value stays; 7 times or more it is not read and the value is
    hidden. One level more or less would move this line."""

    def name(times: int) -> str:
        return "%" + "25" * (times - 1) + f"{ord('p'):02x}" + "age"

    for times in range(1, 11):
        line = f"http://tv.example/get.php?{name(times)}=2&sort=asc"
        found = redact(line)
        if times <= 6:
            assert found == line, (times, found)
        else:
            assert "[REDACTED]" in found, (times, found)
            assert "=2&" not in found, (times, found)


@pytest.mark.parametrize("local", ["bob", "j.smith", "Name_1", "a-b"])
def test_a_mail_before_a_path_is_no_host_and_a_hidden_user_before_it_is(local: str) -> None:
    """The ``@`` rule of ``_ANY_LINK``: ``bob@/download/1/KEY`` is not read as a link (the text is
    left as it is), while the same path after a marker and an ``@`` is."""
    key = "bbbbq3z9z3j3g9z3"
    text = f"{local}@/download/1/{key}"
    assert redact(text) == text
    marked = f"[REDACTED-USER-1]@/download/1/{key}"
    assert key not in redact(marked)
