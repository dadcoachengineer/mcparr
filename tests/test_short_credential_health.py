"""A held credential value short enough to mask ordinary words raises a health warning (#134)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from fake_kinds import FAKE_KINDS, FAKE_SERVICE_KINDS

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.runtime import Runtime, carry_changed, load_runtime
from mcparr.service import McpService

URL = "http://192.0.2.10:8989"


def arr(name: str, env: str, *, enabled: bool = True) -> dict[str, Any]:
    return {
        "kind": "fakearr",
        "name": name,
        "url": URL,
        "enabled": enabled,
        "credential": {"api_key": {"env": env}},
    }


def login(name: str) -> dict[str, Any]:
    return {
        "kind": "fakelogin",
        "name": name,
        "url": URL,
        "credential": {"username": {"env": "LOGIN_USER"}, "password": {"env": "LOGIN_PASS"}},
    }


def load(tmp_path: Path, instances: list[dict[str, Any]], env: dict[str, str]) -> Runtime:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps({"instances": instances}))), encoding="utf-8"
    )
    return load_runtime(
        tmp_path,
        kinds=FAKE_KINDS,
        tools=tool_names(FAKE_SERVICE_KINDS),
        env=env,
        create_credentials=not (tmp_path / "credentials.json").exists(),
    )


def short_warnings(health: Health) -> dict[str, str]:
    return {
        m.key: m.message
        for m in health.messages()
        if m.key.startswith("short-credential:") and m.severity is Severity.WARNING
    }


ENV = {
    "SHORT_KEY": "k9x",
    "FOUR_KEY": "k9x4",
    "LONG_KEY": "fake-api-key-0000",
    "LOGIN_USER": "alice-fake",
    "LOGIN_PASS": "p1n",
}


def test_an_instance_with_a_short_api_key_or_password_is_named(tmp_path: Path) -> None:
    runtime = load(
        tmp_path,
        [arr("short", "SHORT_KEY"), arr("four", "FOUR_KEY"), arr("long", "LONG_KEY"), login("pin")],
        ENV,
    )
    health = Health()
    McpService(
        runtime=runtime, kinds=FAKE_SERVICE_KINDS, db=Database(tmp_path / "m.db"), health=health
    )
    warnings = short_warnings(health)
    assert warnings == {
        "short-credential:pin": "instance pin: a credential value is short, so each whole word "
        "equal to it is masked in what MCParr returns",
        "short-credential:short": "instance short: a credential value is short, so each whole "
        "word equal to it is masked in what MCParr returns",
    }
    text = json.dumps(warnings)
    assert "k9x" not in text
    assert "p1n" not in text


@pytest.mark.parametrize("enabled", [True, False])
def test_only_the_short_key_s_instance_is_named_enabled_or_not(
    tmp_path: Path, enabled: bool
) -> None:
    # A disabled instance's values are held too, so they mask words just the same.
    runtime = load(
        tmp_path, [arr("long", "LONG_KEY"), arr("off", "SHORT_KEY", enabled=enabled)], ENV
    )
    health = Health()
    McpService(
        runtime=runtime, kinds=FAKE_SERVICE_KINDS, db=Database(tmp_path / "m.db"), health=health
    )
    assert list(short_warnings(health)) == ["short-credential:off"]


def test_the_warning_stays_while_an_old_short_value_is_held_and_clears_after(
    tmp_path: Path,
) -> None:
    health = Health()
    first = load(tmp_path, [arr("main", "SHORT_KEY")], ENV)
    service = McpService(
        runtime=first, kinds=FAKE_SERVICE_KINDS, db=Database(tmp_path / "m.db"), health=health
    )
    assert list(short_warnings(health)) == ["short-credential:main"]
    lengthened = load(tmp_path, [arr("main", "LONG_KEY")], ENV)
    # A reload still holds the old value for a while (#148), so it still masks words.
    service.use(carry_changed(first, lengthened))
    assert list(short_warnings(health)) == ["short-credential:main"]
    service.use(lengthened)
    assert short_warnings(health) == {}
