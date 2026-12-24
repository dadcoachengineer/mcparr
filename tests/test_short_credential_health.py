"""A held credential value short enough to mask ordinary words raises a health warning (#134)."""

from __future__ import annotations

import dataclasses
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from fake_kinds import FAKE_KINDS, FAKE_SERVICE_KINDS

from mcparr.cli import tool_names
from mcparr.credentials import open_credential_file, save_credential_file, with_retired
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.runtime import Runtime, carry_changed, load_runtime
from mcparr.service import McpService

URL = "http://192.0.2.10:8989"
NOW = 1_800_000_000.0
MASKED = (
    "so it is masked in what MCParr returns, in any letter case or encoded: a value of 1 to 3 "
    "characters wherever it stands as a word of its own, one of 4 characters anywhere, inside "
    "longer words too. A longer credential avoids this"
)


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


def load(
    tmp_path: Path,
    instances: list[dict[str, Any]],
    env: dict[str, str],
    server: dict[str, Any] | None = None,
) -> Runtime:
    config: dict[str, Any] = {"instances": instances, **({"server": server} if server else {})}
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps(config))), encoding="utf-8"
    )
    return load_runtime(
        tmp_path,
        kinds=FAKE_KINDS,
        tools=tool_names(FAKE_SERVICE_KINDS),
        env=env,
        create_credentials=not (tmp_path / "credentials.json").exists(),
    )


def serve(tmp_path: Path, runtime: Runtime) -> tuple[McpService, Health]:
    health = Health()
    service = McpService(
        runtime=runtime, kinds=FAKE_SERVICE_KINDS, db=Database(tmp_path / "m.db"), health=health
    )
    return service, health


def short_warnings(health: Health) -> dict[str, str]:
    return {
        m.key: m.message
        for m in health.messages()
        if m.key.startswith("short-credential:") and m.severity is Severity.WARNING
    }


def day(until: float) -> str:
    return datetime.fromtimestamp(until, UTC).date().isoformat()


ENV = {
    "SHORT_KEY": "k9x",
    "PIN_KEY": "2024",
    "FIVE_KEY": "k9x45",
    "LONG_KEY": "fake-api-key-0000",
    "LOGIN_USER": "alice-fake",
    "LOGIN_PASS": "p1n",
}


def test_an_instance_with_a_short_api_key_or_password_is_named(tmp_path: Path) -> None:
    instances = [
        arr("short", "SHORT_KEY"),
        arr("pin", "PIN_KEY"),
        arr("five", "FIVE_KEY"),
        arr("long", "LONG_KEY"),
        login("login"),
    ]
    _, health = serve(tmp_path, load(tmp_path, instances, ENV))
    warnings = short_warnings(health)
    assert warnings == {
        f"short-credential:{name}": f"instance {name}: a credential value is short, {MASKED}"
        for name in ("short", "pin", "login")
    }
    text = json.dumps(warnings)
    for value in ("k9x", "2024", "p1n"):
        assert value not in text


@pytest.mark.parametrize("enabled", [True, False])
def test_only_the_short_key_s_instance_is_named_enabled_or_not(
    tmp_path: Path, enabled: bool
) -> None:
    # A disabled instance's values are held too, so they mask words just the same.
    instances = [arr("long", "LONG_KEY"), arr("off", "PIN_KEY", enabled=enabled)]
    _, health = serve(tmp_path, load(tmp_path, instances, ENV))
    assert list(short_warnings(health)) == ["short-credential:off"]


def test_an_old_short_value_still_held_after_a_change_has_its_own_warning(
    tmp_path: Path,
) -> None:
    first = load(tmp_path, [arr("main", "PIN_KEY")], ENV)
    service, health = serve(tmp_path, first)
    assert short_warnings(health) == {
        "short-credential:main": f"instance main: a credential value is short, {MASKED}"
    }
    lengthened = load(tmp_path, [arr("main", "LONG_KEY")], ENV)
    # A reload still holds the old value for a while (#148), so it still masks words.
    service.use(carry_changed(first, lengthened, now=NOW))
    until = day(NOW + 30 * 86_400)
    assert short_warnings(health) == {
        "short-credential:main": (
            f"instance main: an old credential value, held until {until} (UTC), is short, {MASKED}"
        )
    }
    service.use(lengthened)
    assert short_warnings(health) == {}


def stored_with_retired(tmp_path: Path, days: int) -> tuple[Runtime, float]:
    """A stored API key whose old value, retired in the credential file, is short; as loaded at
    a restart, which no longer knows of the change in memory."""
    instance = {
        "kind": "fakearr",
        "name": "main",
        "url": URL,
        "credential": {"api_key": {"stored": True}},
    }
    server = {"changed_credentials_held_days": days}
    load(tmp_path, [arr("main", "LONG_KEY")], ENV, server)
    now = time.time()
    credentials = dataclasses.replace(
        open_credential_file(tmp_path, create=False), stored={"main": {"api_key": ENV["LONG_KEY"]}}
    )
    save_credential_file(tmp_path, with_retired(credentials, "main", ["2024"], now=now, days=30))
    return load(tmp_path, [instance], ENV, server), int(now) + 30 * 86_400


def test_an_old_stored_value_is_named_after_a_restart(tmp_path: Path) -> None:
    runtime, until = stored_with_retired(tmp_path, days=30)
    assert "2024" in runtime.held_values()
    _, health = serve(tmp_path, runtime)
    assert short_warnings(health) == {
        "short-credential:main": (
            f"instance main: an old credential value, held until {day(until)} (UTC), is short, "
            f"{MASKED}"
        )
    }


def test_an_old_stored_value_is_not_named_when_old_values_are_not_held(tmp_path: Path) -> None:
    runtime, _ = stored_with_retired(tmp_path, days=0)
    assert "2024" not in runtime.held_values()
    _, health = serve(tmp_path, runtime)
    assert short_warnings(health) == {}


@pytest.mark.parametrize("until", [10**12, 10**18])
def test_an_old_value_held_past_any_date_is_named_without_one(tmp_path: Path, until: int) -> None:
    # A hand-edited credential file can hold a time no date shows: startup must not fail on it.
    instance = {
        "kind": "fakearr",
        "name": "main",
        "url": URL,
        "credential": {"api_key": {"stored": True}},
    }
    load(tmp_path, [arr("main", "LONG_KEY")], ENV)
    credentials = dataclasses.replace(
        open_credential_file(tmp_path, create=False),
        stored={"main": {"api_key": ENV["LONG_KEY"]}},
        retired={"main": {"2024": until}},
    )
    save_credential_file(tmp_path, credentials)
    runtime = load(tmp_path, [instance], ENV)
    assert "2024" in runtime.held_values()
    _, health = serve(tmp_path, runtime)
    assert short_warnings(health) == {
        "short-credential:main": f"instance main: an old credential value, still held, is short, "
        f"{MASKED}"
    }


def unsaved_warnings(health: Health) -> dict[str, str]:
    return {
        m.key: m.message
        for m in health.messages()
        if m.key.startswith("short-unsaved-credential:") and m.severity is Severity.WARNING
    }


def test_a_short_value_a_test_sent_and_still_held_is_named(tmp_path: Path) -> None:
    # #281: held after the Test, it masks words as a saved one does, so it is named as one is;
    # by the instance tested, which may not be saved, never by the value.
    service, health = serve(tmp_path, load(tmp_path, [arr("long", "LONG_KEY")], ENV))
    service.hold_tested("draft", ["alice-fake", "p1n4"])
    [(key, message)] = unsaved_warnings(health).items()
    assert key == "short-unsaved-credential:draft"
    assert message.startswith("instance draft: a credential value used by Test and not saved, ")
    assert message.endswith(f", is short, {MASKED}")
    assert ", held until " in message
    assert "p1n4" not in message
    assert short_warnings(health) == {}
    # A reload that turns old values off drops it, and its warning.
    service.use(
        load(tmp_path, [arr("long", "LONG_KEY")], ENV, {"changed_credentials_held_days": 0})
    )
    assert unsaved_warnings(health) == {}


def test_the_warning_for_a_short_value_a_test_sent_ends_with_its_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #281: it never shows a date that has passed.
    service, health = serve(tmp_path, load(tmp_path, [arr("long", "LONG_KEY")], ENV))
    monkeypatch.setattr(time, "time", lambda: NOW)
    service.hold_tested("draft", ["p1n4"])
    [message] = unsaved_warnings(health).values()
    assert f"held until {day(NOW + 30 * 86_400)} (UTC)" in message
    monkeypatch.setattr(time, "time", lambda: NOW + 30 * 86_400)
    assert unsaved_warnings(health) == {}


def test_a_long_value_a_test_sent_is_not_named(tmp_path: Path) -> None:
    service, health = serve(tmp_path, load(tmp_path, [arr("long", "LONG_KEY")], ENV))
    service.hold_tested("draft", ["fake-api-key-0001"])
    assert unsaved_warnings(health) == {}


@pytest.mark.parametrize(
    ("value", "inside_a_word"), [("k9x", False), ("2024", True), ("k9x45", True)]
)
def test_the_warning_s_words_are_true_for_each_length(value: str, inside_a_word: bool) -> None:
    # The masker's own behavior, which the warning describes: 1 to 3 characters as a word of
    # its own, 4 or more anywhere (a 5 character value is not warned about).
    from mcparr.safety.masker import mask_text
    from mcparr.safety.redact import HeldSecrets, holding

    with holding(HeldSecrets([value])):
        assert mask_text(f"a {value.upper()} b") == "a [REDACTED] b"
        assert (mask_text(f"x{value}y") != f"x{value}y") is inside_a_word


def test_an_instance_named_like_a_short_value_is_said_to_be_hidden(tmp_path: Path) -> None:
    instances = [arr("pin-2024", "PIN_KEY"), arr("other", "LONG_KEY")]
    _, health = serve(tmp_path, load(tmp_path, instances, ENV))
    warning = short_warnings(health)["short-credential:pin-2024"]
    assert warning.startswith("instance pin-2024: a credential value is short, ")
    assert "The name of instance pin-2024 is or holds it" in warning
    assert "a client needs it as an argument" in warning


def test_no_name_is_mentioned_when_none_holds_the_value(tmp_path: Path) -> None:
    _, health = serve(tmp_path, load(tmp_path, [arr("pin", "PIN_KEY")], ENV))
    assert "The name of instance" not in short_warnings(health)["short-credential:pin"]
