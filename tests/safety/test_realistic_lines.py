"""Ordinary text that must not change at all: names of films, series, books and music below the
paths a media stack has, GitHub release assets and documentation links (#444)."""

from __future__ import annotations

import itertools

import pytest

from mcparr.safety.redact import redact

TITLES = [
    "Westworld.S04E08.The.Last.Resort.2160p.WEB-DL.DDP5.1.H.265-GRP",
    "Schindlers.List.1993.1080p.BluRay.x264-GRP",
    "Chernobyl.S01E05.Vichnaya.Pamyat.1080p.AMZN.WEB-DL.DDP5.1.H.264-GRP",
    "Everything.Everywhere.All.At.Once.2022.2160p.UHD.BluRay.x265-GRP",
    "Lawrence.of.Arabia.1962.Restored.1080p.BluRay.FLAC.2.0.x264-GRP",
    "The.Lord.of.the.Rings.The.Fellowship.of.the.Ring.2001.EXTENDED.1080p.BluRay-GRP",
    "Doctor.Who.2005.S14E01.1080p.WEB-DL.DD+5.1.H.264-GRP",
    "Mr.Bean.(Live).2007.720p.HDTV.x264-GRP",
    "Some.Show.S01.COMPLETE.[1080p].WEB-DL.x264-GRP",
    "Don't.Look.Up.2021.1080p.WEB-DL.x264-GRP",
    "Amelie.2001.Criterion.Collection.1080p.BluRay.x264-GRP",
    "Crouching.Tiger.Hidden.Dragon.2000.1080p.BluRay.x264-GRP",
    "Pirates.of.the.Caribbean.The.Curse.of.the.Black.Pearl.2003.2160p-GRP",
    "Psycho.1960.Remastered.1080p.BluRay.x264-GRP",
    "Strengths.and.Weaknesses.2019.1080p.WEB.h264-GRP",
    "Gewürztraminer.und.Rieslingschorle.2018.German.1080p.WEB.x264-GRP",
    "The.Hitchhikers.Guide.to.the.Galaxy.S01E01.720p.HDTV.x264-GRP",
    "Brothers.Karamazov.Dostoevsky.Audiobook.64kbps.m4b",
    "Pride.and.Prejudice.Jane.Austen.Unabridged.Audiobook.mp3",
    "A.Brief.History.of.Time.Stephen.Hawking.EPUB.1988",
    "Beethoven.Symphony.No.9.Karajan.1963.FLAC.24-96",
    "Pink_Floyd_-_The_Dark_Side_of_the_Moon_(1973)_[FLAC]",
    "Miles_Davis-Kind_of_Blue-1959-FLAC-GRP",
    "Sigur_Ros_-_Agaetis_Byrjun_(1999)_V0",
    "Bjork.Homogenic.1997.MP3.320",
    "Zoolander.2001.1080p.BluRay.x264-GRP",
    "Mission.Impossible.Dead.Reckoning.Part.One.2023.1080p.WEB-DL.DDP5.1.Atmos-GRP",
    "Spirited.Away.2001.JAPANESE.1080p.BluRay.x264-GRP",
    "Anatomy.of.a.Fall.2023.FRENCH.1080p.WEB.H264-GRP",
    "Schitts.Creek.S06E14.Happy.Ending.1080p.AMZN.WEB-DL.DDP5.1.H.264-GRP",
    "Brooklyn.Nine-Nine.S08E10.The.Last.Day.1080p.WEB.h264-GRP",
    "Whose.Line.Is.It.Anyway.US.S18E01.720p.HDTV.x264-GRP",
    "Gaslit.Gaslighting.Watergate.Documentary.2022.1080p.WEB.h264-GRP",
    "Tchaikovsky.The.Nutcracker.Complete.Ballet.FLAC",
    "Xenophon.Anabasis.Audiobook.Unabridged.64kbps",
    "Rhythm.and.Blues.Greatest.Hits.Vol.3.320kbps",
    "Wuthering.Heights.Emily.Bronte.EPUB.RETAIL.1847",
    "Saint.Maud.2019.1080p.BluRay.x264-GRP",
    "Fahrenheit.451.1966.Criterion.1080p.BluRay.FLAC.1.0.x264-GRP",
    "jellyfin_10.9.11_amd64.deb",
    "sonarr.main.4.0.9.2244.linux-musl-x64.tar.gz",
]
DIRS = [
    "/downloads/",
    "/data/torrents/movies/",
    "/data/torrents/tv/",
    "/media/",
    "/media/library/books/",
    "/rss/",
    "/api/v3/downloadclient/",
    "https://github.example/o/r/releases/download/v10.9.11/",
    "/config/torrents/",
    "https://tracker.example/torrent/",
    "https://tracker.example/download/12345/",
    "/mnt/user/torrents/",
]
LINES = [d + t for d, t in itertools.product(DIRS, TITLES)]
LINES += [
    "https://docs.example.com/guides/getting-started-with-the-download-client-settings",
    "https://docs.example.com/download/installation-and-configuration-of-the-torrent-client",
    "/var/lib/docker/overlay2/containers/rss-reader-and-feed-fetcher/config",
]
CAMEL = [
    "LordOfTheFliesReturnOfTheKing",
    "TheGodfatherPartTwoRemastered",
    "AnnaKareninaLeoTolstoyUnabridged",
    "OneHundredYearsOfSolitude",
    "GoneWithTheWindMargaretMitchell",
    "ThePrincessBrideSpecialEdition",
]
# Hidden, and said so in the docs: a word of 4 or more consonants in a row (``Hitchhikers``,
# ``Symphony``, where ``y`` is no vowel) does not read as a word. Counting ``y`` as a vowel would
# show about twice as many small-letter keys, so it is not done.
HIDDEN_CAMEL = ["TheHitchhikersGuideToTheGalaxy", "BeethovenSymphonyNumberNineKarajan"]


def test_the_table_has_at_least_200_lines() -> None:
    assert len(LINES) >= 200


@pytest.mark.parametrize("line", LINES)
def test_an_ordinary_line_does_not_change(line: str) -> None:
    assert redact(line) == line


@pytest.mark.parametrize("name", CAMEL)
def test_a_camel_case_name_of_several_words_is_shown(name: str) -> None:
    assert redact(f"/downloads/{name}") == f"/downloads/{name}"


@pytest.mark.parametrize("name", HIDDEN_CAMEL)
def test_a_camel_case_name_with_a_word_of_few_vowels_is_hidden(name: str) -> None:
    assert redact(f"/downloads/{name}") != f"/downloads/{name}"
