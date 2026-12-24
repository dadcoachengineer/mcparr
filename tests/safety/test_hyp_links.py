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


@pytest.mark.xfail(strict=True, reason="found by Hypothesis (#367): not fixed here")
def test_a_user_name_in_a_percent_encoded_query_link_is_hidden() -> None:
    """A link written whole in percent-encoding (as a redirect's parameter holds one) has its
    password hidden and its user name shown. The plain link hides both."""
    link = "redirect=http%3A%2F%2Ftv.example.net%2Fget.php%3Fusername%3Dbgbgq%26password%3Dqzq3z"
    assert "bgbgq" not in redact(link)


@pytest.mark.xfail(strict=True, reason="found by Hypothesis (#367): not fixed here")
def test_a_login_in_a_stream_link_with_an_ipv6_host_nested_in_a_link_is_hidden() -> None:
    """The same link with a host name, or not nested, hides both parts."""
    link = "https://r.example/go?u=https://[2001:db8::1]:9091/live/bgbgq/qzq3z/1"
    assert "bgbgq" not in redact(link)


@pytest.mark.xfail(strict=True, reason="found by Hypothesis (#367): not fixed here")
def test_a_key_in_a_link_with_an_ipv6_host_nested_in_a_link_is_hidden_at_a_cut() -> None:
    """The key's first characters show where the text is cut inside the key: the nested link is
    not read, so only the key's shape (32 hex digits) hides it, and a cut one is shorter."""
    key = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    link = f"https://r.example/go?u=https://[2001:db8::1]:9091/rss/{key}/1.torrent"
    assert "a1b2c3" not in redact(link, max_length=60)


@pytest.mark.xfail(strict=True, reason="found by Hypothesis (#367): not fixed here")
def test_a_login_in_a_stream_link_with_an_address_and_no_scheme_is_hidden() -> None:
    """With a host name for the host, or with a scheme, both parts of the login are hidden: here
    the user name and the password show, the address alone is masked."""
    link = "connecting 192.0.2.19:8080/live/bgbgq/qzq3z/12345.ts failed"
    assert "bgbgq" not in redact(link)
    assert "qzq3z" not in redact(link)


@pytest.mark.xfail(strict=True, reason="found by Hypothesis (#367): not fixed here")
def test_a_key_in_a_download_link_with_an_address_and_a_port_and_no_scheme_is_hidden() -> None:
    """The same link with a host name, a scheme, or no port hides the key."""
    assert "bbbbq3z9z3j3g9z3" not in redact("192.0.2.19:9091/download/1/bbbbq3z9z3j3g9z3")
    assert "bbbbq3z9z3j3g9z3" not in redact("//[2001:db8::1]:9091/download/1/bbbbq3z9z3j3g9z3")
