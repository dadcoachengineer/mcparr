"""The routes of the Journal page: its entries, its state, the full check and what the owner can
do about it."""

from __future__ import annotations

import dataclasses
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_service import ARR

from mcparr.health import Severity
from mcparr.web import masking
from mcparr.writes.journal import HEAD_FILE, HEALTH_PRUNE, KEY_FILE, Entry, new_attempt
from writes.action_fixtures import action, register
from writes.journal_rig import ENTRY, Clock, Rig, hand_edit
from writes.web_rig import Site

pytestmark = pytest.mark.anyio

URL = "/api/v1/journal"


async def get(site: Site, query: str = "") -> dict[str, Any]:
    async with site.client() as c:
        answer = await c.get(f"{URL}{query}")
        assert answer.status_code == 200, answer.text
        found: dict[str, Any] = answer.json()
        return found


async def post(site: Site, path: str, body: object) -> tuple[int, Any]:
    async with site.client() as c:
        answer = await c.post(f"{URL}/{path}", json=body)
        return answer.status_code, answer.json()


def events(entry: dict[str, Any]) -> list[str]:
    return [step["event"] for step in entry["steps"]]


async def test_a_default_install_shows_an_empty_journal_and_makes_none(tmp_path: Path) -> None:
    site = Site(tmp_path, lease=False)
    answer = await get(site)
    assert (answer["entries"], answer["state"], answer["prune_held"]) == ([], None, None)
    assert answer["to_look_at"] is False
    status, checked = await post(site, "verify", {})
    assert (status, checked) == (200, {"rows": 0, "removed": 0, "problem": None, "bad_row": None})
    assert not {KEY_FILE, HEAD_FILE} & site.files()
    assert not [m for m in site.health.messages() if m.key.startswith("writes:")]


async def test_each_change_is_one_entry_newest_first_with_its_steps(tmp_path: Path) -> None:
    site = Site(tmp_path, lease=False)
    rig = site.rig()
    first = rig.send(settle="applied")
    rig.journal.record("refused", Entry(tool="fake_set", detail="limit"))
    last = rig.send(settle="failed")
    found = (await get(site))["entries"]
    assert [e["attempt"] for e in found][::2] == [last, first]
    assert [events(e) for e in found] == [
        ["sending", "settled"],
        ["refused"],
        ["sending", "settled"],
    ]
    step = found[2]["steps"][0]
    assert (step["tool"], step["instance"], step["target"], step["plan"]) == (
        "fake_set",
        "main",
        "A Made Up Show (id 1)",
        "monitored: no to yes",
    )
    assert found[2]["steps"][1]["outcome"] == "applied"


async def test_no_digest_of_the_chain_or_of_a_change_is_given_out(tmp_path: Path) -> None:
    site = Site(tmp_path, lease=False)
    site.rig().send(settle="applied")
    text = json.dumps(await get(site))
    for row in site.rows():
        for column in ("mac", "prev", "fingerprint", "process"):
            assert str(row[column]) not in text


async def test_entries_are_paged_and_filtered(tmp_path: Path) -> None:
    site = Site(tmp_path, lease=False)
    rig = site.rig()
    sent = [rig.send(settle="applied") for _ in range(3)]
    rig.journal.record("refused", Entry(tool="fake_set"))
    one = await get(site, "?limit=2")
    two = await get(site, f"?limit=2&before={one['next_before']}")
    assert [e["attempt"] for e in [*one["entries"], *two["entries"]]][1:] == sent[::-1]
    assert two["next_before"] is None
    only = (await get(site, "?event=refused"))["entries"]
    assert [events(e) for e in only] == [["refused"]]
    assert (await get(site))["events"] == ["sending", "settled", "refused"]


@pytest.mark.parametrize(
    "query",
    [
        "?event=drop",
        "?attention=yes",
        "?before=0",
        "?before=x",
        "?limit=201",
        # Longer than int() itself reads.
        f"?before={'9' * 5000}",
    ],
)
async def test_a_query_the_page_does_not_make_is_refused(tmp_path: Path, query: str) -> None:
    async with Site(tmp_path).client() as c:
        assert (await c.get(f"{URL}{query}")).status_code == 400


async def test_an_unknown_outcome_needs_a_look_until_it_is_reviewed(tmp_path: Path) -> None:
    site = Site(tmp_path, lease=False)
    rig = site.rig()
    rig.send(settle="applied")
    unknown = rig.send(settle="unknown")
    answer = await get(site, "?attention=1")
    assert answer["to_look_at"] is True
    assert [(e["attempt"], e["needs_look"]) for e in answer["entries"]] == [(unknown, True)]
    assert (await post(site, "review", {"attempt": unknown}))[0] == 200
    answer = await get(site, "?attention=1")
    assert (answer["entries"], answer["to_look_at"]) == ([], False)
    assert not [m for m in site.health.messages() if m.key == "writes:unknown"]
    for attempt in (unknown, new_attempt()):
        status, refused = await post(site, "review", {"attempt": attempt})
        assert status == 409
        assert "no longer needs a look" in refused["error"]
    assert (await post(site, "review", {"attempt": 1}))[0] == 400


async def test_the_full_check_names_a_broken_row_and_there_is_no_button_for_it(
    tmp_path: Path,
) -> None:
    site = Site(tmp_path, lease=False)
    rig = site.rig()
    rig.send(settle="applied")
    rig.send(settle="applied")
    assert (await post(site, "verify", {}))[1] == {
        "rows": 4,
        "removed": 0,
        "problem": None,
        "bad_row": None,
    }
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET target = 'another' WHERE id = 2")
    status, found = await post(site, "verify", {})
    assert (status, found["problem"], found["bad_row"]) == (200, "broken", 2)
    assert (await get(site))["state"] == {"kind": "broken"}
    assert (await post(site, "restored", {"revision": ""}))[0] == 409


def _lost_key(site: Site) -> None:
    (site.data_dir / KEY_FILE).unlink()


def _future_row(site: Site) -> None:
    rig = Rig(site.data_dir, name="server-b", wall=Clock(time.time() + 3600))
    rig.journal.record("refused", Entry(tool="fake_set"))


@pytest.mark.parametrize(("damage", "kind"), [(_lost_key, "no_key"), (_future_row, "clock")])
async def test_damage_with_no_way_out_is_named(
    tmp_path: Path, damage: Callable[[Site], None], kind: str
) -> None:
    site = Site(tmp_path, lease=False)
    site.rig().send(settle="applied")
    damage(site)
    assert (await get(site))["state"] == {"kind": kind}
    assert (await post(site, "verify", {}))[1]["problem"] == kind


@pytest.mark.parametrize("ships", [False, True], ids=["no-action", "as-shipped"])
async def test_a_restored_backup_is_acknowledged_only_as_the_page_showed_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ships: bool
) -> None:
    # No writes section, with an action shipped or none: a restored database is still explained
    # and accepted.
    if not ships:
        register(monkeypatch)
    site = Site(tmp_path, lease=False)
    assert "writes" not in site.config()
    assert bool(site.state.actions) is ships
    rig = site.rig()
    rig.send(settle="applied")
    saved = rig.journal.rows()
    rig.send(settle="applied")
    # The database as a backup made after the first change would hold it.
    with hand_edit(tmp_path) as conn:
        conn.execute("DELETE FROM journal WHERE id > ?", (saved[-1]["id"],))
    state = (await get(site))["state"]
    assert state["kind"] == "restored"
    status, refused = await post(site, "restored", {"revision": "0" * 64})
    assert status == 409
    assert "changed since this page loaded" in refused["error"]
    assert (await get(site))["state"] == state
    assert (await post(site, "restored", {"revision": state["revision"]}))[0] == 200
    answer = await get(site)
    assert answer["state"] is None
    assert answer["entries"][0]["steps"][0]["event"] == "restore_ack"
    assert answer["entries"][0]["steps"][0]["client"] == "admin"
    assert (await post(site, "restored", {"revision": state["revision"]}))[0] == 409


async def test_old_rows_are_removed_only_where_the_journal_held_the_removal_back(
    tmp_path: Path,
) -> None:
    site = Site(tmp_path, lease=False)
    old = Rig(tmp_path, wall=Clock(time.time() - 100 * 86_400))
    assert old.lease.acquire()
    old.send(settle="applied")
    status, refused = await post(site, "remove-old", {})
    assert status == 409
    assert "no removal waits" in refused["error"]
    assert len(site.rows()) == 2
    site.health.set(HEALTH_PRUNE, Severity.WARNING, "held")
    assert (await get(site))["prune_held"] == "held"
    status, done = await post(site, "remove-old", {})
    assert (status, done) == (200, {"removed": 2})
    assert [row["event"] for row in site.rows()] == ["prune"]
    assert (await get(site))["prune_held"] is None


async def test_a_row_with_the_entry_of_a_hand_edit_is_still_shown(tmp_path: Path) -> None:
    site = Site(tmp_path, lease=False)
    site.rig().send(ENTRY, settle="applied")
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET target = x'ff00', latency_ms = 'x' WHERE id = 1")
    found = (await get(site))["entries"][0]["steps"][0]
    assert found["target"] is None


async def test_a_step_of_an_action_of_this_build_has_its_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch, action())
    site = Site(tmp_path, lease=False)
    rig = site.rig()
    for tool in ("fakearr_set_flag", "fakearr_gone"):
        rig.journal.record("refused", dataclasses.replace(ENTRY, tool=tool))
    found = (await get(site))["entries"]
    assert [(e["steps"][0]["tool"], e["steps"][0]["title"]) for e in found] == [
        ("fakearr_gone", None),
        ("fakearr_set_flag", "Set a flag"),
    ]


async def test_the_page_gets_each_changes_title_and_each_instances_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The made-up kind's app name reads like its kind: one that does not shows which is sent.
    monkeypatch.setattr(masking, "title_of", str.upper)
    arr = {**ARR, "name": ARR["kind"]}
    named = {**ARR, "name": "second", "friendly_name": "Films in 4K"}
    plain = {**ARR, "name": "third"}
    # Each its own copy: yaml writes a value shared between two as an alias, which is refused.
    instances = json.loads(json.dumps([arr, named, plain]))
    site = Site(tmp_path, lease=False, instances=instances)
    answer = await get(site)
    actions = site.state.actions
    assert actions
    assert answer["actions"] == {
        name: {
            "title": one.title,
            "app": one.service.upper(),
            "class": one.cls.value,
            "at_once": one.at_once,
        }
        for name, one in actions.items()
    }
    assert answer["names"] == {
        ARR["kind"]: str(ARR["kind"]).upper(),
        "second": "Films in 4K",
        "third": "third",
    }
