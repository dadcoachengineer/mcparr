"""The code the torrent clients share, used by a client that is not qBittorrent: its own labels, its
own field names, null where it has no value, and the same masking and limits (#333, #352)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from mcparr.kinds import qbittorrent as qb
from mcparr.kinds import torrents as tq
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.safety.urls import Budget

KIND = "faketorrent"
PASSKEY = "9f8e7d6c5b4a39281706f5e4d3c2b1a0"
HELD = HeldSecrets(["fake-held-secret-0000"])


class Torrents(tq.Torrents):
    """A fake client's torrents, described in its own words."""

    kind = KIND


class Categories(tq.Categories):
    kind = KIND


def urls(item: Mapping[str, Any], budget: Budget) -> Iterator[str]:
    """A client that lists its trackers (Transmission's ``trackerList`` is one string, Deluge's
    ``trackers`` a list of dicts): its own shape, read by the client's own code."""
    for tracker in item.get("trackers") or ():
        if isinstance(tracker, dict) and isinstance(tracker.get("url"), str):
            yield tracker["url"]
    magnet = item.get("magnet")
    if isinstance(magnet, str):
        yield from tq.magnet_trackers(magnet, budget)


def build(item: Mapping[str, Any], declared: Any) -> tq.Torrent:
    trackers = item.get("trackers") or [{}]
    return tq.Torrent(
        name=tq.field(KIND, "torrent.name", item.get("title"), declared),
        category=tq.field(KIND, "torrent.category", item.get("label"), declared),
        state=item.get("status"),
        progress=None,
        ratio=None,
        size=None,
        seeding_time=None,
        added=None,
        completed=None,
        last_activity=None,
        tracker=tq.tracker_host(KIND, trackers[0].get("url"), declared),
        private=None,
    )


def project(listed: list[Any], limit: int) -> tuple[list[tq.Torrent], str | None]:
    return tq.project(
        KIND,
        listed,
        limit,
        urls=urls,
        build=build,
        texts=lambda i: (i.get("title"), i.get("label")),
    )


def torrent(title: str, **kw: Any) -> dict[str, Any]:
    return {
        "title": title,
        "label": "tv",
        "status": "Seeding",
        "trackers": [{"url": f"https://tracker.example.org/{PASSKEY}/announce"}],
        **kw,
    }


def test_a_client_has_its_own_label_and_null_where_it_has_no_value() -> None:
    with holding(HELD):
        shown, note = project([torrent("Show.S01E01")], 10)
    assert note is None
    [one] = shown
    assert one.name == "<<untrusted:faketorrent.torrent.name>>Show.S01E01<</>>"
    assert one.category == "<<untrusted:faketorrent.torrent.category>>tv<</>>"
    assert one.tracker == "<<untrusted:faketorrent.torrent.tracker>>tracker.example.org<</>>"
    assert (one.ratio, one.size, one.added, one.private) == (None, None, None, None)
    page = Torrents(instance="main", total=None, returned=1, truncated=False, items=shown)
    assert page.text().startswith("faketorrent main: 1 torrents")
    assert page.model_dump(mode="json")["items"][0]["ratio"] is None


def test_a_passkey_in_any_tracker_of_any_torrent_is_masked_in_every_name_and_category() -> None:
    magnet = (
        f"magnet:?xt=urn:btih:abc&tr=https%3A%2F%2Ftracker.example.net%2F{PASSKEY[::-1]}%2Fannounce"
    )
    listed = [
        torrent(f"Movie {PASSKEY}", label=f"cat {PASSKEY[::-1]}", magnet=magnet),
        torrent("Other", trackers=[{"url": "https://tracker.example.org/a"}, {"url": "udp://x"}]),
    ]
    with holding(HELD):
        shown, note = project(listed, 1)
    assert note is None
    assert PASSKEY not in repr(shown)
    assert PASSKEY[::-1] not in repr(shown)
    assert "[REDACTED]" in (shown[0].name or "")


def test_the_one_past_the_limit_is_read_for_its_passkeys_too() -> None:
    # A key no shape of text gives away, in the tracker of a torrent that is not shown: it is
    # declared all the same, so a name that is shown does not carry it.
    key = "Zq9Wm2xLt"
    listed = [
        torrent(f"Movie {key} 1080p", trackers=[]),
        torrent("hidden", trackers=[{"url": f"https://tracker.example.org/{key}/announce"}]),
    ]
    with holding(HELD):
        shown, note = project(listed, 1)
    assert note is None
    assert key not in repr(shown)
    assert [t.name for t in shown] == [
        "<<untrusted:faketorrent.torrent.name>>Movie [REDACTED] 1080p<</>>"
    ]


def test_past_the_limits_every_name_category_and_host_is_the_marker_and_the_note_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tq, "MAX_DECLARED", 2)
    listed = [
        torrent(f"T{i}", trackers=[{"url": f"https://t{i}.example.org/{PASSKEY[:-2]}{i:02d}/x"}])
        for i in range(10)
    ]
    with holding(HELD):
        shown, note = project(listed, 5)
    assert note is not None
    assert "hidden" in note
    assert all("[REDACTED]" in (t.name or "") for t in shown)
    assert all(t.state == "Seeding" for t in shown)


def test_a_name_longer_than_the_limit_hides_every_name() -> None:
    with holding(HELD):
        shown, note = project([torrent("n" * (tq.MAX_NAME + 1)), torrent("short")], 5)
    assert note is not None
    assert all("[REDACTED]" in (t.name or "") for t in shown)


def test_the_category_names_are_text_from_outside_under_the_clients_label() -> None:
    with holding(HELD):
        names = tq.category_names(KIND, ["tv", "Movies 4K", "fake-held-secret-0000"])
    assert names[:2] == [
        "<<untrusted:faketorrent.category.name>>tv<</>>",
        "<<untrusted:faketorrent.category.name>>Movies 4K<</>>",
    ]
    assert "fake-held-secret-0000" not in names[2]
    page = Categories(instance="main", categories=names)
    assert page.text().startswith("faketorrent main: 3 categories")


def test_a_clients_models_are_described_by_its_own_docstring_and_share_the_items() -> None:
    schema = Torrents.model_json_schema(mode="serialization")
    assert schema["description"] == "A fake client's torrents, described in its own words."
    assert schema["title"] == "Torrents"
    assert "Torrent" in schema["$defs"]
    assert "description" not in Categories.model_json_schema()
    assert qb.Torrents.model_json_schema()["description"].startswith("A page of torrents.")
    assert list(Torrents.model_fields) == list(qb.Torrents.model_fields)


def test_a_magnet_link_gives_each_tracker_and_reads_no_other_parameter() -> None:
    link = (
        "magnet:?xt=urn:btih:abc&dn=Name&tr=https%3A%2F%2Fa.example%2Fx&tr.1=udp%3A%2F%2Fb.example"
    )
    found = list(tq.magnet_trackers(link, Budget(10**9)))
    assert found == ["https://a.example/x", "udp://b.example"]
    assert list(tq.magnet_trackers("magnet:?xt=urn:btih:abc", Budget(10**9))) == []
    assert list(tq.magnet_trackers("not a link", Budget(10**9))) == []


@pytest.mark.parametrize(
    ("value", "host"),
    [
        ("https://tracker.example.org:443/p/announce", "tracker.example.org"),
        ("udp://open.example.com:6969/announce", "open.example.com"),
        ("http://[2001:db8::1]:6969/announce", None),
        ("", None),
        (None, None),
        (7, None),
        ("a." * 127 + "a", None),
    ],
)
def test_only_the_host_of_a_tracker_url_is_shown(value: object, host: str | None) -> None:
    assert tq.host_of(value) == host


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (1765000000, "2025-12-06T05:46:40Z"),
        (0, None),
        (-1, None),
        (946684799, None),
        (4102444801, None),
        (1765000000.5, None),
        (True, None),
        ("1765000000", None),
        (None, None),
    ],
)
def test_a_unix_time_is_iso_in_utc_and_never_or_unreal_is_null(
    seconds: object, shown: str | None
) -> None:
    assert tq.unix_time(seconds) == shown
