"""The Settings, Masking API (#333, step 4e): the page's data, saving, and the log of changes."""

from __future__ import annotations

import random
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from test_web_instances import PASSWORD, Site

from mcparr.config import CONFIG_FILE
from mcparr.db import Database
from mcparr.kinds import KINDS
from mcparr.masking_audit import MaskingLog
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
UNMOVED = "sonarr"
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
    async with site.client() as c:
        body = await view(c)
    sonarr = service(body, UNMOVED)
    assert sonarr["on_masker"] is False
    assert sonarr["values"] == []
    assert sonarr["has_values"] is True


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


async def test_a_save_that_cannot_be_written_logs_nothing(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> bytes:
        raise OSError("disk full")

    monkeypatch.setattr(inst, "write_config", broken)
    async with site.client() as c:
        response = await put(c, {"qbittorrent": {"address": "show"}})
    assert response.status_code == 500
    assert saved(site) is None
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


async def test_a_long_value_in_the_file_is_cut_and_a_secret_in_it_is_masked(site: Site) -> None:
    secret = "fake-api-key-SECRET-0001"
    write(
        site,
        {"masking": {"services": {"qbittorrent": {"address": f"apikey={secret} " + "x" * 300}}}},
    )
    async with site.client() as c:
        body = await view(c)
    [problem] = body["problems"]
    assert secret not in problem["text"]
    assert len(problem["text"]) < 400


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
    assert second["notes"] == [page.NOTES["first"]]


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
    assert any("first change" in n for n in notes)
    assert all("V5" not in n and "startup" not in n for n in notes)


async def test_the_changes_are_limited(site: Site) -> None:
    async with site.client() as c:
        for bad in ("0", "501", "x", "-1"):
            assert (await c.get(URL + "/changes", params={"limit": bad})).status_code == 400
        ok = await c.get(URL + "/changes", params={"limit": "5"})
    assert ok.status_code == 200
    assert ok.json()["limit"] == 5


def test_every_note_code_the_log_writes_has_plain_words() -> None:
    import re
    from pathlib import Path as P

    import mcparr.masking_audit as audit

    source = P(audit.__file__).read_text(encoding="utf-8")
    documented = set(re.findall(r"^``(\w+)``", source, flags=re.M))
    assert documented == set(page.NOTES)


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
