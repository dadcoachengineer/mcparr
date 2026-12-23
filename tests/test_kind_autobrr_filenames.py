"""A file or release name in an autobrr error is not read as a host name (#384), and a host name
in the same error, wherever it stands, is still hidden.

The rule: a run of letters, digits and hyphens between dots that ends in the extension of a media,
subtitle, archive or torrent file is shown, unless a label of it could end a host name, carries a
held value, or looks like a key. Everything else the host-name pass matches is hidden as before.
"""

from __future__ import annotations

import time

import pytest
from masking_autobrr import read_errors, traced

from mcparr.kinds import autobrr as ab
from mcparr.safety.redact import REDACTED_HOST, HeldSecrets, holding

FILM = "Some.Film.2023.1080p.WEB.H264-GRP"
RELEASE = "Some.Release.Name.2023"


def shown(text: str, values: tuple[str, ...] = ()) -> str:
    [found] = read_errors("network.error", [text], values)
    return found


@pytest.mark.parametrize(
    "name",
    [
        f"{RELEASE}.mkv",
        f"{FILM}.mkv",
        f"{FILM}.MKV",
        f"{FILM}.Mp4",
        f"{FILM}.mp4",
        f"{FILM}.m4v",
        "Show.Name.S01E02.720p.WEB-DL.DDP5.1.H.264-NTb.avi",
        "Show.Name.S01E02.en.srt",
        "Show.Name.S01E02.ass",
        f"{RELEASE}.rar",
        f"{RELEASE}.7z",
        f"{RELEASE}.tar",
        f"{RELEASE}.torrent",
        f"{RELEASE}.flac",
        "Long-Slug-Title-With-Hyphens-2023-1080p-BluRay-Remux-Edition.mkv",
        "Amélie.2001.1080p.BluRay.x264.mkv",
        "My_Show_S01E01.mkv",
        "film.mkv",
        "Internationalization.2023.mkv",
        "a.b.mkv",
    ],
)
@pytest.mark.parametrize(
    "template",
    [
        "{}",
        "failed: /data/films/{}",
        "failed: {} refused",
        'failed: "{}"',
        "failed: '{}'",
        "failed: ({}),",
        "failed: [{}];",
        "failed: {}.",
        "failed: {}!",
        "failed: `{}`",
        "failed: C:\\Users\\x\\{}",
        "push rejected: https://example.org/download/12/{}",
        "push rejected: https://example.org/download/12/{}?x=1",
        "x=y&file={}&z=1",
    ],
)
def test_a_name_that_ends_in_a_file_extension_is_shown(name: str, template: str) -> None:
    found = shown(template.format(name))
    assert name.replace("&", "&amp;") in found
    assert ("example.org" in template) is (REDACTED_HOST in found)


def test_the_example_of_the_issue() -> None:
    found = shown("push rejected: https://example.org/download/12/Some.Release.Name.2023.mkv")
    assert found.endswith(
        f"push rejected: https://{REDACTED_HOST}/download/12/Some.Release.Name.2023.mkv<</>>"
    )
    assert shown("failed: /data/films/Some.Film.2023.1080p.WEB.H264-GRP.mkv").endswith(
        "failed: /data/films/Some.Film.2023.1080p.WEB.H264-GRP.mkv<</>>"
    )


def test_a_percent_encoded_name_is_not_a_host_name_to_begin_with() -> None:
    assert "Some%2ERelease%2E2023%2Emkv" in shown("failed: Some%2ERelease%2E2023%2Emkv")
    assert "Some%20Release%202023.mkv" in shown("failed: Some%20Release%202023.mkv")


@pytest.mark.parametrize(
    "text",
    [
        "irc.h1zq.example refused",
        "https://irc.h1zq.net/x refused",
        "https://irc.h1zq.net:6697/Some.Release.2023.mkv",
        "https://irc.h1zq.zip/Some.Release.2023.mkv",
        "irc.h1zq.mov:443",
        "irc.h1zq.ts down",
        "irc.h1zq.sub down",
        "irc.h1zq.rs down",
        "IRC.H1ZQ.ZIP down",
        "irc.h1zq.net. down",
        "xn--h1zq-9ra.example.net down",
        "Some.Release.2023.mkv at irc.h1zq.net",
        "irc.h1zq.net/Some.Release.2023.mkv",
        "/redirect/irc.h1zq.net/x",
        "/redirect/irc.h1zq.net/Some.Release.2023.mkv",
        "https://t.example.test/redirect/irc.h1zq.net/Some.Release.2023.mkv",
        "https://a.example.test/get?host=irc.h1zq.net&file=Some.Release.2023.mkv",
        "https://a.example.test/get?next=//irc.h1zq.zip/x#Some.Release.2023.mkv",
        '"irc.h1zq.net"',
        "<irc.h1zq.net>",
        "ops@irc.h1zq.example.com refused Some.Release.2023.mkv",
        "irc.h1zq.net.mkv",
        "irc.h1zq.net.torrent",
        "irc.h1zq.zip.mkv",
        "tracker.h1zq.example.mkv",
        "Some.Release.tracker.h1zq.net.2023.mkv",
        "Some.Release.2023.tracker.h1zq.net.mkv",
        "h1zq.mov.mkv",
        "irc.h1zq.ru.srt",
    ],
)
def test_a_host_name_stays_hidden_wherever_it_stands(text: str) -> None:
    found = shown(text)
    assert "h1zq" not in found.lower()
    assert "[REDACTED" in found


@pytest.mark.parametrize(
    "name",
    [
        f"{RELEASE}.zip",
        f"{RELEASE}.mov",
        f"{RELEASE}.ts",
        f"{RELEASE}.sub",
        f"{RELEASE}.rs",
        f"{FILM}",
        f"{RELEASE}.1080p-GRP",
        "Movie.2020.DE.WEB.mkv",
        "Some.Release.home.2023.mkv",
        "0123456789abcdef0123456789abcdef.torrent",
        "x.AbCdEfGhIjKlMnOpQrSt1234.mkv",
        "Qw3rTy9uIo1pAs2d.torrent",
        "kP9xLm2QvB7nZ4cR.mkv",
        "a1b2c3d4e5f6g7h8i9j0.torrent",
        "Some.Release.2023.txt",
    ],
)
def test_a_name_that_could_be_a_host_name_stays_hidden(name: str) -> None:
    assert name not in shown(f"failed: {name}")


def test_a_name_beside_a_held_value_is_hidden_with_it() -> None:
    server = ("irc.example.net",)
    assert (
        shown("irc.example.net.mkv", server)
        == "<<untrusted:autobrr.network.error>>[REDACTED-HOST]<</>>"
    )
    found = shown("got Some.Release.2023.mkv from irc.example.net", server)
    assert "Some.Release.2023.mkv" in found
    assert "irc.example.net" not in found
    for text in ("jdoe.Some.Release.2023.mkv", "Some.Release.jdoe.mkv", "x.jdoe.net.mkv"):
        with holding(HeldSecrets(["jdoe"])):
            assert "jdoe" not in shown(text)
    for text in ("Some.Release.2023.mkv", "Some.Release.2023.mkv jdoe"):
        with holding(HeldSecrets(["jdoe"])):
            found = shown(text)
        assert "Some.Release.2023.mkv" in found
        assert "jdoe" not in found


def test_a_value_inside_a_name_hides_the_name() -> None:
    assert "Release" not in shown("failed: Some.Release.2023.mkv", ("Release",))
    assert "2023" not in shown("failed: Some.Release.2023.mkv", ("2023",))


@pytest.mark.timing
@pytest.mark.parametrize(
    "text",
    [
        "Some.Release.Name.2023.mkv " * 40_000,
        "a." * 500_000 + "mkv",
        "Some.Release.2023." * 55_000 + "mkv",
        "x.zip " * 160_000,
        "https://irc.h1zq.net/Some.Release.mkv " * 26_000,
        "Some-Release-" * 80_000 + ".mkv",
        "irc.h1zq.net.mkv " * 60_000,
        "0123456789abcdefghij." * 50_000 + "torrent",
    ],
)
def test_a_megabyte_of_names_and_hosts_costs_about_what_it_did(text: str) -> None:
    started = time.perf_counter()
    read_errors("network.error", [text], [])
    assert time.perf_counter() - started < (6.0 if traced() else 2.0)


@pytest.mark.timing
@pytest.mark.parametrize(
    "text",
    [
        "Some.Release.Name.2023.mkv " * 40_000,
        "a." * 500_000 + "mkv",
        "x.zip " * 160_000,
        "https://irc.h1zq.net/Some.Release.mkv " * 26_000,
        "irc.h1zq.net.mkv " * 60_000,
    ],
)
def test_the_host_name_pass_itself_reads_a_megabyte_in_well_under_a_second(text: str) -> None:
    # The kind cuts a text before it reads it, so the tests above hardly reach this pass.
    started = time.perf_counter()
    ab._host_names(ab._HOST, text)
    assert time.perf_counter() - started < (4.0 if traced() else 1.0)
