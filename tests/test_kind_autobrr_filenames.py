"""A release's file name in an autobrr error is not read as a host name (#384), and a host name or
a key in the same error, wherever it stands, is still hidden.

The rule is turned round: a name is shown only if it proves to be a release or an episode. It
ends in the extension of a media, subtitle, archive or torrent file, a label of it is a sign (a
resolution, an episode, a known source or codec, or a year after a word), and every label after the
first sign is one a release has. Everything else the host-name pass matches is hidden as before.
"""

from __future__ import annotations

import random
import string
import time

import pytest
from masking_autobrr import read_errors

from mcparr.safety import release_names
from mcparr.safety.redact import REDACTED_HOST, HeldSecrets, holding

TAIL = "1999.1080p.BluRay.x264-GRP"
HIDDEN_HEAD = f"{REDACTED_HOST}."


def shown(text: str, values: tuple[str, ...] = ()) -> str:
    [found] = read_errors("network.error", [text], values)
    return found


@pytest.mark.parametrize(
    "name",
    [
        f"Matrix.{TAIL}.mkv",
        f"Matrix.{TAIL}.MKV",
        f"Matrix.{TAIL}.Mp4",
        f"Matrix.{TAIL}.m4v",
        f"Matrix.{TAIL}.rar",
        f"Matrix.{TAIL}.7z",
        f"Matrix.{TAIL}.torrent",
        "Dune.2021.2160p.UHD.BluRay.REMUX.HEVC-GRP.mkv",
        "Show.S01E02.720p.WEB-DL.DDP5.1.H.264-NTb.avi",
        "Show.S01.1080p.WEB.H264-GRP.mkv",
        "Show.S01E02.en.srt",
        "Show.S01E02.eng.forced.srt",
        "Spider-Man.2002.1080p.BluRay.x264-GRP.mkv",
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
        "x=y&file={}&z=1",
    ],
)
def test_a_release_with_one_word_before_its_sign_is_shown_whole(name: str, template: str) -> None:
    found = shown(template.format(name))
    assert name in found
    assert ("example.org" in template) is (REDACTED_HOST in found)


@pytest.mark.parametrize(
    "name",
    [
        f"The.{TAIL}.mkv".replace("1999", "1999"),
        "Some.Release.Name.2023.1080p.WEB.H264-GRP.mkv",
        "Show.Name.S01E02.720p.WEB-DL.DDP5.1.H.264-NTb.mp4",
        "Show.Name.S01E02.Episode.Title.720p.WEB.mkv",
        "Show.Name.S01E02.Pilot.mkv",
        "Dune.2021.mkv",
        "Some.Release.Name.2023.MKV",
        "1917.2019.1080p.WEB.mkv",
        "One.Two.Three.Four.Five.Six.Seven.Eight.2015.1080p.BluRay.x264-GRP.mkv",
        "Home.2015.1080p.BluRay.x264-GRP.mkv",
        "Apollo.13.1995.720p.BluRay.x264-GRP.mkv",
    ],
)
def test_the_title_before_the_sign_reads(name: str) -> None:
    assert shown(f"failed: /data/{name}").endswith(f"failed: /data/{name}<</>>")


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        ("www.example.org.Some.Movie.2023.1080p.WEB.mkv", ".Some.Movie.2023.1080p.WEB.mkv"),
        ("WWW.Example.COM.Some.Movie.2023.mkv", ".Some.Movie.2023.mkv"),
        ("Come.to.Me.2015.1080p.WEB.mkv", ".2015.1080p.WEB.mkv"),
        ("The.Net.1995.720p.HDTV.x264-GRP.mkv", ".1995.720p.HDTV.x264-GRP.mkv"),
        ("site.cc.Some.Movie.2023.mkv", ".Some.Movie.2023.mkv"),
    ],
)
def test_a_sites_address_before_a_name_is_hidden_with_the_front_of_it(name: str, kept: str) -> None:
    found = shown(f"failed: /data/{name}")
    assert found.endswith(f"failed: /data/{HIDDEN_HEAD[:-1]}{kept}<</>>")


def test_the_path_of_a_link_is_hidden_with_the_name_in_it() -> None:
    # #444: a path may hold a key, and says little the release's name does not, so none of it shows.
    found = shown("push rejected: https://example.org/download/12/Some.Release.Name.2023.mkv")
    assert found.endswith(f"push rejected: https://{REDACTED_HOST}/[REDACTED]<</>>")


@pytest.mark.parametrize(
    "name",
    [
        "report.mkv",
        "film.mkv",
        "a.b.mkv",
        "irc.torrent",
        "h1zq.mkv",
        "tracker.h1zq.rar",
        "Show.fr.srt",
        "Some.Release.Name.2023.zip",
        "Some.Release.Name.2023.mov",
        "Some.Release.Name.2023.ts",
        "Some.Release.Name.2023.sub",
        "Some.Release.Name.2023.rs",
        "Some.Release.Name.2023.txt",
        "Show.S01E02.1080p.tracker.h1zq.store.mkv",
        "Show.S01E02.1080p.irc.example.net.mkv",
        "irc.example.net.mkv",
        "irc.h1zq.net.torrent",
        "Matrix.1999.1080p.x264-Qw3rTy9uIo1pAs2d.mkv",
        "x.AbCdEfGhIjKlMnOpQrSt1234.1080p.mkv",
        "1080p.mkv",
        "2023.mkv",
        "S01E02.mkv",
        "Matrix.1080p.h1zq.mkv",
        "1080p.WEB.mkv",
        "S01E02.WEB.mkv",
        "kP9xLm2Q.1999.1080p.BluRay.mkv",
        "AbCdEfGhIj.1999.1080p.BluRay.mkv",
        "h1zq.1999.1080p.mkv",
        "Matrix.1999.1080p.x264-kP9xLm2Q.mkv",
        "Some.Movie.2023.fr.srt",
        "Some.Movie.2023.net.mkv",
        "Some.Movie.2023.1080p.example.mkv",
        "Some.Movie.2023.1080p.ma.mkv",
        "Some.Movie.2023.1080p.nf.mkv",
        "Some.Movie.2023.1080p.it.mkv",
        "Some.Movie.2023.1080p.MA.mkv",
        "Some.Movie.2023.1080p.DTS-HD.ma.mkv",
        "Some.Movie.2023.1080p.cr.mkv",
        # A language code is read only after a label with a digit in it, or ``forced`` or ``sdh``.
        "Some.Movie.2023.1080p.WEB.en.srt",
        "Some.Movie.2023.1080p.WEB.eng.srt",
        "Some.Movie.2023.1080p.Blu-ray.en.srt",
        "Some.Movie.2023.1080p.Blu-rays.mkv",
        "Some.Movie.2023.1080p.Blu-ray-x.mkv",
        "Some.Movie.2023.1080p.Blu.mkv",
    ],
)
def test_a_name_without_proof_of_a_release_is_hidden_whole(name: str) -> None:
    found = shown(f"failed: /data/{name}")
    assert found.endswith(f"failed: /data/{REDACTED_HOST}<</>>"), found
    assert name not in found


def test_the_words_of_a_host_ending_do_not_hide_a_film() -> None:
    for title in ("Home", "One", "Live"):
        name = f"{title}.2015.1080p.BluRay.x264-GRP.mkv"
        assert name in shown(f"failed: {name}")


def test_a_declared_server_inside_a_name_stays_hidden() -> None:
    server = ("irc.example.net",)
    for name in (
        "Some.irc.example.net.2023.1080p.mkv",
        "irc.example.net.Some.Movie.2023.1080p.mkv",
        "Some.Movie.2023.1080p.irc.example.net.mkv",
    ):
        found = shown(f"failed: {name}", server)
        assert "irc.example.net" not in found, name
        assert "example" not in found, name


@pytest.mark.parametrize(
    "text",
    [
        "irc.h1zq.example refused",
        "https://irc.h1zq.net/x refused",
        "https://irc.h1zq.net:6697/Matrix.1999.1080p.BluRay.x264-GRP.mkv",
        "https://irc.h1zq.zip/Matrix.1999.1080p.BluRay.x264-GRP.mkv",
        "irc.h1zq.mov:443",
        "irc.h1zq.ts down",
        "irc.h1zq.sub down",
        "irc.h1zq.rs down",
        "IRC.H1ZQ.ZIP down",
        "irc.h1zq.net. down",
        "xn--h1zq-9ra.example.net down",
        "Matrix.1999.1080p.BluRay.x264-GRP.mkv at irc.h1zq.net",
        "irc.h1zq.net/Matrix.1999.1080p.BluRay.x264-GRP.mkv",
        "/redirect/irc.h1zq.net/x",
        "/redirect/irc.h1zq.net/Matrix.1999.1080p.BluRay.x264-GRP.mkv",
        "https://t.example.test/redirect/irc.h1zq.net/Matrix.1999.1080p.BluRay.x264-GRP.mkv",
        "https://a.example.test/get?host=irc.h1zq.net&file=Matrix.1999.1080p.mkv",
        "https://a.example.test/get?next=//irc.h1zq.zip/x#Matrix.1999.1080p.mkv",
        '"irc.h1zq.net"',
        "<irc.h1zq.net>",
        "ops@irc.h1zq.example.com refused Matrix.1999.1080p.BluRay.x264-GRP.mkv",
        "irc.h1zq.net.mkv",
        "irc.h1zq.torrent",
        "tracker.h1zq.rar",
        "h1zq.mkv",
        "irc.h1zq.zip.mkv",
        "tracker.h1zq.store.Some.Release.2023.mkv",
        "tracker.h1zq.store.Some.Release.2023.1080p.WEB.H264-GRP.mkv",
        "tracker.h1zq.store.Matrix.1999.1080p.BluRay.x264-GRP.mkv",
        "Matrix.1999.1080p.tracker.h1zq.store.mkv",
        "Matrix.1999.1080p.BluRay.x264-GRP.irc.h1zq.torrent",
        "irc.h1zq.ru.srt",
    ],
)
def test_a_host_name_stays_hidden_wherever_it_stands(text: str) -> None:
    found = shown(text)
    assert "h1zq" not in found.lower()
    assert "[REDACTED" in found


def test_a_download_link_with_a_key_hides_it_whatever_its_shape() -> None:
    random.seed(384)
    alphabets = [
        string.ascii_lowercase,
        string.ascii_uppercase,
        string.ascii_letters + string.digits,
        "0123456789abcdef",
        string.digits,
        string.ascii_lowercase + "-",
        string.ascii_letters + string.digits + "-_",
    ]
    for extension in ("torrent", "mkv", "rar", "srt", "iso"):
        for chars in alphabets:
            for length in (6, 9, 15, 24, 40, 63):
                key = "".join(random.choice(chars) for _ in range(length))  # noqa: S311
                key = key.strip("-_") or "abcdef"
                found = shown(f"https://tracker.example.test/dl/{key}.{extension}")
                assert key not in found, (key, extension)


@pytest.mark.parametrize(
    "name",
    [
        "Show.Name.2023.1080p.zip",
        "Show.Name.2023.1080p.WEB.H264-GRP",
    ],
)
def test_a_release_that_could_be_a_host_name_by_its_end_stays_hidden(name: str) -> None:
    assert name not in shown(f"failed: {name}")


def test_a_name_beside_a_held_value_is_hidden_with_it() -> None:
    server = ("irc.example.net",)
    found = shown("irc.example.net.Matrix.1999.1080p.mkv", server)
    assert "irc.example.net" not in found
    found = shown("got Matrix.1999.1080p.BluRay.x264-GRP.mkv from irc.example.net", server)
    assert "Matrix.1999.1080p.BluRay.x264-GRP.mkv" in found
    assert "irc.example.net" not in found
    for text in ("jdoe.Matrix.1999.1080p.mkv", "Matrix.jdoe.1080p.mkv", "Matrix.1999.jdoe.mkv"):
        with holding(HeldSecrets(["jdoe"])):
            assert "jdoe" not in shown(text)
    with holding(HeldSecrets(["jdoe"])):
        found = shown("Matrix.1999.1080p.mkv jdoe")
    assert "Matrix.1999.1080p.mkv" in found
    assert "jdoe" not in found


def test_a_value_inside_a_name_hides_the_name() -> None:
    assert "Matrix" not in shown("failed: Matrix.1999.1080p.mkv", ("Matrix",))
    assert "1080p" not in shown("failed: Matrix.1999.1080p.mkv", ("1080p",))


def test_the_signs_of_a_release() -> None:
    assert release_names.release("Matrix.1999.1080p.mkv") == "Matrix.1999.1080p.mkv"
    assert release_names.release("a.b.c.1999.1080p.mkv") == "a.b.c.1999.1080p.mkv"
    assert release_names.release("www.a.b.1999.1080p.mkv") == f"{REDACTED_HOST}.a.b.1999.1080p.mkv"
    assert release_names.release("Matrix.1999.mkv") == "Matrix.1999.mkv"
    assert release_names.release("Matrix.1999.irc.mkv") is None
    assert release_names.release("Matrix.1999.1080p.mkv.rar") is None
    assert release_names.release("Matrix.1999.1080p.mkv.zip") is None


@pytest.mark.timing
@pytest.mark.parametrize(
    "text",
    [
        "Matrix.1999.1080p.BluRay.x264-GRP.mkv " * 28_000,
        "a." * 500_000 + "mkv",
        "Matrix.1999." * 85_000 + "mkv",
        "x.zip " * 160_000,
        "https://irc.h1zq.net/Matrix.1999.1080p.mkv " * 24_000,
        "Some-Release-" * 80_000 + ".mkv",
        "irc.h1zq.net.mkv " * 60_000,
        "0123456789abcdefghij." * 50_000 + "torrent",
    ],
)
def test_a_megabyte_of_names_and_hosts_costs_about_what_it_did(text: str) -> None:
    started = time.perf_counter()
    read_errors("network.error", [text], [])
    assert time.perf_counter() - started < 3.0


@pytest.mark.timing
@pytest.mark.parametrize(
    "text",
    [
        "Matrix.1999.1080p.BluRay.x264-GRP.mkv " * 28_000,
        "a." * 500_000 + "mkv",
        "Matrix.1999." * 85_000 + "mkv",
        "x.zip " * 160_000,
        "https://irc.h1zq.net/Matrix.1999.1080p.mkv " * 24_000,
        "irc.h1zq.net.mkv " * 60_000,
    ],
)
def test_the_host_name_pass_itself_reads_a_megabyte_in_a_few_seconds_at_most(text: str) -> None:
    # The kind cuts a text before it reads it, so the tests above hardly reach this pass.
    started = time.perf_counter()
    release_names.keep_known_names(release_names.HOST_NAME, text)
    assert time.perf_counter() - started < 3.0


@pytest.mark.parametrize(
    "name",
    [
        "Show.S01E02.fr.srt",
        "Show.S01E02.de.srt",
        "Show.S01E02.720p.en.srt",
        "Show.1x03.720p.HDTV.x264-GRP.mkv",
        "Show.S01E02.720p.forced.en.srt",
        "Show.S01E02.720p.sdh.eng.srt",
        "Some.Movie.2023.1080p.BluRay.x264-GRP.mkv.torrent",
        "Some.Movie.2023.1080p.AMZN.WEB-DL.DDP5.1.H.264-GRP.mkv",
        "Some.Movie.2023.2160p.NF.WEB-DL.DTS-HD.MA.5.1.HDR10.HEVC-GRP.mkv",
        "Some.Movie.2023.German.DL.1080p.BluRay.x264-GRP.mkv",
        "Some.Movie.2023.FRENCH.1080p.BluRay.x264-GRP.mkv",
        "Some.Movie.2023.MULTi.1080p.BluRay.x264-GRP.mkv",
        "Some.Movie.2023.iNTERNAL.1080p.BluRay.x264-GRP.mkv",
        "Some.Movie.2023.REPACK.PROPER.1080p.WEB.H264-GRP.mkv",
        "Some.Movie.2023.IMAX.2160p.WEB.10bit.DV.HDR10.iT.x265-GRP.mkv",
        "Some.Movie.2023.1080p.Blu-ray.Remux.AVC-GRP.mkv",
        "Some.Movie.2023.1080p.Blu-Ray.x264-GRP.mkv",
        "Some.Movie.2023.1080p.BLU-RAY.x264-GRP.mkv",
        "Some.Movie.2023.1080p.HULU.DSNP.ATVP.HMAX.MAX.PCOK.TrueHD.Atmos.7.1-GRP.mkv",
    ],
)
def test_the_tags_real_releases_carry_read(name: str) -> None:
    assert release_names.release(name) == name
    assert name in shown(f"failed: {name}")


def test_a_two_letter_tag_that_is_also_a_country_needs_its_own_writing() -> None:
    for tag in ("nf", "it", "Nf", "IT", "cr", "ma", "MA"):
        assert release_names.release(f"Some.Movie.2023.1080p.{tag}.mkv") is None, tag
    assert release_names.release("Some.Movie.2023.1080p.MA.5.1.mkv") is None
    assert release_names.release("Some.Movie.2023.1080p.DTS-HD.MA.mkv") is not None
