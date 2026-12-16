"""Seeded secrets never survive the redactor. All values are fake; addresses are documentation
ones."""

import time

import pytest

from mcparr.safety.redact import (
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_IP,
    REDACTED_URL,
    redact,
)

FAKE_HEX_KEY = "0123456789abcdef" * 2
FAKE_PLEX_TOKEN = "FakePlexTok3nXyZ0000"


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("GET /api/v2?apikey=fake-api-key-0000&cmd=get_activity", "fake-api-key-0000"),
        ("url /x?api_key=notreal123&y=1", "notreal123"),
        ("/library?X-Plex-Token=FAKEPLEX", "FAKEPLEX"),
        ("token=abc.def.ghi", "abc.def.ghi"),
        ("password=hunter2-fake", "hunter2-fake"),
        ("passkey: fakepasskey", "fakepasskey"),
        ("{'password': 'fake-pw'}", "fake-pw"),
        ('{"apiKey": "fake-key-with \\" quote"}', "fake-key-with"),
        ('{"Authorization": "Bearer fake.jwt.value"}', "fake.jwt.value"),
        ("Authorization: Bearer fake.jwt.value", "fake.jwt.value"),
        ("cookie: SID=fakesession; other=fakeother", "fakesession"),
        ("cookie: SID=fakesession; other=fakeother", "fakeother"),
        ("X-Api-Key: fake-api-key-0000", "fake-api-key-0000"),
        ("aax activation_bytes=1a2b3c4d done", "1a2b3c4d"),
        ("session_id=fake-sess done", "fake-sess"),
    ],
)
def test_secret_values_are_removed(text: str, secret: str) -> None:
    out = redact(text)
    assert secret not in out
    assert REDACTED in out


def test_parameter_names_and_other_parameters_survive() -> None:
    out = redact("/api/v2?cmd=get_activity&apikey=fake-api-key-0000&length=50")
    assert out == f"/api/v2?cmd=get_activity&apikey={REDACTED}&length=50"


def test_tracker_announce_urls_are_removed_whole() -> None:
    for url in [
        "https://tracker.example.com/fakepasskey0000/announce",
        "https://tracker.example.net/announce.php?passkey=fake",
        "udp://tracker.example.org:1337/announce",
        "http://tracker.example.com/scrape?info_hash=x",
    ]:
        out = redact(f"tracker {url} replied")
        assert out == f"tracker {REDACTED_URL} replied"


def test_url_userinfo_is_removed() -> None:
    out = redact("connecting to http://admin:fake-pw@192.0.2.10:8080/api")
    assert "admin" not in out
    assert "fake-pw" not in out
    assert out == f"connecting to http://{REDACTED}@{REDACTED_IP}:8080/api"


def test_email_addresses_are_removed() -> None:
    assert redact("requested by person@example.com today") == f"requested by {REDACTED_EMAIL} today"


@pytest.mark.parametrize(
    "address",
    ["192.0.2.10", "198.51.100.255", "203.0.113.0", "8.8.8.8", "127.0.0.1"],
)
def test_ipv4_addresses_are_removed(address: str) -> None:
    assert redact(f"from {address}:443 ok") == f"from {REDACTED_IP}:443 ok"


@pytest.mark.parametrize(
    "address",
    ["2001:db8::1", "2001:db8:0:1::5", "2001:db8::1%eth0", "::1", "2001:db8:1:2:3:4:5:6"],
)
def test_ipv6_addresses_are_removed(address: str) -> None:
    assert redact(f"peer {address} up") == f"peer {REDACTED_IP} up"


def test_bracketed_ipv6_with_port() -> None:
    assert redact("http://[2001:db8::5]:443/") == f"http://[{REDACTED_IP}]:443/"


@pytest.mark.parametrize(
    "text",
    [
        "Sonarr 4.0.20.3014 started",
        "version 1.2.3.4.5",
        "build 10.0.19045.1234",
        "not an address 999.1.1.1",
        "at 10:30:00 and 1:2:3",
        "std::vector and ::",
        "Some.Show.S01E02.1080p.WEB-DL.x264-GROUP",
        "[Info] DownloadDecisionMaker: Processing 50 releases",
        "Supercalifragilisticexpialidocious",
        "lowercaseanddigits0123456789abcdef",
        "sort=title&page=2&monitored=true",
        "Show_Name_S01E01_1080p_WEB_DL.mkv",
        "Spider-Man-No-Way-Home-2021-1080p",
        "Movie.Title.2019.2160p.UHD.BluRay.REMUX.HDR.HEVC.Atmos-GROUP",
        "12:30:45.123 and Class::method",
    ],
)
def test_ordinary_text_is_left_intact(text: str) -> None:
    assert redact(text) == text


def test_long_hex_runs_are_removed() -> None:
    assert redact(f"key {FAKE_HEX_KEY} end") == f"key {REDACTED} end"


def test_token_like_runs_are_removed() -> None:
    assert redact(f"plex {FAKE_PLEX_TOKEN} end") == f"plex {REDACTED} end"


def test_redaction_is_idempotent() -> None:
    text = f"apikey={FAKE_HEX_KEY} user@example.com 192.0.2.1 {FAKE_PLEX_TOKEN}"
    once = redact(text)
    assert redact(once) == once


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("SONARR__AUTH__APIKEY=FAKE1abc", "FAKE1abc"),
        ("MY_API_KEY=fakevalue", "fakevalue"),
        ("QBT_PASSWORD=fakepw", "fakepw"),
        ("PLEX_TOKEN=fakeplex", "fakeplex"),
        ("x-api-key=fakehdr", "fakehdr"),
        ("radarr-apikey=fakeradarr", "fakeradarr"),
        ("PHPSESSID=fakesess", "fakesess"),
        ("config.apikey: fakecfg", "fakecfg"),
        ("{'Authorization': 'Bearer fake.single.quote'}", "fake.single.quote"),
        ("authorization=Bearer-fakebearer", "fakebearer"),
        ("password = 'hunter 2 fake'", "2 fake"),
        ('"api_key": "fake with spaces"', "with spaces"),
        ("apikey%3DFAKEENC%26next=1", "FAKEENC"),
        (
            "magnet:?xt=urn:btih:x&tr=http%3A%2F%2Ft.example.com%2Fannounce%3Fpasskey%3DFAKEPK&dn=x",
            "FAKEPK",
        ),
        (
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.ZmFrZXNpZ25hdHVyZQ end",
            "ZmFrZXNpZ25hdHVyZQ",
        ),
    ],
)
def test_prefixed_quoted_and_encoded_credentials_are_removed(text: str, secret: str) -> None:
    assert secret not in redact(text)


def test_encoded_magnet_tracker_keeps_the_rest_of_the_link() -> None:
    out = redact("magnet:?xt=urn:btih:x&tr=udp%3A%2F%2Ft.example.org%3A1337%2Fannounce&dn=Name")
    assert out == f"magnet:?xt=urn:btih:x&tr={REDACTED_URL}&dn=Name"


def test_ipv4_mapped_ipv6_is_removed_whole() -> None:
    assert redact("peer ::ffff:192.0.2.1 up") == f"peer {REDACTED_IP} up"


def test_whole_jwt_is_removed() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.ZmFrZXNpZ25hdHVyZQ"
    assert redact(f"token {jwt} end") == f"token {REDACTED} end"


def test_long_input_is_cut_before_redaction() -> None:
    out = redact("a" * 100, max_length=10)
    assert out == "a" * 10 + "…[truncated before redaction]"


@pytest.mark.parametrize(
    "text",
    [
        "1." * 100_000,
        "aA1" * 70_000,
        "a.b" * 70_000 + "@",
        "http://" * 30_000,
        "http%3A%2F%2F" * 16_000,
        "a@" * 100_000,
        "x" + "=" * 200_000,
        "apikey=" + "%41" * 70_000,
        '"password": "' + "a" * 200_000,
        "::" * 100_000,
        "eyJ" + "a" * 200_000,
    ],
)
def test_redaction_time_is_linear_on_hostile_input(text: str) -> None:
    started = time.perf_counter()
    redact(text, max_length=len(text))
    assert time.perf_counter() - started < 1.0
