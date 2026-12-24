"""The forms a download link takes in a log, beyond ``https://host/download/<key>`` (#444)."""

from __future__ import annotations

import random
import string
import time

import pytest

from mcparr.safety.redact import redact

KEY = "k7q2x9m4zt8w3b5rn6y1c0pd"
HIDDEN = {
    "rssdownload": "https://t.example/rssdownload.php/{}",
    "torrent_download": "https://t.example/torrent_download/{}",
    "downloader": "https://t.example/downloader/{}",
    "getrss": "https://t.example/getrss/{}",
    "dl-word": "https://t.example/my-dl-feed/{}",
    "getrss.php": "https://t.example/getrss.php/{}",
    "torrent_dl": "https://t.example/torrent_dl/{}",
    "link in a query": "https://r.example/go?u=https://t.example/download/{}",
    "extension": "https://t.example/download/{}.torrent",
    "no scheme": "t.example/download/{}",
    "no scheme, port": "t.example:8080/download/{}",
    "double slash": "//t.example/download/{}",
    "fragment": "https://t.example/download/1#{}",
    "query": "https://t.example/download/1?passkey={}",
    "query and fragment": "https://t.example/download/1?a=b#{}",
    "escaped": r"https:\/\/t.example\/download\/1\/{}",
    "doubly escaped": r"https:\\/\\/t.example\\/download\\/1\\/{}",
    "triply escaped": r"https:\\\/\\\/t.example\\\/download\\\/1\\\/{}",
    "percent": "https%3A%2F%2Ft.example%2Fdownload%2F1%2F{}",
    "doubly percent": "https%253A%252F%252Ft.example%252Fdownload%252F1%252F{}",
    "path only": "GET /download/12/{} HTTP/1.1",
    "d": "https://t.example/d/{}",
    "d, no scheme": "t.example/d/{}",
}
SHOWN = [
    "https://t.example/cross/{}",
    "https://t.example/address/{}",
    "https://t.example/progress/{}",
    "https://t.example/wordsmith/{}",
    "https://t.example/data/{}",
    "https://t.example/ad/{}",
    "https://t.example/downloads-are-fine",
]


@pytest.mark.parametrize("form", HIDDEN.values(), ids=HIDDEN)
def test_a_key_in_these_forms_is_hidden(form: str) -> None:
    assert KEY not in redact(form.format(KEY))
    assert not any(KEY[i : i + 8] in redact(form.format(KEY)) for i in range(len(KEY) - 7))


@pytest.mark.parametrize("form", SHOWN)
def test_a_path_that_names_none_of_the_words_is_left_alone(form: str) -> None:
    # The word must be a part of a name, or stand beside no letter, so ``cross`` is not ``rss``.
    # (The long key in these is hidden by other passes in some, so only the form is checked.)
    assert redact(form.format("page")) == form.format("page")


def test_a_key_written_in_pieces_joined_by_a_dot_is_not_recognized() -> None:
    # The docs say so: a part with dots is a name, as ``Westworld.S04E08.The.Last.Resort`` is.
    line = f"https://t.example/download/{KEY[:10]}.{KEY[10:20]}"
    assert redact(line) == line


def test_a_camel_case_name_with_small_words_is_shown() -> None:
    name = "LordOfTheFliesReturnOfTheKing"
    assert redact(f"https://t.example/download/{name}") == f"https://t.example/download/{name}"


def test_a_long_single_word_with_few_vowels_is_hidden() -> None:
    # The docs say so: a word of 5 consonants in a row does not read as a word.
    assert "Strengths" not in redact("https://t.example/download/TheStrengthsOfTheRing")


def test_the_words_of_a_file_name_joined_by_dots_are_shown() -> None:
    name = "Some.Movie.Name.2023.1080p.BluRay.x264-GRP"
    assert redact(f"https://t.example/download/{name}") == f"https://t.example/download/{name}"


def test_random_keys_in_every_form_are_hidden() -> None:
    rng = random.Random(444)  # noqa: S311
    alphabet = string.ascii_lowercase + string.digits
    shown = 0
    for _ in range(100):
        key = "".join(rng.choice(alphabet) for _ in range(rng.randint(16, 40)))
        for form in HIDDEN.values():
            if key[:12] in redact(form.format(key)):
                shown += 1
    # About 1 in 200 small-letter keys reads as words (the changelog says so): none do here.
    assert shown <= 20


def test_the_time_of_the_new_forms_grows_with_the_text() -> None:
    def run(units: int) -> float:
        text = "x t.example/rssdownload.php/ab " * units
        start = time.perf_counter()
        redact(text)
        return time.perf_counter() - start

    run(100)
    small, large = run(2_000), run(20_000)
    assert large < max(small, 0.005) * 40
