"""A passkey in the path of a download, RSS or torrent link is hidden (#444).

The keys are made up: hex, small letters and digits, capitals with both, and small letters alone, at
16 to 40 characters. Of the small-letter keys, a few that read as words are shown, which the
changelog says (the numbers are measured there); the keys below are ones that do not.
"""

from __future__ import annotations

import random
import string
import time

import pytest
from masking_autobrr import read_errors

from mcparr.kinds.common import text as fenced
from mcparr.safety.links import hide_download_links, is_plain
from mcparr.safety.redact import HELD_MARK, HeldSecrets, holding, redact

KEYS = {
    "hex16": "a3f09c71d25b84e6",
    "hex24": "a3f09c71d25b84e6c0ff12a7",
    "hex30": "a3f09c71d25b84e6c0ff12a7b95d3e",
    "lower+digits16": "k7q2x9m4zt8w3b5r",
    "lower+digits24": "k7q2x9m4zt8w3b5rn6y1c0pd",
    "lower+digits40": "k7q2x9m4zt8w3b5rn6y1c0pdh5v8j3s2f4g9a7l1",
    "mixed16": "Qk7Zx9Mt4Wb3Rn6Y",
    "mixed24": "Qk7Zx9Mt4Wb3Rn6Yc0Pd5Vh8",
    "lower20": "qkzxmtwbrnycpdhvjsfg",
    "lower32": "qkzxmtwbrnycpdhvjsfgalmqrtwxzbkd",
}
FORMS = {
    "plain": "https://tracker.example/download/12345/{}",
    "torrent": "https://tracker.example/torrent/12345/{}",
    "rss": "http://tracker.example/rss/{}",
    "file": "https://tracker.example/download.php/12345/{}/Some.Release.2023.torrent",
    "dl": "https://tracker.example/dl/{}.torrent",
    "port": "https://tracker.example:8443/download/{}",
    "address": "http://192.0.2.10:8080/rss/download/{}",
    "percent": "https%3A%2F%2Ftracker.example%2Fdownload%2F12345%2F{}",
    "percent lower": "https%3a%2f%2ftracker.example%2fdownload%2f12345%2f{}",
    "json": r"https:\/\/tracker.example\/download\/12345\/{}",
    "json u": r"https:\u002f\u002ftracker.example\u002fdownload\u002f12345\u002f{}",
    "upper": "HTTPS://tracker.example/DOWNLOAD/12345/{}",
}
AROUND = [
    "{}",
    "GET {} returned 403",
    '"{}"',
    "'{}'",
    "({}) - status code: 403",
    "[{}]",
    "<{}>",
    "{{{}}}",
    '{{"url":"{}","id":5}}',
    "see {}, then {}.",
    "{}\n",
    "`{}`",
]


@pytest.mark.parametrize("key", KEYS.values(), ids=KEYS)
@pytest.mark.parametrize("form", FORMS.values(), ids=FORMS)
@pytest.mark.parametrize("around", AROUND)
def test_a_key_in_a_download_link_is_hidden_in_every_form(key: str, form: str, around: str) -> None:
    link = form.replace("{}", key)
    shown = redact(around.replace("{}", link))
    assert key not in shown
    assert key[:8] not in shown
    assert key[-8:] not in shown


@pytest.mark.parametrize(
    "link",
    [
        "https://tracker.example/download/12345/Some.Movie.2023.1080p.WEB-DL.DDP5.1.H.264-GRP.torrent",
        "https://tracker.example/torrents/download/Example.Show.S02E10.720p.HDTV.x264-GRP",
        "https://tracker.example/download.php/12345/Some+Movie+2025+1080p+BluRay+x264-GRP.torrent",
        "https://tracker.example/rss/the-lord-of-the-rings-the-fellowship-of-the-ring",
        "https://tracker.example/rss/feed.xml",
        "https://tracker.example/download/1234567890123456789012",
        "https://tracker.example/download/550e8400-e29b-41d4-a716-446655440000",
        "https://tracker.example/download/2024-12-24-weekly-build-17",
        "https://tracker.example/download/internationalization",
        "https://cdn.example/download/files/ExampleApplicationInstallerSetupWindows64bit.msi",
        "https://github.com/org/repo/releases/download/v1.2.3/app_1.2.3_linux_amd64.tar.gz",
        "https://example.org/download/Sonarr.main.4.0.9.2244.linux-x64.tar.gz",
        "https://example.org/api/v3/series/lookup",
        "ghcr.io/example/my-very-long-image-name-for-testing:v1.2.3",
        "https://example.org/blog/ExampleApplicationInstallerSetup",
    ],
)
def test_realistic_links_are_left_as_they_were(link: str) -> None:
    assert redact(f"fetched {link} in 0.4s") == f"fetched {link} in 0.4s"


def test_a_link_with_no_download_word_in_its_path_is_not_read_for_keys() -> None:
    # What is not recognized, as the docs say: a key at a path that names no download.
    link = "https://tracker.example/api/k7q2x9m4zt8w3b5rn6y1"
    assert redact(link) == link


def test_only_the_path_is_read_not_the_query_or_the_host() -> None:
    link = "https://download.example/page?next=k7q2x9m4zt8w3b5rn6y1c0pd"
    assert redact(link) == link


@pytest.mark.parametrize(
    ("run", "plain"),
    [
        ("1234567890123456789012", True),
        ("ExampleApplicationInstallerSetupWindows64bit", True),
        ("internationalization", True),
        ("k7q2x9m4zt8w3b5r", False),
        ("a3f09c71d25b84e6", False),
        ("Qk7Zx9Mt4Wb3Rn6Y", False),
        ("qkzxmtwbrnycpdhv", False),
        ("Example123456789Setup", False),
        ("aeiouaeiouaeiostrngth", False),
    ],
)
def test_what_is_plain(run: str, plain: bool) -> None:
    assert is_plain(run) is plain


def test_a_held_value_in_a_path_hides_the_run_it_is_in() -> None:
    held = HeldSecrets(["fake-api-key-0000"])
    with holding(held):
        shown = redact("GET https://tracker.example/download/12/abc-fake-api-key-0000-def/x ok")
    assert "fake-api-key" not in shown
    assert "0000" not in shown
    with holding(held):
        shown = redact("GET https://tracker.example/download/12/abcfakeapikey0000/x")
    assert HELD_MARK not in shown


@pytest.mark.parametrize("start", range(0, 560, 7))
def test_a_cut_never_leaves_a_piece_of_a_key(start: int) -> None:
    key = KEYS["lower+digits40"]
    line = "x" * start + " " + f"https://tracker.example/download/12345/{key} ok " + "y" * 40
    shown = fenced("docker", "log.line", line, max_length=500) or ""
    assert key[:8] not in shown
    assert key[-8:] not in shown
    assert key[12:20] not in shown


def test_a_link_cut_by_the_redactors_own_limit_keeps_no_key() -> None:
    key = KEYS["lower+digits40"]
    full = f"GET https://tracker.example/download/12345/{key}"
    for end in range(len(full) - 40, len(full) + 1):
        shown = redact(full + " tail", max_length=end)
        assert key[:12] not in shown, (end, shown)


def test_the_words_alone_change_no_text() -> None:
    text = "failed to download the rss torrent: dl is slow, https://x"
    assert redact(text) == text


@pytest.mark.timing
@pytest.mark.parametrize(
    "unit",
    [
        "https://tracker.example/download/12345/Some.Movie.2023.1080p.torrent ",
        "http%3A%2F%2F" * 4,
        "http://download/" * 4,
        "https://h/rss/" + "ab" * 40 + " ",
        r"http:\/\/h\/dl\/",
        "https://h/download/" + "/" * 20,
        "https://" + "a" * 100,
    ],
)
def test_the_time_grows_with_the_text_not_faster(unit: str) -> None:
    def took(n: int) -> float:
        text = unit * n
        started = time.perf_counter()
        hide_download_links(text, "[REDACTED]")
        return time.perf_counter() - started

    small, large = took(2_000), took(32_000)
    assert large < 3.0
    assert large < max(small, 0.005) * 16 * 3


def test_a_long_path_before_the_key_does_not_keep_it_from_being_read() -> None:
    key = KEYS["lower+digits24"]
    path = "/".join(["segment"] * 3000)
    shown = redact(f"https://tracker.example/download/{path}/{key}")
    assert key not in shown


# --- autobrr's errors: the path of a link is hidden whole -----------------------------------------


def _error(line: str, values: list[str] | None = None) -> str:
    [found] = read_errors("push.rejection", [line], values or [])
    return found


@pytest.mark.parametrize("key", KEYS.values(), ids=KEYS)
@pytest.mark.parametrize("form", FORMS.values(), ids=FORMS)
def test_no_part_of_a_download_links_path_shows_in_autobrr_s_errors(key: str, form: str) -> None:
    line = (
        "could not download torrent file for release: x: unrecoverable error downloading torrent "
        f"({form.replace('{}', key)}) - status code: 403 - check indexer keys for Example Tracker"
    )
    shown = _error(line)
    assert key[:8] not in shown
    assert key[-8:] not in shown
    assert "tracker.example" not in shown
    assert "[REDACTED]" in shown


def test_a_key_that_reads_as_words_is_hidden_in_autobrr_s_errors() -> None:
    key = "abandonedgardenwalkers"
    assert key not in _error(f"file (https://tracker.example/download/12/{key}) - status code: 403")


def test_the_two_forms_of_a_link_in_a_push_error() -> None:
    first = _error(
        'issue from proxy: Get "https://tracker.example/download.php/1234567/'
        'Some+Movie+2025+1080p+BluRay+x264-TESTGRP.torrent?torrent_pass=k7q2x9m4zt8w3b5r": '
        "proxyconnect tcp: dial tcp: lookup proxy.example: no such host"
    )
    assert "k7q2x9m4zt8w3b5r" not in first
    assert "TESTGRP" not in first
    assert "download.php" not in first
    assert 'Get "https://[REDACTED-HOST]/[REDACTED]?torrent_pass=[REDACTED]": proxyconnect' in first
    second = _error(
        "file (https://tracker.example/tor/download.php?tid=1234567) - status code: 401 - "
        "check indexer keys for Example Tracker"
    )
    assert "file (https://[REDACTED-HOST]/[REDACTED]?tid=1234567) - status code: 401" in second


def test_a_name_outside_a_link_still_reads_whole() -> None:
    for name in ("Some Movie 2025 1080p BluRay x264-TESTGRP", "Some.Movie.2025.1080p.mkv"):
        assert name in _error(f"torrent {name} not found on Example Tracker (404) - retrying")


def test_a_link_with_no_path_is_left_alone() -> None:
    assert "https://[REDACTED-HOST] refused" in _error("Get https://tracker.example refused")
    assert "https://[REDACTED-HOST]/ refused" in _error("Get https://tracker.example/ refused")


def test_autobrr_hides_a_path_beside_a_held_value() -> None:
    held = HeldSecrets(["fake-api-key-0000"])
    with holding(held):
        shown = _error("push: http://tracker.example/download/1/fake-api-key-0000/x failed")
    assert "fake-api-key" not in shown
    assert "/download" not in shown


def test_random_keys_of_every_length_are_hidden_in_autobrr_s_errors() -> None:
    rng = random.Random(444)  # noqa: S311
    alphabet = string.ascii_letters + string.digits
    for _ in range(300):
        key = "".join(rng.choice(alphabet) for _ in range(rng.randint(8, 48)))
        shown = _error(f"file (https://tracker.example/download/12/{key}) - status code: 403")
        assert key[:6] not in shown
