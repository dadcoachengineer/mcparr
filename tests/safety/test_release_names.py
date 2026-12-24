"""The public functions for release names (#443): the same answers the kind gave before they moved
to ``mcparr.safety.release_names``, and the yes or no for a run."""

from __future__ import annotations

import pytest

from mcparr.safety import release_names
from mcparr.safety.redact import REDACTED_HOST


@pytest.mark.parametrize(
    "run",
    [
        "Some.Show.S01E02.1080p.WEB-GRP",
        "Matrix.1999.1080p.BluRay.x264-GRP",
        "The.General.1926.2160p.AMZN.WEB-DL.DDP2.0.H.265-TESTGRP",
        "Some.Show.S01E02.Episode.Title.720p.HDTV.x264-GRP",
        "Matrix.1999.1080p.mkv",
        "Some.Movie.2023.1080p.WEB-DL.DDP5.1.H.264-GRP",
    ],
)
def test_a_release_s_name_is_one(run: str) -> None:
    assert release_names.is_release_name(run)


@pytest.mark.parametrize(
    "run",
    [
        "news.example.net",
        "irc.example.net",
        "bnc.example.net",
        "Some.Show",
        "Matrix.1999.irc",
        "www.example.org.Some.Movie.2023.1080p.x264-GRP",
        "a",
        "",
    ],
)
def test_a_host_name_or_a_name_with_no_sign_is_not_one(run: str) -> None:
    assert not release_names.is_release_name(run)


def test_release_shows_a_file_name_and_hides_an_address_before_it() -> None:
    assert release_names.release("Matrix.1999.1080p.mkv") == "Matrix.1999.1080p.mkv"
    assert release_names.release("www.a.b.1999.1080p.mkv") == f"{REDACTED_HOST}.a.b.1999.1080p.mkv"
    assert release_names.release("Matrix.1999.irc.mkv") is None


def test_the_patterns_find_a_host_and_the_run_it_starts() -> None:
    text = "lookup bnc.example.net.Extra failed"
    found = release_names.HOST_NAME.search(text)
    assert found is not None
    run = release_names.NAME_RUN.match(text, found.start())
    assert run is not None
    assert run.group() == "bnc.example.net.Extra"


def test_a_known_name_is_kept_and_a_host_beside_it_is_not() -> None:
    name = "Mr.Robot S02E03 1080p"
    text = f"torrent {name} not found at bnc.example.net"
    found = release_names.keep_known_names(release_names.HOST_NAME, text, (name,))
    assert found == f"torrent {name} not found at {REDACTED_HOST}"
    assert release_names.keep_known_names(release_names.HOST_NAME, text) != found
