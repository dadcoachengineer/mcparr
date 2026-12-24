"""A login in the path or query of a link (#476): hidden in the forms IPTV providers use, and
ordinary links and paths left alone."""

from __future__ import annotations

import itertools
import time

import pytest

from mcparr.safety.redact import redact

USER, PASSWORD = "alice7", "Zx9pQw3rT5"
HOST = "tv.example.net:8080"
HIDDEN = {
    "live": "http://" + HOST + "/live/{u}/{p}/12345.ts",
    "live, no extension": "http://" + HOST + "/live/{u}/{p}/12345",
    "live, list": "http://" + HOST + "/live/{u}/{p}/12345.m3u8",
    "movie": "http://" + HOST + "/movie/{u}/{p}/777.mkv",
    "series": "https://" + HOST + "/series/{u}/{p}/777.mp4",
    "timeshift": "http://" + HOST + "/timeshift/{u}/{p}/60/2026-12-24:10-00/5.ts",
    "no port": "http://tv.example.net/live/{u}/{p}/1.ts",
    "no scheme": HOST + "/live/{u}/{p}/1.ts",
    "double slash": "//" + HOST + "/live/{u}/{p}/1.ts",
    "query after": "http://" + HOST + "/live/{u}/{p}/1.ts?x=1&y=2",
    "upper case": "HTTP://TV.EXAMPLE.NET/LIVE/{u}/{p}/1.TS",
    "request": "GET /live/{u}/{p}/1.ts HTTP/1.1",
    "request, timeshift": '"GET /timeshift/{u}/{p}/60/2026-12-24:10-00/5.ts HTTP/1.1" 200',
    "percent": "http%3A%2F%2Ftv.example.net%3A8080%2Flive%2F{u}%2F{p}%2F1.ts",
    "double percent": "http%253A%252F%252Ftv.example.net%252Flive%252F{u}%252F{p}%252F1.ts",
    "json": r"http:\/\/tv.example.net\/live\/{u}\/{p}\/1.ts",
    "json in json": r"http:\\/\\/tv.example.net\\/live\\/{u}\\/{p}\\/1.ts",
    "in a quote": '{{"url": "http://tv.example.net:8080/live/{u}/{p}/1.ts"}}',
    "in a link": "https://r.example/go?u=http://tv.example.net/live/{u}/{p}/1.ts",
    "ipv6 host": "http://[2001:db8::1]:8080/live/{u}/{p}/1.ts",
    "trailing slash": "http://tv.example.net/live/{u}/{p}/1.ts/",
    "trailing slashes": "http://tv.example.net/live/{u}/{p}/1.ts//",
    "no extension, dot": "http://tv.example.net/live/{u}/{p}/12345.",
    "kodi header": "http://tv.example.net/live/{u}/{p}/1.m3u8|User-Agent=Mozilla/5.0",
    "kodi referer": "http://tv.example.net/live/{u}/{p}/1.m3u8|Referer=http://a.example/",
    "kodi, deep": "http://tv.example.net/live/{u}/{p}/1.m3u8|Referer=http://a.example/x/y/z",
    "in a link, encoded": "https://r.ex/go?u=http%3A%2F%2Ftv.example.net%2Flive%2F{u}%2F{p}%2F1",
}
QUERIES = {
    "get.php": "http://tv.example.net/get.php?username={u}&password={p}&type=m3u_plus",
    "password first": "http://tv.example.net/get.php?password={p}&username={u}",
    "xmltv": "http://tv.example.net/xmltv.php?username={u}&password={p}",
    "player_api": "http://tv.example.net/player_api.php?username={u}&password={p}&action=x",
    "user": "http://tv.example.net/api?user={u}&pass={p}",
    "login": "http://tv.example.net/api?login={u}&pwd={p}",
    "html": "http://tv.example.net/get.php?username={u}&amp;password={p}",
    "encoded equals": "http://tv.example.net/get.php?username%3D{u}%26password%3D{p}",
    "single letters": "http://tv.example.net/get.php?u={u}&p={p}",
    "array": "http://tv.example.net/get.php?user[]={u}&password[]={p}",
    "key": "http://tv.example.net/api?user={u}&key={p}",
    "token": "http://tv.example.net/api?user={u}&token={p}",
    "secret": "http://tv.example.net/api?username={u}&secret={p}",
    "no host": "/get.php?username={u}&password={p}",
    "no host, xmltv": "/xmltv.php?username={u}&password={p}",
    "percent separator": "http://tv.example.net/get.php?username={u}%26password={p}",
    "json separator": r"http://tv.example.net/get.php?username={u}\u0026password={p}",
    "encoded names": "http://tv.example.net/get.php?user%6Eame={u}&pass%77ord={p}",
    "upper names": "http://tv.example.net/get.php?USERNAME={u}&PASSWORD={p}",
    "request": "GET /get.php?username={u}&password={p} HTTP/1.1",
    "no scheme": "tv.example.net/get.php?username={u}&password={p}",
    "in a link": "https://r.example/go?u=http://tv.example.net/get.php?username={u}&password={p}",
}


def shows(text: str, *values: str) -> bool:
    return any(value.lower() in text.lower() for value in values)


@pytest.mark.parametrize("form", {**HIDDEN, **QUERIES}.values(), ids={**HIDDEN, **QUERIES})
def test_the_login_in_a_link_is_hidden(form: str) -> None:
    found = redact(form.format(u=USER, p=PASSWORD))
    assert not shows(found, USER, PASSWORD), found
    assert not shows(found, USER[:3], PASSWORD[:3]), found


@pytest.mark.parametrize("form", HIDDEN.values(), ids=HIDDEN)
def test_only_the_two_parts_are_hidden(form: str) -> None:
    found = redact(form.format(u=USER, p=PASSWORD))
    assert found.lower().count("[redacted]") == 2, found
    assert any(word in found.lower() for word in ("live", "movie", "series", "timeshift"))


def test_a_user_name_with_no_password_in_the_query_is_left_alone() -> None:
    line = "http://tv.example.net/player_api.php?username=alice7&action=get_live_categories"
    assert redact(line) == line


def test_the_user_name_of_another_link_is_not_hidden_by_this_ones_password() -> None:
    line = "http://a.example/x?username=bob and http://b.example/y?password=hunter2x"
    assert "bob" in redact(line)


ORDINARY = [
    "/media/movie/Some Film/Extras/1.mkv",
    "/data/series/Show/Season 1/1.mkv",
    "/data/torrents/movies/Some.Film.2020.1080p.BluRay.x264-GRP/1.mkv",
    "/mnt/user/live/backups/2026/1.tar",
    "/srv/series/Show Name/Season 2/12.mkv",
    "/mnt/movie/Some Film (2020)/Extras/2.mkv",
    "open /var/lib/series/a/b/3.ts: no such file",
    "path=/library/movie/Some/Thing/9.mp4",
    "/live/streams/1.ts",
    "/live/12345.ts",
    "/live/a/12345.ts",
    "http://tv.example.net/live/a/b/c/1.ts",
    "/list?p=2",
    "/forum/topic?id=5&p=3",
    "http://tv.example.net/x?user=5&p=2",
    "http://tv.example.net/x?p=3&user=5",
    "http://tv.example.net/x?page=2&p=3",
    "http://tv.example.net/x?p=3&order=asc",
    "http://tv.example.net/timeshift/a/b/60min/2026-12-24:10-00/5.ts",
    "http://tv.example.net/timeshift/a/b/60/" + "x1" * 20 + "/5.ts",
    "http://tv.example.net/live/a/b/notanumber",
    "http://tv.example.net/live/a/b/",
    "http://tv.example.net/timeshift/a/b/60/1.ts",
    "http://tv.example.net/timeshift/a/b/x/2026-12-24/5.ts",
    "http://tv.example.net/user/repo/123",
    "https://git.example.com/org/project/issues/123",
    "https://forum.example.com:8443/t/some-topic/123",
    "https://img.example.com:8080/thumb/200/1.jpg",
    "http://api.example.com:8080/api/v1/12345",
    "http://sonarr.example.net:8989/api/v3/series/12",
    "http://radarr.example.net:7878/api/v3/movie/12?page=2",
    "https://tracker.example.org/movies/12/credits",
    "http://tv.example.net/get.php?type=m3u&output=ts",
    "http://tv.example.net/api?username=alice7 and then a password",
    "http://x.example/live?username=bob",
    "https://docs.example.com/guides/live-tv/setting-up/1",
]
LINKS = [
    f"{scheme}://{host}{port}/{a}/{b}/{c}"
    for scheme, host, port, (a, b, c) in itertools.product(
        ("http", "https"),
        ("api.example.com", "img.example.net", "forum.example.org", "tv.example.net"),
        ("", ":8080", ":8443"),
        [
            ("api", "v1", "12345"),
            ("api", "v2", "1"),
            ("user", "repo", "123"),
            ("org", "project", "42"),
            ("images", "thumb", "300.jpg"),
            ("images", "full", "9.png"),
            ("forum", "topic", "777"),
            ("t", "some-topic", "123"),
            ("posts", "2020", "15"),
            ("v3", "items", "88"),
            ("blog", "2026", "12.html"),
            ("files", "docs", "7.pdf"),
            ("a", "b", "1"),
            ("users", "bob", "settings"),
            ("download", "release", "v1.2.3.tar.gz"),
        ],
    )
]


def test_the_ordinary_table_is_large() -> None:
    assert len(LINKS) >= 300
    assert len(ORDINARY) >= 25


@pytest.mark.parametrize("line", ORDINARY)
def test_an_ordinary_line_does_not_change(line: str) -> None:
    assert redact(line) == line


def test_300_links_with_three_short_parts_do_not_change() -> None:
    changed = [link for link in LINKS if redact(link) != link]
    assert changed == []


def test_a_link_with_no_word_in_front_is_not_recognized() -> None:
    # The docs say so: ``/user/repo/123`` looks the same as ``/USER/PASSWORD/12345``.
    line = "http://tv.example.net:8080/alice7/Zx9pQw3rT5/12345"
    assert redact(line) == line


def test_a_cut_link_has_its_login_hidden_at_every_length() -> None:
    link = f"see http://tv.example.net:8080/live/{USER}/{PASSWORD}/12345.ts and then more text"
    for length in range(30, len(link)):
        found = redact(link, max_length=length)
        for part in (USER, PASSWORD):
            for size in (2, 3, len(part)):
                assert part[:size] not in found.replace("[REDACTED]", ""), (length, found)


@pytest.mark.timing
def test_the_time_grows_with_the_text() -> None:
    def run(units: int) -> float:
        text = "x tv.example.net/live/a/b/ " * units
        best = float("inf")
        for _ in range(5):  # the best of several runs: a busy machine slows some, never all
            start = time.perf_counter()
            redact(text)
            best = min(best, time.perf_counter() - start)
        return best

    run(100)
    small, large = run(2_000), run(20_000)
    assert large < max(small, 0.005) * 40


@pytest.mark.parametrize("depth", [10, 350, 3000])
def test_a_deep_nest_of_links_is_read_without_a_deep_stack_in_linear_time(depth: int) -> None:
    text = "https://r.example/go?u=" * depth + f"http://tv.example.net/live/{USER}/{PASSWORD}/1.ts"
    start = time.perf_counter()
    found = redact(text)
    assert USER not in found
    assert PASSWORD not in found
    assert time.perf_counter() - start < 2


def test_the_cut_slid_over_a_link_in_a_link_never_shows_the_login() -> None:
    text = f"x https://r.example/go?u=http://tv.example.net/live/{USER}/{PASSWORD}/1.ts y"
    for length in range(20, len(text)):
        found = redact(text, max_length=length).replace("[REDACTED]", "")
        assert USER[:2] not in found.split("live/")[-1], (length, found)
        assert PASSWORD[:2] not in found.split("live/")[-1], (length, found)


AFTER = [".", ",", ":", ";", "!", "...", "|", "*", "&quot;", "&gt;", "&#39;", "%0A", "%22", "&z=1"]


@pytest.mark.parametrize("after", AFTER)
@pytest.mark.parametrize("form", ["live", "timeshift", "in a link", "request"])
def test_a_sign_after_the_link_does_not_keep_the_login_from_being_hidden(
    form: str, after: str
) -> None:
    line = HIDDEN[form].format(u=USER, p=PASSWORD)
    if form == "in a link":
        line += after
    else:
        line = line.replace(" HTTP/1.1", "") + after
    found = redact(line)
    assert not shows(found, USER, PASSWORD), found


def test_the_login_is_hidden_in_a_link_that_ends_the_text_in_a_letter_run() -> None:
    # A number with letters after it is not a number: ``1abc`` is not a stream's number.
    line = f"http://tv.example.net/live/{USER}/{PASSWORD}/12345abc"
    assert redact(line) == line


def test_a_query_cut_before_its_password_has_its_user_name_hidden_at_every_length() -> None:
    for plain in (
        f"see http://tv.example.net/get.php?username={USER}&password={PASSWORD} and more",
        rf"see http:\/\/tv.example.net\/get.php?username={USER}&password={PASSWORD} and more",
        f"see GET /get.php?username={USER}&password={PASSWORD} HTTP/1.1",
    ):
        for length in range(10, len(plain)):
            found = redact(plain, max_length=length)
            assert USER[:2] not in found.split("username=")[-1], (length, found)


def test_a_cut_in_the_query_does_not_hide_a_path_that_is_not_a_stream() -> None:
    line = "https://r.example/live/a/b/c/1.ts?x=abcdefgh and more text after it"
    found = redact(line, max_length=len("https://r.example/live/a/b/c/1.ts?x=abc"))
    assert found.startswith("https://r.example/live/a/b/c/1.ts?x=")


def test_the_passes_for_text_with_a_held_value_s_mark_hide_a_login_too() -> None:
    from mcparr.safety.redact import HELD_MARK, _redact_marked

    line = (
        f"{HELD_MARK} http://tv.example.net/live/{USER}/{PASSWORD}/1.ts"
        f" and http://tv.example.net/get.php?username={USER}&password=x"
    )
    found = _redact_marked(line, keep_marks=False)
    assert not shows(found, USER, PASSWORD), found


@pytest.mark.timing
def test_a_path_of_many_words_is_read_in_time_that_grows_with_its_length() -> None:
    def run(units: int) -> float:
        text = "http://tv.example.net/" + "live/" * units
        best = float("inf")
        for _ in range(5):  # the best of several runs: a busy machine slows some, never all
            start = time.perf_counter()
            redact(text)
            best = min(best, time.perf_counter() - start)
        return best

    run(1000)
    small, large = run(4_000), run(32_000)
    assert large < max(small, 0.005) * 30


@pytest.mark.parametrize(
    "line",
    [
        "http://tv.example.net/get.php?u={u}&p={p}",
        "http://tv.example.net/get.php?username={u}&p={p}",
        "http://tv.example.net/get.php?p={p}&username={u}",
        "http://tv.example.net/get.php?user=7&p={p}",
    ],
)
def test_a_p_beside_a_user_name_is_a_password(line: str) -> None:
    found = redact(line.format(u=USER, p=PASSWORD))
    assert not shows(found, USER, PASSWORD), found


@pytest.mark.parametrize(
    "plain",
    [
        rf"see http:\/\/tv.example.net\/live\/{USER}\/{PASSWORD}\/1.ts and more text after it",
        f"see http://tv.example.net/get.php?username={USER}\\u0026password={PASSWORD} and more",
        f"see http://tv.example.net/get.php?username={USER}&password={PASSWORD} and more",
    ],
)
def test_a_cut_on_a_backslash_or_a_begun_escape_never_shows_the_user_name(plain: str) -> None:
    for length in range(10, len(plain)):
        found = redact(plain, max_length=length)
        assert "alic" not in found, (length, found)


def test_a_link_nested_past_the_limit_has_its_query_hidden_whole() -> None:
    from mcparr.safety.logins import hide_logins

    deep = "https://r.example/go?u=" * 9 + "http://tv.example.net/get.php?x=1"
    found = hide_logins(deep, "[X]")
    assert "tv.example.net" not in found
    assert found.endswith("?[X]")
