"""A release's own name is readable in its push errors, with no extension to prove it (#443).

autobrr's errors repeat the release's name (``could not download torrent file for release:
<name>``). The same answer shows that name in its ``name`` field, so the error shows it too, from
where it stands in the text, and not from a guess at its shape. A host, a held value or a key beside
the name, or inside it, stays hidden. The link in the second error form has a key (#444).
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from masking_autobrr import secrets

from mcparr.kinds import autobrr as ab
from mcparr.safety import markers
from mcparr.safety.redact import REDACTED_HOST, HeldSecrets, holding

NAMES = [
    "The.General.1926.2160p.AMZN.WEB-DL.DDP2.0.H.265-TESTGRP",
    "The.Twilight.Zone.S01E03.Mr.Denton.on.Doomsday.1080p.AMZN.WEB-DL.DDP2.0.H.264-TESTGRP",
    "Nosferatu.1922.1080p.BluRay.DTS-HD.MA.2.0.x264-TESTGRP",
    "Seven.Samurai.1954.1080p.BluRay.FLAC.1.0.x264-TESTGRP",
    "The.Twilight.Zone.S01E04.The.Sixteen-Millimeter.Shrine.720p.HDTV.x264-TESTGRP",
    "Some Movie 2023 1080p WEB-DL x264-TESTGRP",
    "Some+Movie+2025+1080p+BluRay+x264-TESTGRP",
    "Some.Show.S01E01.Pilot-GRP",
]
KEY = "k7q2x9m4zt8w3b5rn6y1c0pd"


def not_found(name: str) -> str:
    return (
        f"could not download torrent file for release: {name}: All attempts fail: #1: torrent "
        f"{name} not found on Example Tracker (404) - retrying"
    )


def refused(name: str, key: str = KEY) -> str:
    return (
        f"could not download torrent file for release: {name}: All attempts fail: #1: "
        f"unrecoverable error downloading torrent ({name}) file "
        f"(http://tracker.example/download/12345/{key}) - status code: 403 - check indexer keys "
        "for Example Tracker"
    )


def read(line: str, name: object, declared: Any = None) -> str:
    [found] = ab._errors("push.rejection", [line], declared, name)
    return found


@pytest.mark.parametrize("name", NAMES)
def test_the_name_is_readable_in_both_error_forms(name: str) -> None:
    assert read(not_found(name), name).count(name) == 2
    second = read(refused(name), name)
    assert second.count(name) == 2
    assert REDACTED_HOST not in second.split("downloading torrent")[0]
    assert "(http://[REDACTED-HOST]/[REDACTED])" in second
    assert KEY not in second
    assert "tracker.example" not in second


@pytest.mark.parametrize("name", NAMES[:5])
def test_without_the_name_the_error_is_hidden_as_before(name: str) -> None:
    # No name is known (a text from another place): the name is read by its shape alone.
    [found] = ab._errors("push.rejection", [not_found(name)])
    assert name not in found
    assert REDACTED_HOST in found


def test_only_this_releases_name_is_read_whole() -> None:
    other = NAMES[0]
    line = f"torrent {NAMES[2]} not found; {other} too"
    found = read(line, NAMES[2])
    assert NAMES[2] in found
    assert other not in found


def test_a_host_after_or_before_the_name_stays_hidden() -> None:
    name = NAMES[0]
    after = read(f"torrent {name}.tracker.example not found", name)
    assert "tracker.example" not in after
    assert name not in after
    before = read(f"torrent tracker.example.{name} not found", name)
    assert "tracker.example" not in before
    assert name not in before


@pytest.mark.parametrize("name", ["Plain.Name", "bnc.example.net", "edge.example.com"])
def test_a_name_that_is_a_host_name_from_end_to_end_stays_hidden(name: str) -> None:
    # What a release's name is cannot be told from a host's here: it reads as it did.
    found = read(f"torrent {name} not found", name)
    assert name not in found
    assert REDACTED_HOST in found


def test_a_host_at_the_front_of_the_name_is_hidden() -> None:
    name = "www.example.org.Some.Movie.2023.1080p.WEB-DL.x264-TESTGRP"
    found = read(not_found(name), name)
    assert "example.org" not in found


def test_a_held_value_inside_the_name_hides_it_and_the_value() -> None:
    name = f"Some.Movie.2023.{KEY}.1080p.WEB-DL.x264-TESTGRP"
    held = HeldSecrets([KEY])
    with holding(held):
        found = read(not_found(name), name)
    assert KEY not in found
    assert name not in found
    assert "Some.Movie" not in found.split("1080p")[0].replace("[REDACTED-HOST]", "")


def test_a_held_short_value_inside_the_name_hides_it() -> None:
    name = "Some.Movie.bob.1080p.WEB-DL.x264-TESTGRP"
    found = read(not_found(name), name, secrets("bob"))
    assert name not in found
    assert ".bob." not in found


def test_a_key_beside_the_name_is_hidden() -> None:
    name = NAMES[2]
    long = "0123456789abcdef0123456789abcdef"
    found = read(f"torrent {name} apikey={KEY} failed {name}.{long} {long}", name)
    assert KEY not in found
    assert long not in found
    assert found.count(name) == 1


def test_the_names_of_the_answer_reach_each_error_of_a_release() -> None:
    name = NAMES[1]
    item = {
        "id": 1,
        "name": name,
        "rejections": [not_found(name)],
        "action_status": [{"action": "a", "status": "PUSH_ERROR", "rejections": [refused(name)]}],
    }
    [release] = ab._releases([item])
    assert release.name is not None
    assert name in release.name
    assert all(name in r for r in release.rejections)
    assert all(name in r for push in release.pushes for r in push.rejections)
    assert all(KEY not in r for push in release.pushes for r in push.rejections)


def test_a_name_that_is_not_text_is_ignored() -> None:
    for name in (None, 5, "", "   ", ["x"]):
        [found] = ab._errors("push.rejection", [not_found(NAMES[0])], None, name)
        assert NAMES[0] not in found


def test_the_name_is_read_where_the_text_was_cut() -> None:
    name = NAMES[0]
    line = "x " * 40_000 + not_found(name)
    [found] = ab._errors("push.rejection", [line], None, name)
    assert KEY not in found


@pytest.mark.timing
def test_a_megabyte_of_the_name_costs_about_what_a_megabyte_of_text_does() -> None:
    name = NAMES[1]
    line = (name + " ") * (1_000_000 // (len(name) + 1))
    started = time.perf_counter()
    ab._errors("push.rejection", [line], None, name)
    assert time.perf_counter() - started < 6.0


@pytest.mark.timing
def test_a_name_inside_a_longer_run_costs_no_more_than_the_text() -> None:
    name = "A.B.C1"
    line = ("x" + name + " ") * 160_000
    started = time.perf_counter()
    ab._errors("push.rejection", [line], None, name)
    assert time.perf_counter() - started < 6.0


# --- the host of a link has the number of its value (over HTTP) ----------------------------------


def numbered(line: str, name: object = None) -> str:
    with markers.numbering(markers.Table(), "autobrr") as call:
        [found] = ab._errors("push.rejection", [line], None, name)
        return markers.Finisher(call).rewrite(found)


def test_the_host_of_a_link_has_a_number_in_both_error_forms() -> None:
    name = NAMES[0]
    assert "(http://[REDACTED-HOST-1]/[REDACTED])" in numbered(refused(name), name)
    quoted = numbered('issue from proxy: Get "https://tracker.example/download.php/1/a?x=1": no')
    assert 'Get "https://[REDACTED-HOST-1]/[REDACTED]?x=1": no' in quoted
    assert "file (https://[REDACTED-HOST-1]/[REDACTED]?tid=1)" in numbered(
        "file (https://tracker.example/tor/download.php?tid=1) - status code: 401"
    )


def test_one_host_has_one_number_and_two_hosts_two() -> None:
    with markers.numbering(markers.Table(), "autobrr") as call:
        found = ab._errors(
            "push.rejection",
            [
                "Get https://one.example/a: no",
                "Get https://two.example/b: no",
                "Get https://one.example:8080/c",
            ],
        )
        out = [markers.Finisher(call).rewrite(f) for f in found]
    assert "https://[REDACTED-HOST-1]/" in out[0]
    assert "https://[REDACTED-HOST-2]/" in out[1]
    assert "https://[REDACTED-HOST-1]:8080/" in out[2]


@pytest.mark.parametrize(
    "line",
    [
        "torrent Some.Show.2023.1080p.WEB-DL.x264-TESTGRP.mkv not found",
        "lookup irc.example.net: no such host",
        "see tracker.example refused",
        "Get http://user:pw@tracker.example/x: no",
        "Get xhttp://tracker.example/x: no",
        "Get https://tracker.example.extra.Some.Movie.2023.mkv/x",
        "Get https%3A%2F%2Ftracker.example%2Fdownload%2F1",
        "Get https://tracker.example@other.example/x",
    ],
)
def test_a_run_that_is_not_the_host_of_a_link_keeps_its_plain_marker(line: str) -> None:
    assert "[REDACTED-HOST-" not in numbered(line)


def test_without_numbering_the_marker_is_as_it_was() -> None:
    [found] = ab._errors("push.rejection", ["Get https://tracker.example/a: no"])
    assert "https://[REDACTED-HOST]/[REDACTED]" in found


@pytest.mark.parametrize(
    ("line", "host", "key"),
    [
        ("http://Tracker.Example/x", "Tracker.Example", "tracker.example"),
        ("see (https://tracker.example) now", "tracker.example", "tracker.example"),
        ("see http://tracker.example now", "tracker.example", "tracker.example"),
        ("http://tracker.example", "tracker.example", "tracker.example"),
        ("http://tracker.example.extra/x", "tracker.example", None),
        ("http://tracker.example-x/x", "tracker.example", None),
        ("xhttp://tracker.example/x", "tracker.example", None),
        ("ftp://tracker.example/x", "tracker.example", None),
        ("tracker.example/x", "tracker.example", None),
        ("http://u@tracker.example/x", "tracker.example", None),
    ],
)
def test_what_is_the_host_of_a_link(line: str, host: str, key: str | None) -> None:
    start = line.index(host)
    assert markers._link_host(line, start, start + len(host)) == key


WHOLE_NAMES = [
    "Doctor.Who.2005.S14E01.1080p.WEB-DL.DD+5.1.H.264-GRP",
    "Movie.2020.1080p.WEB-DL.DD+2.0.x264-GRP",
    "Show.Name.2020.1080p.WEB&DL.x264-GRP",
    "Don't.Look.Up.2021.1080p.WEB-DL.x264-GRP",
    "Wow!.2020.1080p.WEB.x264-GRP",
    "Show.[2020].1080p.WEB.x264-GRP",
    "Show.(2020).1080p.WEB.x264-GRP",
    "Show~Name.2020.1080p.WEB.x264-GRP",
    "Show,Name.2020.1080p.WEB.x264-GRP",
    "Show.irc.example.net.1080p",
    "Some.Show.WEB_GRP",
    "Some.Show.S01.COMPLETE.[1080p].WEB-DL.x264-GRP",
    "Mr.Bean.(Live).2007.720p.HDTV.x264-GRP",
    "Some.Show.[GRP]",
    "Some.Show.(GRP)",
    "Schindler\u2019s.List.1993.1080p.BluRay.x264-GRP",
    "Am\u00e9lie.2001.Criterion.Collection.1080p.BluRay.x264-GRP",
    "Gew\u00fcrztraminer.und.Riesling.2018.German.1080p.WEB.x264-GRP",
    "Pink_Floyd_-_The_Dark_Side_of_the_Moon_(1973)_[FLAC]",
    "Miles_Davis-Kind_of_Blue-1959-FLAC-GRP",
    "Sigur.Ros.Agaetis.Byrjun.1999.V0_GRP",
    "Brothers.Karamazov.Dostoevsky.Audiobook.64kbps_GRP",
    "A.Brief.History.of.Time.Stephen.Hawking.EPUB.1988",
    "Wuthering.Heights.Emily.Bronte.EPUB.RETAIL.1847",
    "Beethoven.Symphony.No.9.Karajan.1963.FLAC.24-96",
    "Lawrence.of.Arabia.1962.Restored.1080p.BluRay.FLAC.2.0.x264-GRP",
    "Chernobyl.S01E05.Vichnaya.Pamyat.1080p.AMZN.WEB-DL.DDP5.1.H.264-GRP",
    "Schitts.Creek.S06E14.Happy.Ending.1080p.AMZN.WEB-DL.DDP5.1.H.264-GRP",
    "Brooklyn.Nine-Nine.S08E10.The.Last.Day.1080p.WEB.h264-GRP",
    "Mission.Impossible.Dead.Reckoning.Part.One.2023.1080p.WEB-DL.DDP5.1.Atmos-GRP",
    "Spirited.Away.2001.JAPANESE.1080p.BluRay.x264-GRP",
    "Anatomy.of.a.Fall.2023.FRENCH.1080p.WEB.H264-GRP",
    "Fahrenheit.451.1966.Criterion.1080p.BluRay.FLAC.1.0.x264-GRP",
    "Crouching.Tiger.Hidden.Dragon.2000.1080p.BluRay.x264-GRP",
    "The.Hitchhikers.Guide.to.the.Galaxy.S01E01.720p.HDTV.x264-GRP",
    "Pirates.of.the.Caribbean.The.Curse.of.the.Black.Pearl.2003.2160p-GRP",
    "Rock.&.Roll.Greatest.Hits.1990.MP3_GRP",
    "AC_DC-Back_in_Black-1980-FLAC",
    "Ocean's.Eleven.2001.1080p.BluRay.x264-GRP",
    "Mad.Max.Fury.Road.2015.1080p.BluRay.x264-GRP.[rarbg]",
    "Show.S01E01.720p.HDTV.x264{GRP}",
    "Show.S01E01.720p.HDTV.x264=GRP",
    "Show.S01E01.720p.HDTV.x264;GRP",
    "Show.S01E01.720p.HDTV.x264@GRP",
    "Show.S01E01.720p.HDTV.x264#GRP",
    "Show.S01E01.720p.HDTV.x264%GRP",
    "Show.S01E01.720p.HDTV.x264$GRP",
    "Show.S01E01.720p.HDTV.x264^GRP",
    "Show.S01E01.720p.HDTV.x264 GRP",
    "Mr.Robot S02E03 1080p WEB-DL x264-GRP",
    "Dr.Phil S22E05 720p HDTV x264-GRP",
    "St.Elsewhere S01E01 DVDRip x264-GRP",
    "Pink.Floyd - The Wall",
    "Show.Name (2020) S01E01 [WEB]",
    "J.R.R.Tolkien - The Hobbit (2012).epub",
    "Mrs.Maisel S03E01 1080p AMZN WEB-DL DDP5.1 H.264-GRP",
    "Sgt.Pepper Lonely Hearts Club Band 1967 FLAC",
    "Ms.Marvel S01E01 2160p DSNP WEB-DL DDP5.1 Atmos HDR10 H.265-GRP",
    "Jr.High S01E02 720p x264-GRP",
    "Vol.1 - Greatest Hits 1990 320kbps",
    "No.Time.To.Die 2021 1080p BluRay x264-GRP",
    "A.Star.Is.Born 2018 1080p WEB-DL DD5.1 H264-GRP",
    "Monty.Python Live (Mostly) 2014 1080p BluRay x264-GRP",
    "Grey's.Anatomy S19E01 1080p WEB-DL DDP5.1 H.264-GRP",
]


@pytest.mark.parametrize("name", WHOLE_NAMES)
def test_a_real_looking_name_reads_whole(name: str) -> None:
    # What the ``name`` field shows, the error shows. Only a value that MCParr stores is hidden
    # inside a name (see the held-value tests): ``irc.example.net`` is not one here.
    shown = name.replace("&", "&amp;")
    found = read(not_found(name), name)
    assert found.count(shown) == 2
    assert REDACTED_HOST not in found


def test_a_name_that_ends_in_letters_alone_after_a_dot_is_read_as_a_host() -> None:
    name = "J.R.R.Tolkien.The.Hobbit.EPUB.2012.RETAIL"
    assert name not in read(not_found(name), name)


def test_a_stored_value_inside_a_name_with_a_sign_is_hidden() -> None:
    name = "Show.irc.example.net.1080p.DD+5.1.x264-GRP"
    found = read(not_found(name), name, secrets("irc.example.net"))
    assert "irc.example.net" not in found


def test_a_bare_host_has_the_number_of_the_same_host_in_a_link_of_the_text() -> None:
    line = "lookup tracker.example failed; Get https://Tracker.Example/x: no; other.example"
    found = numbered(line)
    assert found.count("[REDACTED-HOST-1]") == 2
    assert "other.example" not in found
    assert "[REDACTED-HOST]" in found


@pytest.mark.parametrize(
    "line",
    [
        "Get https://tracker.example/x: x.tracker.example",
        "Get https://tracker.example/x: tracker.example.net",
        "Get https://tracker.example/x: user@tracker.example",
        "Get https://tracker.example/x: other-tracker.example",
        "lookup tracker.example failed",
    ],
)
def test_a_bare_host_that_is_not_the_same_name_keeps_its_plain_marker(line: str) -> None:
    found = numbered(line)
    tail = found.split("/[REDACTED]", 1)[-1] if "https://" in line else found
    assert "[REDACTED-HOST-" not in tail


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ("a tracker.example b", "tracker.example"),
        ("(tracker.example)", "tracker.example"),
        ("x.tracker.example", None),
        ("tracker.example.net", None),
        ("a@tracker.example", None),
        ("tracker.example-x", None),
        ("-tracker.example", None),
        ("_tracker.example", None),
        ("xtracker.example", None),
        ("tracker.example9", None),
    ],
)
def test_what_is_the_same_host(line: str, key: str | None) -> None:
    start = line.index("tracker.example")
    found = markers._same_host(line, start, start + len("tracker.example"), {"tracker.example"})
    assert found == key


@pytest.mark.parametrize(
    ("name", "held"),
    [
        ("Show.irc.example.net.1080p.DD+5.1.x264-GRP", "irc.example.net"),
        ("Show.IRC.Example.NET.1080p.x264-GRP", "irc.example.net"),
        ("Show.irc.example.net_GRP", "irc.example.net"),
        ("Show.[irc.example.net].1080p.x264-GRP", "irc.example.net"),
        ("irc.example.netShow.1080p.x264-GRP", "irc.example.net"),
        ("Show.alice.1080p.x264-GRP", "alice"),
        ("Show.Alice.1080p.x264-GRP", "alice"),
        (f"Show.{KEY}.1080p.x264-GRP", KEY),
        (f"Show.{KEY.upper()}.1080p.x264-GRP", KEY),
        (f"Show.1080p.x264-GRP{KEY}", KEY),
    ],
)
def test_a_held_value_in_or_glued_to_a_name_is_hidden(name: str, held: str) -> None:
    found = read(not_found(name), name, secrets(held))
    assert held.lower() not in found.lower()


@pytest.mark.parametrize(
    ("name", "held"),
    [
        ("Mr.Robot irc.example.net S02E03 1080p", "irc.example.net"),
        ("Mr.Robot alice S02E03 1080p", "alice"),
        ("Mr.Robot Alice S02E03 1080p", "alice"),
        (f"Mr.Robot {KEY} S02E03", KEY),
        ("Pink.Floyd - irc.example.net - The Wall", "irc.example.net"),
        ("irc.example.net Show S01E01", "irc.example.net"),
    ],
)
def test_a_held_value_as_a_word_of_a_name_with_spaces_is_hidden(name: str, held: str) -> None:
    found = read(not_found(name), name, secrets(held))
    assert held.lower() not in found.lower()


def test_a_name_that_is_a_host_name_with_spaces_at_its_ends_is_hidden() -> None:
    name = "  bnc.example.net  "
    found = read(not_found(name), name)
    assert "bnc.example.net" not in found
