"""Loading the runtime (R6) and the origin binding rule (section 7)."""

from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml

from mcparr.config import ConfigError, KindSchema
from mcparr.credentials import CredentialError
from mcparr.db import Database
from mcparr.runtime import Runtime, load_runtime, origin_string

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
    return load_runtime(data_dir, kinds=kinds, tools=tools, env=env)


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
