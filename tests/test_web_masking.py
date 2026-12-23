"""The Settings, Masking API (#333, step 4e): the page's data, saving, and the log of changes."""

from __future__ import annotations

import contextlib
import random
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from test_web_instances import PASSWORD, Site

from mcparr.config import CONFIG_FILE, parse_config
from mcparr.db import Database, DatabaseError, MaskingChange, MaskingUpdate
from mcparr.kinds import KINDS
from mcparr.masking_audit import NOTE_MEANINGS, MaskingLog
from mcparr.masking_policy import (
    LOCKED,
    MaskPolicy,
    Problem,
    Report,
    ValueKind,
    capabilities,
    defaults,
    resolve,
)
from mcparr.reload import Fingerprint, fingerprint
from mcparr.runtime import load_runtime
from mcparr.web import instances as inst
from mcparr.web import masking as page
from mcparr.web.api import API_PREFIX

pytestmark = pytest.mark.anyio

URL = API_PREFIX + "/settings/masking"
CAPS = capabilities(KINDS)
# Two kinds that follow the settings in this build, and one that does not.
MOVED = sorted(name for name, caps in CAPS.items() if caps.on_masker)
assert "qbittorrent" in MOVED
UNMOVED = "shelfmark"
assert not CAPS[UNMOVED].on_masker


@pytest.fixture
def site(tmp_path: Path) -> Site:
    (tmp_path / CONFIG_FILE).write_text("", encoding="utf-8")
    return Site(tmp_path, kinds=KINDS)


def write(site: Site, document: dict[str, Any]) -> None:
    (site.data_dir / CONFIG_FILE).write_text(yaml.safe_dump(document), encoding="utf-8")


def saved(site: Site) -> Any:
    return (yaml.safe_load((site.data_dir / CONFIG_FILE).read_text(encoding="utf-8")) or {}).get(
        "masking"
    )


async def view(c: httpx.AsyncClient) -> dict[str, Any]:
    body: dict[str, Any] = (await c.get(URL)).json()
    return body


async def put(c: httpx.AsyncClient, services: Any, **extra: Any) -> httpx.Response:
    current = await view(c)
    return await c.put(URL, json={"revision": current["revision"], "services": services, **extra})


def service(body: dict[str, Any], name: str) -> dict[str, Any]:
    [found] = [s for s in body["services"] if s["kind"] == name]
    assert isinstance(found, dict)
    return found


def states(body: dict[str, Any], name: str) -> dict[str, str]:
    return {v["kind"]: v["current"] for v in service(body, name)["values"]}


def rows(site: Site) -> list[tuple[str, str, str, str, str, str | None]]:
    return [
        (c.service, c.kind, c.from_state, c.to_state, c.source, c.actor)
        for c in reversed(site.db.masking_changes())
    ]


# --- what the page shows ------------------------------------------------------------------------


async def test_a_service_lists_the_kinds_it_has_and_no_credential(site: Site) -> None:
    async with site.client() as c:
        body = await view(c)
    qbit = service(body, "qbittorrent")
    assert qbit["on_masker"] is True
    assert [v["kind"] for v in qbit["values"]] == [
        k.value for k in page.VALUES if k in CAPS["qbittorrent"].values
    ]
    assert {v["kind"]: v["default"] for v in qbit["values"]}["address"] == "mask"
    assert {v["kind"]: v["default"] for v in qbit["values"]}["tracker_name"] == "show"
    assert all(v["kind"] != "credential" for s in body["services"] for v in s["values"])
    assert body["problems"] == []
    assert isinstance(body["revision"], str)


async def test_a_service_not_on_the_masker_says_so_and_has_no_rows(site: Site) -> None:
    # Every service that has kinds has moved: the one that is not has no free text, so no kind.
    async with site.client() as c:
        body = await view(c)
    unmoved = service(body, UNMOVED)
    assert unmoved["on_masker"] is False
    assert unmoved["values"] == []
    assert unmoved["has_values"] is False


async def test_services_that_are_set_up_come_first(site: Site) -> None:
    write(
        site,
        {
            "instances": [
                {"kind": "kuma", "name": "main", "url": "http://192.0.2.10:3001", "enabled": False}
            ]
        },
    )
    async with site.client() as c:
        body = await view(c)
    names = [s["kind"] for s in body["services"]]
    assert names[0] == "kuma"
    assert service(body, "kuma")["instances"] == 1
    rest = [s["title"].lower() for s in body["services"][1:]]
    assert rest == sorted(rest)


async def test_the_page_says_what_each_kind_is_and_the_path_note_is_there(site: Site) -> None:
    async with site.client() as c:
        body = await view(c)
    for s in body["services"]:
        for v in s["values"]:
            assert v["title"]
            assert v["covers"]
            assert v["what"]
    assert "best effort" in (page.VALUES[ValueKind.FILE_PATH].note or "")


# --- saving -------------------------------------------------------------------------------------


async def test_widening_needs_no_password_and_writes_the_file_and_one_row(site: Site) -> None:
    async with site.client() as c:
        refused = await put(c, {"qbittorrent": {"address": "show"}}, password=PASSWORD)
        assert refused.status_code == 400
        assert saved(site) is None
        ok = await put(c, {"qbittorrent": {"address": "show"}})
    assert ok.status_code == 200
    assert states(ok.json(), "qbittorrent")["address"] == "show"
    assert saved(site) == {"services": {"qbittorrent": {"address": "show"}}}
    assert rows(site) == [("qbittorrent", "address", "mask", "show", "web", "admin")]


async def test_narrowing_writes_only_what_differs_from_the_default(site: Site) -> None:
    async with site.client() as c:
        await put(c, {"qbittorrent": {"address": "show", "tracker_name": "mask"}})
        assert saved(site) == {
            "services": {"qbittorrent": {"address": "show", "tracker_name": "mask"}}
        }
        back = await put(c, {"qbittorrent": {"address": "mask", "tracker_name": "show"}})
    assert back.status_code == 200
    # Back at the defaults: no line is left, not even an empty section.
    assert saved(site) is None
    assert rows(site) == [
        ("qbittorrent", "address", "mask", "show", "web", "admin"),
        ("qbittorrent", "tracker_name", "show", "mask", "web", "admin"),
        ("qbittorrent", "address", "show", "mask", "web", "admin"),
        ("qbittorrent", "tracker_name", "mask", "show", "web", "admin"),
    ]


async def test_a_kind_the_request_leaves_out_keeps_what_the_file_gives(site: Site) -> None:
    write(site, {"masking": {"services": {"qbittorrent": {"email": "show"}}}})
    async with site.client() as c:
        await put(c, {"qbittorrent": {"address": "show"}})
    assert saved(site) == {"services": {"qbittorrent": {"address": "show", "email": "show"}}}


async def test_saving_a_service_changes_no_other_service(site: Site) -> None:
    write(site, {"masking": {"services": {"kuma": {"address": "show"}}}})
    async with site.client() as c:
        await put(c, {"qbittorrent": {"address": "show"}})
    assert saved(site)["services"]["kuma"] == {"address": "show"}


@pytest.mark.parametrize(
    ("services", "word"),
    [
        ({"qbittorrent": {"credential": "show"}}, "can never be shown"),
        ({"qbittorrent": {"credential": "mask"}}, "can never be shown"),
        ({UNMOVED: {"address": "show"}}, "does not follow"),
        ({"nosuch": {"address": "show"}}, "no such service"),
        ({"qbittorrent": {"nosuch": "show"}}, "not a kind"),
        ({"kuma": {"tracker_name": "show"}}, "hold no"),
        ({"qbittorrent": {"address": "sho"}}, "show or mask"),
        ({"qbittorrent": {"address": True}}, "show or mask"),
        ({"qbittorrent": {"address": None}}, "show or mask"),
        ({"qbittorrent": ["address"]}, "object"),
        (["qbittorrent"], "object"),
    ],
)
async def test_a_request_the_page_would_never_send_is_refused(
    site: Site, services: Any, word: str
) -> None:
    async with site.client() as c:
        response = await put(c, services)
    assert response.status_code == 400
    assert word in response.json()["error"]
    assert saved(site) is None
    assert rows(site) == []


async def test_too_many_services_the_page_does_not_know_refuse_the_save_and_say_why(
    site: Site,
) -> None:
    strangers = {f"nosuch{n}": {"address": "show"} for n in range(64)}
    write(site, {"masking": {"services": strangers}})
    before = (site.data_dir / CONFIG_FILE).read_bytes()
    async with site.client() as c:
        response = await put(c, {"qbittorrent": {"address": "show"}})
    message = response.json()["error"]
    assert response.status_code == 400
    assert "64 services" in message
    assert "does not know" in message
    assert "reads at most 64" in message
    assert "Take them out of config.yaml" in message
    assert "could not be written" not in message
    assert (site.data_dir / CONFIG_FILE).read_bytes() == before
    assert rows(site) == []


async def test_a_save_that_would_be_written_as_something_else_is_refused(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The safety net: if the file would say something other than what was asked, whatever the
    cause, nothing is written."""
    real = parse_config
    monkeypatch.setattr(
        "mcparr.web.masking.parse_config",
        lambda *a, **k: real(*a, **k).model_copy(update={"masking": None}),
    )
    async with site.client() as c:
        response = await put(c, {"qbittorrent": {"address": "show"}})
    assert response.status_code == 400
    assert "could not be written as asked" in response.json()["error"]
    assert saved(site) is None
    assert rows(site) == []


async def test_a_long_or_odd_service_name_is_not_repeated_in_the_refusal(site: Site) -> None:
    async with site.client() as c:
        long = await put(c, {"x" * 300: {"address": "show"}})
        odd = await put(c, {"apikey=fake-api-key-SECRET-0001": {"address": "show"}})
    for response in (long, odd):
        assert response.status_code == 400
        assert "MCParr has no such service" in response.json()["error"]
    assert "xxxx" not in long.json()["error"]
    assert "SECRET" not in odd.json()["error"]


async def test_too_many_entries_the_page_does_not_know_refuse_the_save_and_say_why(
    site: Site,
) -> None:
    """8 entries of kinds the page does not know, plus the one it must write, are over the 8 a
    service may have: the save is refused, the file and the log stay as they were, and the person
    is told what to take out."""
    strangers = {f"tattoo{n}": "mask" for n in range(8)}
    write(site, {"masking": {"services": {"qbittorrent": strangers}}})
    before = (site.data_dir / CONFIG_FILE).read_bytes()
    async with site.client() as c:
        body = await view(c)
        assert sum(p["code"] == "unknown" for p in body["problems"]) == 8
        response = await put(c, {"qbittorrent": {"address": "show"}})
        message = response.json()["error"]
    assert response.status_code == 400
    assert "qBittorrent" in message
    assert "8 entries" in message
    assert "does not know" in message
    assert "Take them out of config.yaml" in message
    assert not any(word in message for word in ("tattoo0", "tattoo7"))
    assert (site.data_dir / CONFIG_FILE).read_bytes() == before
    assert rows(site) == []


async def test_a_stale_revision_is_refused_and_logs_nothing(site: Site) -> None:
    async with site.client() as c:
        old = (await view(c))["revision"]
        await put(c, {"qbittorrent": {"address": "show"}})
        stale = await c.put(
            URL, json={"revision": old, "services": {"qbittorrent": {"email": "show"}}}
        )
    assert stale.status_code == 409
    assert saved(site) == {"services": {"qbittorrent": {"address": "show"}}}
    assert len(rows(site)) == 1


async def test_a_hand_edit_after_the_page_loaded_is_not_overwritten(site: Site) -> None:
    async with site.client() as c:
        seen = await view(c)
        write(site, {"masking": {"services": {"kuma": {"email": "show"}}}})
        response = await c.put(
            URL,
            json={"revision": seen["revision"], "services": {"qbittorrent": {"address": "show"}}},
        )
    assert response.status_code == 409
    assert saved(site) == {"services": {"kuma": {"email": "show"}}}
    assert rows(site) == []


async def test_the_reload_after_a_web_save_adds_no_second_row(site: Site) -> None:
    async with site.client() as c:
        await put(c, {"qbittorrent": {"address": "show"}})
    loaded = load_runtime(
        site.data_dir,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=frozenset(),
        env={},
        masking=CAPS,
    )
    assert MaskingLog(site.db, CAPS).record(loaded.policy, reports=loaded.masking_reports)
    assert len(rows(site)) == 1


async def test_other_pages_keep_the_section(site: Site) -> None:
    async with site.client() as c:
        await put(c, {"qbittorrent": {"address": "show"}})
        current = (await c.get(API_PREFIX + "/settings/logging")).json()
        saved_log = await c.put(
            API_PREFIX + "/settings/logging",
            json={
                "revision": current["revision"],
                "destinations": [{"name": "x", "host": "192.0.2.20", "transport": "tcp"}],
            },
        )
    assert saved_log.status_code == 200
    assert saved(site) == {"services": {"qbittorrent": {"address": "show"}}}


async def _save_logging(c: httpx.AsyncClient, host: str) -> httpx.Response:
    current = (await c.get(API_PREFIX + "/settings/logging")).json()
    return await c.put(
        API_PREFIX + "/settings/logging",
        json={
            "revision": current["revision"],
            "destinations": [{"name": "x", "host": host, "transport": "tcp"}],
        },
    )


_UNMANAGED = {
    "services": {
        "nosuch": {"address": "show"},
        UNMOVED: {"address": "show"},
        "kuma": {"tattoo": "show"},
        "qbittorrent": {"tattoo": "mask", "email": "show"},
    },
    "extra": 1,
}


async def test_a_save_of_another_page_after_the_masking_page_keeps_what_it_wrote(
    site: Site,
) -> None:
    write(site, {"masking": _UNMANAGED})
    async with site.client() as c:
        assert (await put(c, {"qbittorrent": {"address": "show"}})).status_code == 200
        after_page = saved(site)
        assert (await _save_logging(c, "192.0.2.20")).status_code == 200
        assert saved(site) == after_page
        assert (await _save_logging(c, "192.0.2.21")).status_code == 200
        assert saved(site) == after_page
    assert after_page["services"]["qbittorrent"] == {
        "tattoo": "mask",
        "email": "show",
        "address": "show",
    }
    assert after_page["services"]["nosuch"] == {"address": "show"}
    assert after_page["extra"] == 1


async def test_a_save_of_the_masking_page_after_another_page_writes_what_the_page_says(
    site: Site,
) -> None:
    write(site, {"masking": _UNMANAGED})
    async with site.client() as c:
        assert (await _save_logging(c, "192.0.2.20")).status_code == 200
        assert saved(site) == _UNMANAGED
        assert (await put(c, {"qbittorrent": {"address": "show"}})).status_code == 200
        assert saved(site)["services"]["qbittorrent"]["address"] == "show"
        # Back to the default: the entry for it goes, and what the page does not manage stays.
        assert (await put(c, {"qbittorrent": {"address": "mask"}})).status_code == 200
        assert (await _save_logging(c, "192.0.2.22")).status_code == 200
    assert saved(site) == _UNMANAGED


# --- what the file holds that the page cannot manage --------------------------------------------


async def test_entries_the_page_does_not_manage_are_listed_and_kept(site: Site) -> None:
    write(
        site,
        {
            "masking": {
                "services": {
                    "nosuch": {"address": "show"},
                    UNMOVED: {"address": "show"},
                    "kuma": {"file_path": "show", "tattoo": "show", "address": "show"},
                    "qbittorrent": {"credential": "show", "tattoo": "mask"},
                },
                "extra": 1,
            }
        },
    )
    async with site.client() as c:
        body = await view(c)
        codes = sorted((p["code"], p["fate"]) for p in body["problems"])
        assert codes == sorted(
            [
                ("unknown", "kept"),  # a key beside services
                ("unknown", "kept"),  # a service
                ("not_moved", "kept"),
                ("not_had", "kept"),
                ("unknown", "kept"),  # a kind in kuma
                ("credential", "removed"),
                ("unknown", "kept"),  # a kind in qbittorrent
            ]
        )
        # The credential entry never counts as a setting.
        assert "credential" not in states(body, "qbittorrent")
        await put(c, {"qbittorrent": {"address": "show"}})
    kept = saved(site)
    assert kept["extra"] == 1
    assert kept["services"]["nosuch"] == {"address": "show"}
    assert kept["services"][UNMOVED] == {"address": "show"}
    assert kept["services"]["kuma"] == {"file_path": "show", "tattoo": "show", "address": "show"}
    # The credential entry goes, and the unknown kind beside it stays.
    assert kept["services"]["qbittorrent"] == {"tattoo": "mask", "address": "show"}


async def test_an_entry_that_cannot_be_read_is_shown_and_counts_as_masked(site: Site) -> None:
    write(site, {"masking": {"services": {"qbittorrent": {"address": "sho", "email": True}}}})
    async with site.client() as c:
        body = await view(c)
        assert states(body, "qbittorrent")["address"] == "mask"
        assert states(body, "qbittorrent")["email"] == "mask"
        texts = sorted(p["text"] for p in body["problems"])
        assert any('"sho"' in t and "addresses" in t.lower() for t in texts)
        assert any("YAML reads yes and true" in t for t in texts)
        assert {p["fate"] for p in body["problems"]} == {"replaced"}
        # Saving writes what the page showed, and the entries are replaced, not kept.
        await put(c, {"qbittorrent": {"address": "mask"}})
        assert (await view(c))["problems"] == []
    assert saved(site) is None


@pytest.mark.parametrize("section", ["services", ["a"], {"services": ["a"]}, 5])
async def test_a_section_that_cannot_be_read_is_shown_as_masking_everything(
    site: Site, section: Any
) -> None:
    write(site, {"masking": section})
    async with site.client() as c:
        body = await view(c)
        assert [p["code"] for p in body["problems"]] == ["section"]
        assert body["problems"][0]["fate"] == "replaced"
        # Descriptive kinds are masked too, as the masker will treat it.
        assert states(body, "qbittorrent")["tracker_name"] == "mask"
        assert states(body, "qbittorrent")["address"] == "mask"
        before = (site.data_dir / CONFIG_FILE).read_bytes()
        # Nothing was written by looking.
        assert (site.data_dir / CONFIG_FILE).read_bytes() == before
        response = await put(c, {"qbittorrent": {"tracker_name": "show", "address": "mask"}})
    assert response.status_code == 200
    assert saved(site) is None


@pytest.mark.parametrize(
    "typed", ["correcthorsebattery", "hunter2", "apikey=fake-api-key-SECRET-0001 xx", "x" * 300]
)
async def test_a_password_typed_where_a_setting_belongs_is_not_echoed(
    site: Site, typed: str
) -> None:
    write(site, {"masking": {"services": {"qbittorrent": {"address": typed}}}})
    async with site.client() as c:
        body = await view(c)
    [problem] = body["problems"]
    assert typed not in problem["text"]
    assert "a value, which is neither show nor mask" in problem["text"]


async def test_only_a_slip_of_show_or_mask_and_plain_names_are_echoed(site: Site) -> None:
    write(
        site,
        {
            "masking": {
                "services": {
                    "qbittorrent": {"address": "maks", "pass word 123!": "show"},
                    "correct horse battery staple, with a secret": {"address": "show"},
                }
            }
        },
    )
    async with site.client() as c:
        body = await view(c)
    text = " ".join(p["text"] for p in body["problems"])
    assert '"maks"' in text
    assert "horse" not in text
    assert "pass word" not in text
    assert "a name that is not a plain word" in text


async def test_a_file_that_cannot_be_used_is_said_so(site: Site) -> None:
    (site.data_dir / CONFIG_FILE).write_text("server: [", encoding="utf-8")
    async with site.client() as c:
        body = await view(c)
        response = await c.put(URL, json={"revision": "x", "services": {}})
    assert body["revision"] is None
    assert "config.yaml" in body["error"]
    assert response.status_code == 409


# --- properties ---------------------------------------------------------------------------------


def test_no_section_the_page_reads_shows_a_credential() -> None:
    rnd = random.Random(333)  # noqa: S311 - a repeatable test table, not a secret
    atoms: list[Any] = [
        "show", "mask", "sho", "", None, True, 1, [], {}, ["show"], "credential", "address",
        "services", "qbittorrent", "kuma", "nosuch", UNMOVED,
    ]  # fmt: skip

    def make(depth: int) -> Any:
        if depth == 0 or rnd.random() < 0.3:
            return rnd.choice(atoms)
        return {rnd.choice(atoms[10:]): make(depth - 1) for _ in range(rnd.randint(0, 4))}

    for _ in range(2000):
        section = make(4)
        problems = page._section_problems(section, CAPS)
        assert all(p["fate"] in ("kept", "replaced", "removed") for p in problems)
        # Whatever it holds, the policy never shows a credential.
        for kinds in resolve(section, CAPS).policy.shown.values():
            assert LOCKED.isdisjoint(kinds)


# --- the log of changes -------------------------------------------------------------------------


async def test_the_changes_read_in_plain_words_newest_first(site: Site) -> None:
    log = MaskingLog(site.db, CAPS, clock=lambda: 1000.0)
    async with site.client() as c:
        await put(c, {"qbittorrent": {"address": "show"}})
        edited = MaskPolicy(
            {
                **defaults(CAPS),
                "qbittorrent": defaults(CAPS)["qbittorrent"] | {ValueKind.ADDRESS},
                "kuma": frozenset({ValueKind.EMAIL}),
            }
        )
        log.record(edited, source="file")
        body = (await c.get(URL + "/changes")).json()
    first, second, *rest = body["changes"]
    assert rest == []
    assert (first["service_title"], first["kind_title"], first["from"], first["to"]) == (
        "Uptime Kuma",
        "Email addresses",
        "masked",
        "shown",
    )
    assert first["by"] == "someone editing config.yaml (MCParr cannot tell who)"
    assert second["by"] == "admin, in the web interface"
    assert second["notes"] == []


async def test_a_note_is_in_plain_words(site: Site) -> None:
    log = MaskingLog(site.db, CAPS)
    log.record(
        MaskPolicy({**defaults(CAPS), "qbittorrent": frozenset({ValueKind.USER_NAME})}),
        reports=(Report(Problem.BAD_VALUE, 1, ("qbittorrent",), (ValueKind.TRACKER_NAME,)),),
        startup=True,
    )
    async with site.client() as c:
        body = (await c.get(URL + "/changes")).json()
    notes = {n for ch in body["changes"] for n in ch["notes"]}
    assert notes <= set(page.NOTES.values())
    assert NOTE_MEANINGS["first"] in notes
    assert all("V5" not in n and "startup" not in n for n in notes)


async def test_two_unknown_notes_are_one_line(site: Site) -> None:
    row = MaskingChange(1.0, "qbittorrent", "address", "mask", "show", "file", None, "Z1,Z2")
    site.db.update_masking(lambda _old: MaskingUpdate({}, [row]))
    async with site.client() as c:
        body = (await c.get(URL + "/changes")).json()
    assert body["changes"][0]["notes"] == ["A note from a newer release of MCParr."]


def test_no_note_uses_words_a_newcomer_cannot_read() -> None:
    text = " ".join(NOTE_MEANINGS.values()).lower()
    for jargon in ("shared masker", "strict side", "shows nothing", "falls to", "fell to"):
        assert jargon not in text
    # A note that is a problem says what to do about it.
    for code in ("V1", "V5", "V9"):
        assert "config.yaml" in NOTE_MEANINGS[code]
    # Only a service that follows these settings is masked whole, so a note must not say more.
    assert "every kind of value on this page" in NOTE_MEANINGS["V1"]
    assert "any service" not in NOTE_MEANINGS["V1"]
    assert "every value" not in NOTE_MEANINGS["V9"]
    # The startup note covers a save that was cut short as well as a hand edit.
    assert "middle of a save" in NOTE_MEANINGS["startup"]


async def test_the_changes_are_limited(site: Site) -> None:
    async with site.client() as c:
        for param, bad in (("limit", "0"), ("limit", "201"), ("limit", "x"), ("before", "0")):
            assert (await c.get(URL + "/changes", params={param: bad})).status_code == 400
        ok = await c.get(URL + "/changes", params={"limit": "5"})
    assert ok.status_code == 200
    assert ok.json()["total"] == 0
    assert ok.json()["next_before"] is None


async def test_the_changes_are_paged_by_row_to_the_oldest(site: Site) -> None:
    async with site.client() as c:
        for turn in range(25):
            await put(c, {"qbittorrent": {"address": "show" if turn % 2 == 0 else "mask"}})
        seen: list[float] = []
        before: str | None = None
        pages = 0
        while True:
            params = {"limit": "10"} | ({"before": before} if before else {})
            body = (await c.get(URL + "/changes", params=params)).json()
            assert body["total"] == 25
            seen += [ch["time"] for ch in body["changes"]]
            pages += 1
            if body["next_before"] is None or pages > 5:
                break
            before = str(body["next_before"])
    assert (pages, len(seen)) == (3, 25)
    assert seen == sorted(seen, reverse=True)


def test_the_page_takes_the_words_of_each_note_from_the_log() -> None:
    assert page.NOTES is NOTE_MEANINGS


# --- a save while other processes reload --------------------------------------------------------


async def test_a_save_is_one_row_per_kind_and_none_by_the_file_while_processes_reload(
    site: Site,
) -> None:
    """50 saves, widening and narrowing, while two threads each reload as a server and a
    ``--stdio`` process do: each makes one row per kind that changed, all by ``web``."""
    config = site.data_dir / CONFIG_FILE
    stop = threading.Event()
    failures: list[BaseException] = []

    def unchanged_since(seen: Fingerprint) -> Callable[[], bool]:
        return lambda: fingerprint(config) == seen

    def reload_loop() -> None:
        db = Database(site.data_dir / "mcparr.db")
        log = MaskingLog(db, CAPS)
        try:
            while not stop.is_set():
                seen = fingerprint(config)
                runtime = load_runtime(
                    site.data_dir,
                    kinds={k: v.schema for k, v in KINDS.items()},
                    tools=frozenset(),
                    env={},
                    masking=CAPS,
                )
                log.record(
                    runtime.policy,
                    reports=runtime.masking_reports,
                    current=unchanged_since(seen),
                )
        except BaseException as error:  # noqa: BLE001 - reported to the test below
            failures.append(error)

    threads = [threading.Thread(target=reload_loop) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        async with site.client() as c:
            for turn in range(50):
                state = "show" if turn % 2 == 0 else "mask"
                response = await put(c, {"qbittorrent": {"address": state, "email": state}})
                assert response.status_code == 200
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    assert failures == []
    logged = site.db.masking_changes(500)
    assert len(logged) == 100
    assert {c.source for c in logged} == {"web"}
    assert {c.actor for c in logged} == {"admin"}


# --- a save that fails, and a hand edit that was not reloaded yet --------------------------------


def logged_policy(site: Site) -> str:
    with site.db._connect() as conn:
        row = conn.execute("SELECT policy FROM masking_snapshot").fetchone()
    return str(row[0]) if row else ""


async def test_a_failing_insert_leaves_the_file_and_the_log_as_they_were(site: Site) -> None:
    before = (site.data_dir / CONFIG_FILE).read_bytes()
    with site.db._connect() as conn:
        conn.execute("DROP TRIGGER masking_changes_no_delete")
        conn.execute("DROP TABLE masking_changes")
    async with site.client() as c:
        response = await put(c, {"qbittorrent": {"address": "show"}})
    assert response.status_code == 503
    assert (site.data_dir / CONFIG_FILE).read_bytes() == before
    assert logged_policy(site) == ""


async def test_a_failing_write_leaves_the_file_and_the_log_as_they_were(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = (site.data_dir / CONFIG_FILE).read_bytes()

    def broken(*_: Any, **__: Any) -> bytes:
        raise OSError("disk full")

    monkeypatch.setattr(inst, "write_config", broken)
    async with site.client() as c:
        response = await put(c, {"qbittorrent": {"address": "show"}})
    assert response.status_code == 500
    assert (site.data_dir / CONFIG_FILE).read_bytes() == before
    assert rows(site) == []
    assert logged_policy(site) == ""


async def test_a_failing_commit_puts_the_old_file_back_and_logs_nothing(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(site, {"server": {"http_transport": {"enabled": True}}})
    before = (site.data_dir / CONFIG_FILE).read_bytes()
    original = Database._connect
    real_write = inst.write_config
    written: list[bool] = []

    def write_and_note(*args: Any, **kwargs: Any) -> bytes:
        raw = real_write(*args, **kwargs)
        written.append(True)
        return raw

    @contextlib.contextmanager
    def failing_commit(self: Database) -> Iterator[sqlite3.Connection]:
        manager = original(self)
        conn = manager.__enter__()
        try:
            yield conn
        except BaseException:
            manager.__exit__(*sys.exc_info())
            raise
        if not written:  # a transaction that did not write the file commits as usual
            manager.__exit__(None, None, None)
            return
        error = DatabaseError("the commit failed")
        with contextlib.suppress(DatabaseError):
            manager.__exit__(DatabaseError, error, None)  # rolls back, as a failed commit does
        raise error

    async with site.client() as c:
        seen = await view(c)
        monkeypatch.setattr(inst, "write_config", write_and_note)
        monkeypatch.setattr(inst, "write_config", write_and_note)
        monkeypatch.setattr(Database, "_connect", failing_commit)
        response = await c.put(
            URL,
            json={"revision": seen["revision"], "services": {"qbittorrent": {"address": "show"}}},
        )
        monkeypatch.undo()
    assert response.status_code == 503
    assert (site.data_dir / CONFIG_FILE).read_bytes() == before
    assert rows(site) == []


def test_a_process_that_dies_between_the_write_and_the_commit_is_logged_at_the_next_start(
    tmp_path: Path,
) -> None:
    """The one case the file and the log cannot be kept together: the file is changed and the log
    is not. The next start finds the difference and logs it as a change of the file, found at
    start."""
    (tmp_path / CONFIG_FILE).write_text("", encoding="utf-8")
    script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from mcparr.db import Database\n"
        "from mcparr.kinds import KINDS\n"
        "from mcparr.masking_audit import MaskingLog\n"
        "from mcparr.masking_policy import MaskPolicy, ValueKind, capabilities, defaults\n"
        "caps = capabilities(KINDS)\n"
        "base = defaults(caps)\n"
        "new = MaskPolicy({**base, 'qbittorrent': base['qbittorrent'] | {ValueKind.ADDRESS}})\n"
        "def write():\n"
        "    Path(sys.argv[1], 'config.yaml').write_text('masking: changed')\n"
        "    os._exit(9)\n"
        "MaskingLog(Database(Path(sys.argv[1], 'mcparr.db')), caps).record(\n"
        "    new, source='web', actor='admin', apply=write)\n"
    )
    done = subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=False)
    assert done.returncode == 9
    db = Database(tmp_path / "mcparr.db")
    assert (tmp_path / CONFIG_FILE).read_text() == "masking: changed"
    assert db.masking_changes() == []
    base = defaults(CAPS)
    seen = MaskPolicy({**base, "qbittorrent": base["qbittorrent"] | {ValueKind.ADDRESS}})
    MaskingLog(db, CAPS).record(seen, startup=True)
    [row] = db.masking_changes()
    assert (row.service, row.kind, row.source, row.actor) == (
        "qbittorrent",
        "address",
        "file",
        None,
    )
    assert "startup" in (row.note or "")


async def test_a_hand_edit_not_yet_reloaded_is_logged_as_the_file_and_the_save_as_the_web(
    site: Site,
) -> None:
    async with site.client() as c:
        await put(c, {"qbittorrent": {"tracker_name": "mask"}})  # the log now has a snapshot
        write(
            site,
            {
                "masking": {
                    "services": {
                        "qbittorrent": {"tracker_name": "mask"},
                        "kuma": {"email": "show"},
                    }
                }
            },
        )  # no reload yet
        saved_now = await put(c, {"qbittorrent": {"address": "show"}})
    assert saved_now.status_code == 200
    assert rows(site)[1:] == [
        ("kuma", "email", "mask", "show", "file", None),
        ("qbittorrent", "address", "mask", "show", "web", "admin"),
    ]
    assert saved(site)["services"]["kuma"] == {"email": "show"}


def test_putting_the_old_file_back_leaves_a_file_edited_since(tmp_path: Path) -> None:
    path = tmp_path / CONFIG_FILE
    path.write_bytes(b"written")
    inst.restore_config(tmp_path, b"old", b"written")
    assert path.read_bytes() == b"old"
    path.write_bytes(b"edited by hand")
    inst.restore_config(tmp_path, b"old", b"written")
    assert path.read_bytes() == b"edited by hand"


# --- applied when the save returns (#408) -------------------------------------------------------


async def test_a_save_asks_the_reloader_to_apply_it_and_says_so(site: Site) -> None:
    asked: list[float] = []

    async def apply(seconds: float) -> bool:
        asked.append(seconds)
        return True

    site.state.apply = apply
    async with site.client() as c:
        saved = await put(c, {"qbittorrent": {"address": "show"}})
    assert saved.status_code == 200
    assert saved.json()["applied"] is True
    assert len(asked) == 1
    assert 0 < asked[0] <= 60
    assert rows(site) == [("qbittorrent", "address", "mask", "show", "web", "admin")]


@pytest.mark.parametrize("failure", ["false", "timeout", "error"])
async def test_a_save_that_cannot_be_applied_is_saved_and_says_it_is_not_applied(
    site: Site, failure: str
) -> None:
    async def apply(seconds: float) -> bool:
        if failure == "timeout":
            raise TimeoutError
        if failure == "error":
            raise OSError("disk")
        return False

    site.state.apply = apply
    async with site.client() as c:
        saved = await put(c, {"qbittorrent": {"address": "show"}})
        assert saved.status_code == 200
        assert saved.json()["applied"] is False
        assert states(saved.json(), "qbittorrent")["address"] == "show"
        again = await view(c)
    assert states(again, "qbittorrent")["address"] == "show"  # the file holds it
    assert rows(site) == [("qbittorrent", "address", "mask", "show", "web", "admin")]


async def test_without_a_reloader_the_answer_has_no_applied_field(site: Site) -> None:
    async with site.client() as c:
        saved = await put(c, {"qbittorrent": {"address": "show"}})
    assert "applied" not in saved.json()
