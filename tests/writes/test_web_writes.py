"""The functions the web page of the change settings calls, and that another page's save keeps
the section as it is."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS
from test_service import ARR, FAKE_KEY, Setup, make_setup

from mcparr.cli import tool_names
from mcparr.credentials import open_credential_file
from mcparr.service import McpService
from mcparr.web import instances as inst
from mcparr.web.writes import plan_writes, save_writes, writes_view
from mcparr.writes.changes import ChangeLog
from mcparr.writes.classes import ActionClass
from mcparr.writes.journal import HEAD_FILE, Journal
from writes.action_fixtures import action

LOCAL = action()
DROP = action(name="fakearr_drop_item", cls=ActionClass.DESTRUCTIVE)
ACTIONS = {a.name: a for a in (LOCAL, DROP)}
SECTION: dict[str, Any] = {
    "enabled": True,
    "instances": {"main": {"local": True, "actions": {LOCAL.name: True}}},
}


def workspace(setup: Setup) -> inst.Workspace:
    raw = inst.read_config_bytes(setup.data_dir)
    return inst.Workspace(
        raw=raw,
        config=inst.parse_bytes(raw, FAKE_SERVICE_KINDS, tool_names(FAKE_SERVICE_KINDS)),
        credentials=open_credential_file(setup.data_dir, create=False),
        kinds=FAKE_SERVICE_KINDS,
        tools=tool_names(FAKE_SERVICE_KINDS),
        env={"ARR_KEY": FAKE_KEY},
        db=setup.db,
        data_dir=setup.data_dir,
    )


def made(tmp_path: Path, **config: Any) -> tuple[Setup, ChangeLog]:
    setup = make_setup(tmp_path, {"instances": [ARR], **config})
    service = McpService(
        runtime=setup.service.runtime,
        kinds=FAKE_SERVICE_KINDS,
        db=setup.db,
        health=setup.health,
        writes_enabled=True,
    )
    assert service.change_log is not None
    return setup, service.change_log


def save(setup: Setup, log: ChangeLog, data: object) -> bool:
    ws = workspace(setup)
    config = plan_writes(ws, data, ACTIONS)
    return save_writes(ws, config, ACTIONS, log, actor="admin", address="192.0.2.7")


def written(tmp_path: Path) -> Any:
    return yaml.safe_load((tmp_path / "config.yaml").read_text())


def plans(setup: Setup) -> list[tuple[object, object, object]]:
    return [(r["detail"], r["client"], r["plan"]) for r in Journal(setup.db).rows()]


def test_the_view_of_no_section(tmp_path: Path) -> None:
    setup, log = made(tmp_path)
    view = writes_view(workspace(setup), ACTIONS, log)
    assert view["section"] is None
    assert view["in_force"] == {}
    assert view["recorded"] is True
    assert [(a["name"], a["confirmer"], a["instances"]) for a in view["actions"]] == [
        (LOCAL.name, "model", []),
        (DROP.name, "person", []),
    ]
    assert view["revision"] == workspace(setup).revision


def test_a_save_is_written_and_recorded_with_who(tmp_path: Path) -> None:
    setup, log = made(tmp_path)
    assert save(setup, log, SECTION)
    assert written(tmp_path)["writes"] == SECTION
    ((detail, client, plan),) = plans(setup)
    assert (detail, client) == ("source: web", "admin")
    assert "writes.enabled: not set -> on" in str(plan)
    assert Journal(setup.db).rows()[0]["address"] == "192.0.2.7"
    view = writes_view(workspace(setup), ACTIONS, log)
    assert view["recorded"] is True
    assert view["actions"][0]["instances"] == ["main"]
    assert "writes.enabled" in view["in_force"]
    assert not [key for key in view["in_force"] if "instance_is" in key]
    # The reload that follows finds it recorded.
    assert log.record(setup.load().writes)
    assert len(plans(setup)) == 1


def test_a_hand_edit_no_reload_has_seen_is_recorded_as_the_files(tmp_path: Path) -> None:
    setup, log = made(tmp_path, writes={"tags": {"protected": ["by-hand"]}})
    ws = workspace(setup)
    data = {"tags": {"protected": ["by-hand"]}, "enabled": True}
    save_writes(ws, plan_writes(ws, data, ACTIONS), ACTIONS, log, actor="admin")
    assert [(d, c) for d, c, _ in plans(setup)] == [
        ("source: file", None),
        ("source: web", "admin"),
    ]
    assert "by-hand" not in str(plans(setup)[1][2])


def test_an_empty_section_removes_it(tmp_path: Path) -> None:
    setup, log = made(tmp_path)
    save(setup, log, SECTION)
    save(setup, log, {})
    assert "writes" not in written(tmp_path)
    assert "writes.enabled: on -> not set" in str(plans(setup)[-1][2])


def test_a_typo_is_kept_as_written_and_named(tmp_path: Path) -> None:
    setup, log = made(tmp_path)
    assert save(setup, log, {**SECTION, "confirmer": {}})
    view = writes_view(workspace(setup), ACTIONS, log)
    assert view["section"]["confirmer"] == {}
    assert view["problems"]
    assert view["actions"][0]["instances"] == []


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        "on",
        {"confirmers": {DROP.name: "model"}},
        {"tags": {"allowed": ["x" * 1_100_000]}},
        {"tags": 10**5000},
    ],
)
def test_a_save_that_is_refused_writes_nothing(tmp_path: Path, data: object) -> None:
    setup, log = made(tmp_path)
    before = (tmp_path / "config.yaml").read_bytes()
    with pytest.raises(inst.InstanceError) as refused:
        save(setup, log, data)
    assert refused.value.status == 400
    assert (tmp_path / "config.yaml").read_bytes() == before
    assert plans(setup) == []


def test_a_section_nested_too_deep_to_read_is_refused(tmp_path: Path) -> None:
    setup, log = made(tmp_path)
    deep: object = "x"
    for _ in range(40):
        deep = [deep]
    with pytest.raises(inst.InstanceError, match="cannot be written"):
        save(setup, log, {"tags": deep})


def test_a_stale_page_is_refused_and_records_nothing_it_read(tmp_path: Path) -> None:
    setup, log = made(tmp_path, writes={"enabled": True})
    ws = workspace(setup)
    config = plan_writes(ws, SECTION, ACTIONS)
    setup.write({"instances": [ARR], "tools": {"default": "disabled"}})
    with pytest.raises(inst.InstanceError) as refused:
        save_writes(ws, config, ACTIONS, log, actor="admin")
    assert refused.value.status == 409
    assert "writes" not in written(tmp_path)
    assert plans(setup) == []


def test_a_write_that_fails_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, log = made(tmp_path)

    def full(*args: object) -> None:
        raise OSError("full")

    monkeypatch.setattr(inst, "write_atomic", full)
    with pytest.raises(inst.InstanceError) as refused:
        save(setup, log, SECTION)
    assert refused.value.status == 500
    assert plans(setup) == []
    assert setup.db.writes_snapshot() is None


def test_with_the_journal_locked_a_save_is_written_and_nothing_is_on(tmp_path: Path) -> None:
    setup, log = made(tmp_path)
    save(setup, log, {"enabled": True})
    (tmp_path / HEAD_FILE).unlink()
    assert not save(setup, log, SECTION)
    assert written(tmp_path)["writes"] == SECTION
    runtime = setup.load()
    assert not log.holds(runtime.writes)
    assert writes_view(workspace(setup), ACTIONS, log)["recorded"] is False
    # The reload of the server leaves who saved it as it was.
    assert not log.record(runtime.writes)
    Journal(setup.db).acknowledge_restore("admin")
    assert log.retry()
    assert plans(setup)[-1][:2] == ("source: web", "admin")


def test_a_save_of_another_page_keeps_the_section(tmp_path: Path) -> None:
    section = {**SECTION, "journal_retention_days": "forever", "tags": {"allowed": []}}
    setup, _ = made(tmp_path, writes=section)
    ws = workspace(setup)
    inst.write_config(tmp_path, ws.config, ws.raw)
    assert written(tmp_path)["writes"] == section


def test_a_save_gives_the_model_no_destructive_action(tmp_path: Path) -> None:
    setup, log = made(tmp_path)
    before = (tmp_path / "config.yaml").read_bytes()
    with pytest.raises(inst.InstanceError, match="destructive action is confirmed by a person"):
        save(setup, log, {**SECTION, "confirmers": {DROP.name: "model"}})
    assert (tmp_path / "config.yaml").read_bytes() == before


def test_one_already_in_the_file_does_not_hold_up_switching_off(tmp_path: Path) -> None:
    weak = {"confirmers": {DROP.name: "model"}}
    setup, log = made(tmp_path, writes={**SECTION, **weak})
    save(setup, log, {**SECTION, **weak, "enabled": False})
    assert written(tmp_path)["writes"]["enabled"] is False
    assert written(tmp_path)["writes"]["confirmers"] == weak["confirmers"]
