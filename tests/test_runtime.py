"""Loading the runtime (R6) and the origin binding rule (section 7)."""

import dataclasses
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml

from mcparr.config import Config, ConfigError, KindSchema
from mcparr.credentials import (
    CREDENTIAL_FILE,
    MAX_RETIRED_PER_INSTANCE,
    CredentialError,
    CredentialFile,
    open_credential_file,
    save_credential_file,
)
from mcparr.db import Database
from mcparr.runtime import (
    MAX_UNSAVED_HELD,
    Runtime,
    UnsavedValues,
    carry_changed,
    is_new_data_dir,
    load_runtime,
    origin_string,
    renamed,
    watch_candidates,
)

FAKE = "fake-api-key-0000"


def write_config(data_dir: Path, instances: list[dict[str, object]]) -> None:
    (data_dir / "config.yaml").write_text(
        yaml.safe_dump({"instances": instances}), encoding="utf-8"
    )


def arr(name: str, url: str, source: dict[str, object], **extra: object) -> dict[str, object]:
    return {"kind": "fakearr", "name": name, "url": url, "credential": {"api_key": source}, **extra}


def load(
    data_dir: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str], env: dict[str, str]
) -> Runtime:
    return load_runtime(data_dir, kinds=kinds, tools=tools, env=env, create_credentials=True)


def test_an_old_value_listed_twice_once_as_a_user_name_is_not_a_held_user_name(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"})])
    load(tmp_path, kinds, tools, {"A_KEY": FAKE})
    path = tmp_path / CREDENTIAL_FILE
    data = json.loads(path.read_text())
    until = int(time.time()) + 86_400
    data["retired"] = {
        "a": [
            {"value": "admin", "until": until, "user_name": True},
            {"value": "admin", "until": until},
            {"value": "fake-gone-user", "until": until, "user_name": True},
        ]
    }
    path.write_text(json.dumps(data))
    runtime = load(tmp_path, kinds, tools, {"A_KEY": FAKE})
    assert runtime.held_user_names() == {"fake-gone-user"}
    assert "admin" in runtime.held_values()


def test_references_resolve_at_load(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    key_file = tmp_path / "arr.env"
    key_file.write_text(f"KEY={FAKE}\n", encoding="utf-8")
    write_config(
        tmp_path,
        [
            arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"}),
            arr(
                "b",
                "http://192.0.2.11:7878",
                {"file": str(key_file), "format": "dotenv", "key": "KEY"},
            ),
        ],
    )
    runtime = load(tmp_path, kinds, tools, {"A_KEY": "fake-a"})
    assert runtime.resolved["a"]["api_key"].value == "fake-a"
    assert runtime.resolved["b"]["api_key"].value == FAKE
    assert key_file in runtime.watched
    assert tmp_path / "config.yaml" in runtime.watched
    assert tmp_path / "credentials.json" in runtime.watched


def test_a_reference_that_does_not_resolve_stops_startup(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", {"env": "MISSING"})])
    with pytest.raises(CredentialError, match="MISSING is not set"):
        load(tmp_path, kinds, tools, {})


def test_a_bad_config_stops_startup(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    (tmp_path / "config.yaml").write_text("unknown: 1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load(tmp_path, kinds, tools, {})


def test_a_disabled_instance_is_not_resolved_but_is_watched(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    missing = tmp_path / "not-yet"
    write_config(
        tmp_path, [arr("a", "http://192.0.2.10:8989", {"file": str(missing)}, enabled=False)]
    )
    runtime = load(tmp_path, kinds, tools, {})
    assert runtime.resolved == {}
    assert missing in runtime.watched


def test_no_credential_is_handed_out_until_its_origin_is_confirmed(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989/sonarr", {"env": "A_KEY"})])
    runtime = load(tmp_path, kinds, tools, {"A_KEY": FAKE})
    db = Database(tmp_path / "mcparr.db")
    assert runtime.credentials_for("a", db) is None
    assert runtime.unbound_instances(db) == ["a"]
    db.confirm_binding("env:A_KEY", "http://192.0.2.10:8989")
    assert runtime.credentials_for("a", db) == {"api_key": FAKE}
    assert runtime.unbound_instances(db) == []


def test_a_changed_url_needs_a_new_confirmation(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:A_KEY", "http://192.0.2.10:8989")
    write_config(tmp_path, [arr("a", "http://198.51.100.9:8989", {"env": "A_KEY"})])
    runtime = load(tmp_path, kinds, tools, {"A_KEY": FAKE})
    assert runtime.credentials_for("a", db) is None


def test_a_reference_named_by_a_second_instance_needs_its_own_confirmation(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:A_KEY", "http://192.0.2.10:8989")
    write_config(
        tmp_path,
        [
            arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"}),
            arr("b", "http://203.0.113.5:8989", {"env": "A_KEY"}),
        ],
    )
    runtime = load(tmp_path, kinds, tools, {"A_KEY": FAKE})
    assert runtime.credentials_for("a", db) == {"api_key": FAKE}
    assert runtime.credentials_for("b", db) is None


def test_every_part_must_be_bound(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(
        tmp_path,
        [
            {
                "kind": "fakelogin",
                "name": "qbt",
                "url": "http://192.0.2.20:8080",
                "credential": {"username": {"env": "U"}, "password": {"env": "P"}},
            }
        ],
    )
    runtime = load(tmp_path, kinds, tools, {"U": "user", "P": FAKE})
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:U", "http://192.0.2.20:8080")
    assert runtime.credentials_for("qbt", db) is None
    db.confirm_binding("env:P", "http://192.0.2.20:8080")
    assert runtime.credentials_for("qbt", db) == {"username": "user", "password": FAKE}


def test_an_instance_without_credentials_needs_no_binding(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [{"kind": "fakefile", "name": "logs"}])
    runtime = load(tmp_path, kinds, tools, {})
    assert runtime.credentials_for("logs", Database(tmp_path / "mcparr.db")) == {}


def test_credential_values_never_appear_in_repr(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"})])
    runtime = load(tmp_path, kinds, tools, {"A_KEY": FAKE})
    assert FAKE not in repr(runtime)
    assert FAKE not in repr(runtime.resolved["a"]["api_key"])
    assert runtime.credentials.install_secret.hex() not in repr(runtime)


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("http://192.0.2.10:8989/sonarr", "http://192.0.2.10:8989"),
        ("HTTPS://Arr.Example.COM", "https://arr.example.com:443"),
        ("http://[2001:db8::1]", "http://[2001:db8::1]:80"),
    ],
)
def test_origin_string(url: str, origin: str) -> None:
    assert origin_string(url) == origin


def test_a_disabled_instance_gets_no_credential(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"}, enabled=False)])
    runtime = load(tmp_path, kinds, tools, {"A_KEY": FAKE})
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:A_KEY", "http://192.0.2.10:8989")
    assert runtime.credentials_for("a", db) is None
    assert runtime.credentials_for("missing", db) is None


def test_a_new_data_dir_is_recognised(tmp_path: Path) -> None:
    assert is_new_data_dir(tmp_path)
    Database(tmp_path / "mcparr.db")
    assert not is_new_data_dir(tmp_path)


def test_a_reload_never_creates_the_credential_file(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(CredentialError, match="used before"):
        load_runtime(tmp_path, kinds=kinds, tools=tools, env={})


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("instances:\n  - credential:\n      k: {file: /run/a}\n", ["/run/a"]),
        ("instances:\n  - credential:\n      k: {file: relative}\n", []),
        ("instances: 3\n", []),
        ("instances:\n  - 3\n  - credential: 4\n  - credential: {k: 5}\n", []),
        ("[unclosed", []),
        ("- a list\n", []),
    ],
)
def test_watch_candidates_survive_any_config(
    tmp_path: Path, text: str, expected: list[str]
) -> None:
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    paths = watch_candidates(tmp_path)
    assert paths[:2] == (tmp_path / "config.yaml", tmp_path / "credentials.json")
    assert [str(p) for p in paths[2:]] == expected


def test_watch_candidates_without_a_config(tmp_path: Path) -> None:
    assert len(watch_candidates(tmp_path)) == 2


def test_an_unreadable_data_dir_is_a_credential_error(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        with pytest.raises(CredentialError, match="data directory cannot be read"):
            is_new_data_dir(locked)
    finally:
        locked.chmod(0o700)


def test_watch_candidates_with_a_fifo_config(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "config.yaml")
    assert len(watch_candidates(tmp_path)) == 2


def test_held_values_are_every_part_of_every_instance(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    # GHSA-g586-q6f4-wwfc: stored, file and environment values, of enabled and disabled
    # instances alike, the user name included: a password typed in its place, which an app
    # writes back with each failed login, is held too.
    key_file = tmp_path / "arr.env"
    key_file.write_text("KEY=fake-file-key-0000\n", encoding="utf-8")
    credentials = open_credential_file(tmp_path, create=True)
    save_credential_file(
        tmp_path,
        CredentialFile(
            credentials.install_secret,
            {"login": {"username": "fake-user", "password": "fake-stored-password"}},
        ),
    )
    write_config(
        tmp_path,
        [
            arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"}),
            arr(
                "b",
                "http://192.0.2.11:7878",
                {"file": str(key_file), "format": "dotenv", "key": "KEY"},
            ),
            arr("off", "http://192.0.2.12:7878", {"env": "OFF_KEY"}, enabled=False),
            {
                "kind": "fakelogin",
                "name": "login",
                "url": "http://192.0.2.13:8080",
                "credential": {"username": {"stored": True}, "password": {"stored": True}},
            },
            {
                "kind": "fakelogin",
                "name": "swapped",
                "url": "http://192.0.2.14:8080",
                "credential": {"username": {"env": "SWAPPED_USER"}, "password": {"env": "SWAPPED"}},
            },
        ],
    )
    env = {
        "A_KEY": "fake-env-key-0000",
        "OFF_KEY": "fake-off",
        "SWAPPED_USER": "fake-password-typed-as-user",
        "SWAPPED": "fake-swapped",
    }
    runtime = load(tmp_path, kinds, tools, env)
    assert sorted(runtime.held_values()) == [
        "fake-env-key-0000",
        "fake-file-key-0000",
        "fake-off",
        "fake-password-typed-as-user",
        "fake-stored-password",
        "fake-swapped",
        "fake-user",
    ]


def test_a_value_is_a_user_name_only_if_held_as_nothing_else(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    # #333: a value held only as a user name, on any instance, enabled or disabled, from the
    # config, the environment or the credential file, is a user name, which the shared masker
    # finds as the redactor does. A value held as a credential anywhere is a credential: a user
    # name that is also a password here or for a disabled instance, a stored password, or an old
    # stored password still held.
    def login(name: str, user: str, password: str, **extra: object) -> dict[str, object]:
        return {
            "kind": "fakelogin",
            "name": name,
            "url": "http://192.0.2.13:8080",
            "credential": {"username": {"env": user}, "password": {"env": password}},
            **extra,
        }

    credentials = open_credential_file(tmp_path, create=True)
    save_credential_file(
        tmp_path,
        CredentialFile(
            credentials.install_secret,
            {
                "vault": {"username": "fake-vault-user", "password": "fake-vault-pass"},
                # An instance no longer in the config, whose values are still held.
                "gone": {"username": "fake-gone-user", "password": "fake-web-user"},
            },
            None,
            {"web": {"fake-old-user": int(time.time()) + 3600}},
        ),
    )
    stored = {"username": {"stored": True}, "password": {"stored": True}}
    write_config(
        tmp_path,
        [
            login("router", "R_USER", "R_PASS"),
            login("nas", "N_USER", "N_PASS"),
            login("off", "O_USER", "O_PASS", enabled=False),
            {
                "kind": "fakelogin",
                "name": "vault",
                "url": "http://192.0.2.14:8080",
                "credential": stored,
            },
            login("web", "W_USER", "W_PASS"),
            login("old", "OLD_USER", "OLD_PASS"),
        ],
    )
    env = {
        "R_USER": "admin",
        "R_PASS": "admin",
        "N_USER": "fake-nas-user",
        "N_PASS": "fake-nas-pass",
        "O_USER": "fake-off-user",
        "O_PASS": "fake-nas-user",
        "W_USER": "fake-web-user",
        "W_PASS": "fake-web-pass",
        "OLD_USER": "fake-old-user",
        "OLD_PASS": "fake-old-pass",
    }
    runtime = load(tmp_path, kinds, tools, env)
    assert runtime.held_user_names() == {"fake-off-user", "fake-vault-user", "fake-gone-user"}
    # A changed value keeps the part it was held as: a user name stays one, and a value with no
    # part known is a credential.
    changed = dataclasses.replace(
        runtime,
        changed={"off": {"fake-off-user": 1.0, "fake-old-pass-0": 1.0}},
        changed_user_names={"off": frozenset({"fake-off-user"})},
    )
    assert changed.held_user_names() == {"fake-off-user", "fake-vault-user", "fake-gone-user"}
    unknown = dataclasses.replace(runtime, changed={"off": {"fake-off-user": 1.0}})
    assert unknown.held_user_names() == {"fake-vault-user", "fake-gone-user"}


def test_a_renamed_user_name_stays_a_user_name_while_it_is_held(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    # #333: the router's user name changes from admin to operator in the config. For the days
    # the old one is held, it is still a user name: found as main finds it, not as a credential.
    # One that another instance holds as a password is a credential.
    def login(name: str, user: str, password: str) -> dict[str, object]:
        return {
            "kind": "fakelogin",
            "name": name,
            "url": "http://192.0.2.13:8080",
            "credential": {"username": {"env": user}, "password": {"env": password}},
        }

    write_config(tmp_path, [login("router", "R_USER", "R_PASS"), login("nas", "N_USER", "N_PASS")])
    env = {"R_USER": "admin", "R_PASS": "fake-r-pass", "N_USER": "fake-nas-user"}
    first = load(tmp_path, kinds, tools, {**env, "N_PASS": "fake-n-pass"})
    second = carry_changed(
        first, load(tmp_path, kinds, tools, {**env, "R_USER": "operator", "N_PASS": "fake-n-pass"})
    )
    assert second.changed == {"router": {"admin": pytest.approx(time.time() + 30 * 86_400, abs=60)}}
    assert second.held_user_names() == {"admin", "operator", "fake-nas-user"}
    # Carried on through a further reload, still a user name.
    third = carry_changed(
        second, load(tmp_path, kinds, tools, {**env, "R_USER": "operator", "N_PASS": "fake-n-pass"})
    )
    assert third.held_user_names() == {"admin", "operator", "fake-nas-user"}
    # The NAS's password is now admin: a credential.
    fourth = carry_changed(
        third, load(tmp_path, kinds, tools, {**env, "R_USER": "operator", "N_PASS": "admin"})
    )
    assert fourth.held_user_names() == {"operator", "fake-nas-user"}
    # A changed password is a credential, whatever it reads as.
    fifth = carry_changed(
        fourth, load(tmp_path, kinds, tools, {**env, "R_USER": "operator", "N_PASS": "fake-n-pass"})
    )
    assert "admin" not in fifth.held_user_names()


def test_a_disabled_reference_that_does_not_resolve_is_skipped_and_stray_values_held(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    credentials = open_credential_file(tmp_path, create=True)
    save_credential_file(
        tmp_path,
        CredentialFile(
            credentials.install_secret,
            {"gone": {"api_key": "fake-stray-key-0000", "username": "fake-user"}},
        ),
    )
    write_config(
        tmp_path,
        [
            arr("off", "http://192.0.2.12:7878", {"env": "UNSET_KEY"}, enabled=False),
            arr(
                "gone-file",
                "http://192.0.2.14:7878",
                {"file": str(tmp_path / "absent")},
                enabled=False,
            ),
        ],
    )
    runtime = load(tmp_path, kinds, tools, {})
    assert runtime.resolved == {}
    assert runtime.held_values() == ["fake-stray-key-0000", "fake-user"]


def test_an_old_stored_value_is_held_until_its_time(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    # #148: the credential file's old values, still in time, are held but never handed out.
    credentials = open_credential_file(tmp_path, create=True)
    now = int(time.time())
    save_credential_file(
        tmp_path,
        CredentialFile(
            credentials.install_secret,
            {},
            None,
            {"a": {"fake-old-0001": now + 3600, "fake-expired-0002": now - 1}},
        ),
    )
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"})])
    runtime = load(tmp_path, kinds, tools, {"A_KEY": FAKE})
    assert sorted(runtime.held_values()) == [FAKE, "fake-old-0001"]
    assert runtime.resolved["a"]["api_key"].value == FAKE
    # 0 days stops holding the old values kept so far.
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "server": {"changed_credentials_held_days": 0},
                "instances": [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"})],
            }
        ),
        encoding="utf-8",
    )
    assert load(tmp_path, kinds, tools, {"A_KEY": FAKE}).held_values() == [FAKE]


def test_each_instance_s_values_are_known_whatever_their_source(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    credentials = open_credential_file(tmp_path, create=True)
    save_credential_file(
        tmp_path, CredentialFile(credentials.install_secret, {"gone": {"api_key": "fake-stray"}})
    )
    write_config(
        tmp_path,
        [
            arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"}),
            arr("off", "http://192.0.2.12:7878", {"env": "OFF_KEY"}, enabled=False),
        ],
    )
    runtime = load(tmp_path, kinds, tools, {"A_KEY": FAKE, "OFF_KEY": "fake-off"})
    assert runtime.held_by_instance == {
        "a": frozenset({FAKE}),
        "off": frozenset({"fake-off"}),
        "gone": frozenset({"fake-stray"}),
    }


def test_a_reload_carries_what_changed_and_drops_it_in_time(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(
        tmp_path,
        [
            arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"}),
            arr("b", "http://192.0.2.11:8989", {"env": "B_KEY"}),
        ],
    )
    first = load(tmp_path, kinds, tools, {"A_KEY": "fake-a1", "B_KEY": "fake-b1"})
    second = carry_changed(
        first, load(tmp_path, kinds, tools, {"A_KEY": "fake-a2", "B_KEY": "fake-b1"}), now=0.0
    )
    assert second.changed == {"a": {"fake-a1": 30 * 86_400}}
    assert sorted(second.held_values()) == ["fake-a1", "fake-a2", "fake-b1"]
    assert second.resolved["a"]["api_key"].value == "fake-a2"
    # A further change keeps the first old value, with its own time.
    third = carry_changed(
        second, load(tmp_path, kinds, tools, {"A_KEY": "fake-a3", "B_KEY": "fake-b1"}), now=10.0
    )
    assert third.changed == {"a": {"fake-a1": 30 * 86_400, "fake-a2": 10.0 + 30 * 86_400}}
    # Past its time an old value is dropped; a value the instance has again is not held as old.
    back = carry_changed(
        third,
        load(tmp_path, kinds, tools, {"A_KEY": "fake-a2", "B_KEY": "fake-b1"}),
        now=30 * 86_400,
    )
    assert back.changed == {"a": {"fake-a3": 30 * 86_400 + 30 * 86_400}}


def test_a_reload_drops_old_values_of_a_removed_instance_and_with_zero_days(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"})])
    first = load(tmp_path, kinds, tools, {"A_KEY": "fake-a1"})
    changed = carry_changed(first, load(tmp_path, kinds, tools, {"A_KEY": "fake-a2"}), now=0.0)
    assert changed.changed == {"a": {"fake-a1": 30 * 86_400}}
    write_config(tmp_path, [])
    removed = carry_changed(changed, load(tmp_path, kinds, tools, {}), now=1.0)
    assert removed.changed == {}
    assert removed.held_values() == []
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "server": {"changed_credentials_held_days": 0},
                "instances": [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"})],
            }
        ),
        encoding="utf-8",
    )
    off = carry_changed(changed, load(tmp_path, kinds, tools, {"A_KEY": "fake-a3"}), now=1.0)
    assert off.changed == {}
    assert off.held_values() == ["fake-a3"]


def config_of(*instances: tuple[str, str, str]) -> Config:
    return Config.model_validate(
        {"instances": [{"kind": k, "name": n, "url": u} for n, k, u in instances]}
    )


@pytest.mark.parametrize(
    ("before", "after", "pairs"),
    [
        # Same app and address: a rename.
        (
            [("a", "fakearr", "http://192.0.2.10:8989")],
            [("b", "fakearr", "http://192.0.2.10:8989")],
            {"b": "a"},
        ),
        # One of each left, same app, new address: a rename too.
        (
            [("a", "fakearr", "http://192.0.2.10:8989")],
            [("b", "fakearr", "http://192.0.2.11:8989")],
            {"b": "a"},
        ),
        # Another app: not a rename.
        (
            [("a", "fakearr", "http://192.0.2.10:8989")],
            [("b", "other", "http://192.0.2.10:8989")],
            {},
        ),
        # Two gone, two added, no address shared: no way to tell.
        (
            [
                ("a", "fakearr", "http://192.0.2.10:8989"),
                ("c", "fakearr", "http://192.0.2.12:8989"),
            ],
            [
                ("b", "fakearr", "http://192.0.2.11:8989"),
                ("d", "fakearr", "http://192.0.2.13:8989"),
            ],
            {},
        ),
        # Two added at the gone one's address: no way to tell.
        (
            [("a", "fakearr", "http://192.0.2.10:8989")],
            [
                ("b", "fakearr", "http://192.0.2.10:8989"),
                ("d", "fakearr", "http://192.0.2.10:8989"),
            ],
            {},
        ),
        # Paired by address first, then the last one of each by app.
        (
            [
                ("a", "fakearr", "http://192.0.2.10:8989"),
                ("c", "fakearr", "http://192.0.2.12:8989"),
            ],
            [
                ("b", "fakearr", "http://192.0.2.10:8989"),
                ("d", "fakearr", "http://192.0.2.13:8989"),
            ],
            {"b": "a", "d": "c"},
        ),
        # Nothing gone: nothing renamed.
        (
            [("a", "fakearr", "http://192.0.2.10:8989")],
            [
                ("a", "fakearr", "http://192.0.2.10:8989"),
                ("b", "fakearr", "http://192.0.2.10:8989"),
            ],
            {},
        ),
    ],
)
def test_renamed_pairs_an_instance_gone_with_one_added(
    before: list[tuple[str, str, str]], after: list[tuple[str, str, str]], pairs: dict[str, str]
) -> None:
    assert renamed(config_of(*before), config_of(*after)) == pairs


def test_a_rename_keeps_the_old_values_held_in_memory(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"})])
    first = load(tmp_path, kinds, tools, {"A_KEY": "fake-a1"})
    changed = carry_changed(first, load(tmp_path, kinds, tools, {"A_KEY": "fake-a2"}), now=0.0)
    write_config(tmp_path, [arr("b", "http://192.0.2.10:8989", {"env": "A_KEY"})])
    moved = carry_changed(changed, load(tmp_path, kinds, tools, {"A_KEY": "fake-a2"}), now=1.0)
    assert moved.changed == {"b": {"fake-a1": 30 * 86_400}}
    # Renamed and pointed at another value in the same save: the value it had is held too.
    write_config(tmp_path, [arr("c", "http://192.0.2.11:8989", {"env": "C_KEY"})])
    again = carry_changed(moved, load(tmp_path, kinds, tools, {"C_KEY": "fake-c1"}), now=2.0)
    assert again.changed == {"c": {"fake-a1": 30 * 86_400, "fake-a2": 2.0 + 30 * 86_400}}
    assert sorted(again.held_values()) == ["fake-a1", "fake-a2", "fake-c1"]


def test_memory_keeps_at_most_the_latest_old_values_per_instance(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", {"env": "A_KEY"})])
    first = load(tmp_path, kinds, tools, {"A_KEY": "fake-a1"})
    many = dataclasses.replace(
        first, changed={"a": {f"fake-old-{i:02d}": 100.0 + i for i in range(20)}}
    )
    after = carry_changed(many, load(tmp_path, kinds, tools, {"A_KEY": "fake-a2"}), now=0.0)
    kept = after.changed["a"]
    assert len(kept) == MAX_RETIRED_PER_INSTANCE
    assert kept["fake-a1"] == 30 * 86_400
    assert "fake-old-19" in kept
    assert "fake-old-04" not in kept


DAY = 86_400.0


def test_values_a_test_sent_are_held_for_the_days_from_the_test() -> None:
    # #281: as long as a changed value is, and only those the configuration does not hold.
    unsaved = UnsavedValues()
    added = unsaved.add(
        "a", ["fake-new-0000", "fake-saved-0000"], held={"fake-saved-0000"}, days=30, now=0.0
    )
    assert added
    assert unsaved.held(now=0.0) == {"a": {"fake-new-0000": 30 * DAY}}
    # Sent again, it starts its time again.
    assert unsaved.add("b", ["fake-new-0000"], held=(), days=30, now=5.0)
    assert unsaved.held(now=0.0) == {"b": {"fake-new-0000": 5.0 + 30 * DAY}}
    assert "fake-new-0000" not in repr(unsaved)


def test_values_a_test_sent_are_not_held_after_it_when_old_values_are_not() -> None:
    unsaved = UnsavedValues()
    assert not unsaved.add("a", ["fake-new-0000"], held=(), days=0, now=0.0)
    assert unsaved.held(now=0.0) == {}


def test_a_test_of_saved_values_holds_nothing_new() -> None:
    unsaved = UnsavedValues()
    assert not unsaved.add("a", ["fake-saved-0000", ""], held={"fake-saved-0000"}, days=30, now=0.0)
    assert (unsaved.held(now=0.0), unsaved.revision) == ({}, 0)


def test_at_most_the_latest_values_a_test_sent_are_held() -> None:
    unsaved = UnsavedValues()
    for i in range(MAX_UNSAVED_HELD + 8):
        unsaved.add("a", [f"fake-sent-{i:02d}"], held=(), days=30, now=float(i))
    kept = unsaved.held(now=0.0)["a"]
    assert len(kept) == MAX_UNSAVED_HELD
    assert "fake-sent-39" in kept
    assert "fake-sent-08" in kept
    assert "fake-sent-07" not in kept


def test_values_a_test_sent_are_dropped_when_their_time_ends() -> None:
    unsaved = UnsavedValues()
    unsaved.add("a", ["fake-early-0000"], held=(), days=1, now=0.0)
    # Past its time, it is no longer held, even before a Test or a reload drops it.
    assert unsaved.held(now=DAY) == {}
    unsaved.add("a", ["fake-late-0000"], held=(), days=1, now=DAY)
    # The next Test drops it from memory: asked as of before its time, it is gone.
    assert unsaved.held(now=0.0) == {"a": {"fake-late-0000": 2 * DAY}}


def test_a_reload_keeps_values_a_test_sent_unless_saved_or_no_longer_held() -> None:
    unsaved = UnsavedValues()
    unsaved.add("a", ["fake-one-0000", "fake-two-0000"], held=(), days=30, now=0.0)
    before = unsaved.revision
    unsaved.prune(held={"fake-other-0000"}, days=30, now=1.0)
    assert (len(unsaved.held(now=0.0)["a"]), unsaved.revision) == (2, before)
    # A Save of one: the configuration holds it from then on, as long as it is configured.
    unsaved.prune(held={"fake-one-0000"}, days=30, now=1.0)
    assert unsaved.held(now=0.0) == {"a": {"fake-two-0000": 30 * DAY}}
    assert unsaved.revision > before
    unsaved.prune(held=(), days=30, now=30 * DAY)
    assert unsaved.held(now=0.0) == {}
    unsaved.add("a", ["fake-three-0000"], held=(), days=30, now=0.0)
    unsaved.prune(held=(), days=0, now=0.0)
    assert unsaved.held(now=0.0) == {}


def test_a_value_sent_again_counts_as_sent_last() -> None:
    unsaved = UnsavedValues()
    unsaved.add("a", ["fake-first-0000"], held=(), days=30, now=0.0)
    for i in range(MAX_UNSAVED_HELD - 1):
        unsaved.add("a", [f"fake-sent-{i:02d}"], held=(), days=30, now=1.0 + i)
    unsaved.add("a", ["fake-first-0000"], held=(), days=30, now=100.0)
    unsaved.add("a", ["fake-later-0000"], held=(), days=30, now=101.0)
    kept = unsaved.held(now=101.0)["a"]
    assert "fake-first-0000" in kept
    assert "fake-sent-00" not in kept


def test_a_hand_edited_file_source_naming_an_own_file_stops_the_load(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    load(tmp_path, kinds, tools, {})
    source: dict[str, object] = {"file": str(tmp_path / "x" / ".." / CREDENTIAL_FILE)}
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", source)])
    with pytest.raises(CredentialError, match="MCParr's own files"):
        load_runtime(tmp_path, kinds=kinds, tools=tools, env={})


def test_a_disabled_instance_naming_an_own_file_is_skipped_like_a_missing_file(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    load(tmp_path, kinds, tools, {})
    source: dict[str, object] = {"file": str(tmp_path / CREDENTIAL_FILE)}
    write_config(tmp_path, [arr("a", "http://192.0.2.10:8989", source, enabled=False)])
    runtime = load_runtime(tmp_path, kinds=kinds, tools=tools, env={})
    assert runtime.resolved == {}
    assert FAKE not in runtime.held_values()


def test_a_key_file_kept_in_the_data_directory_still_resolves(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    load(tmp_path, kinds, tools, {})
    (tmp_path / "arr.key").write_text(FAKE, encoding="utf-8")
    write_config(
        tmp_path, [arr("a", "http://192.0.2.10:8989", {"file": str(tmp_path / "arr.key")})]
    )
    runtime = load_runtime(tmp_path, kinds=kinds, tools=tools, env={})
    assert runtime.resolved["a"]["api_key"].value == FAKE
