"""config.yaml loading is strict (R6), and the Host and Origin allowlists (section 8)."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fake_kinds import FAKE_KINDS

from mcparr.config import (
    DEFAULT_PORT,
    ENV_BIND,
    Config,
    ConfigError,
    EnvReference,
    FileReference,
    KindSchema,
    StoredCredential,
    effective_allowlists,
    effective_bind,
    load_config,
    parse_config,
    part_is_secret,
    part_label,
    part_order,
)

ARR = {
    "kind": "fakearr",
    "name": "main",
    "url": "http://192.0.2.10:8989",
    "credential": {"api_key": {"stored": True}},
}


def parse(data: object, kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> Config:
    return parse_config(data, kinds=kinds, tools=tools)


def test_empty_and_missing_config_mean_the_defaults(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    config = load_config(tmp_path / "config.yaml", kinds=kinds, tools=tools)
    assert config == parse(None, kinds, tools)
    assert config.server.port == DEFAULT_PORT
    assert config.server.bind == "127.0.0.1"
    assert config.server.http_transport.enabled is False
    assert config.instances == ()
    assert config.tools.is_enabled("fakearr_status")


@pytest.mark.parametrize(
    "data",
    [
        {"unknown": 1},
        {"server": {"prot": 1}},
        {"server": {"http_transport": {"enabled": True, "token": "x"}}},
        {"tools": {"default": "enabled", "extra": 1}},
        {"instances": [{**ARR, "apikey": "x"}]},
        {"instances": [{**ARR, "credential": {"api_key": {"env": "X", "file": "/x"}}}]},
    ],
)
def test_unknown_keys_stop_startup(
    data: dict[str, Any], kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError):
        parse(data, kinds, tools)


def test_unknown_tool_in_the_allowlist_stops_startup(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match="unknown tools \\['fakearr_serch'\\]"):
        parse({"tools": {"overrides": {"fakearr_serch": "disabled"}}}, kinds, tools)


def test_tool_allowlist(kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> None:
    config = parse(
        {"tools": {"default": "disabled", "overrides": {"fakearr_status": "enabled"}}}, kinds, tools
    )
    assert config.tools.is_enabled("fakearr_status")
    assert not config.tools.is_enabled("fakearr_queue")


@pytest.mark.parametrize(
    ("instance", "message"),
    [
        ({**ARR, "kind": "fakearrr"}, "unknown kind"),
        ({**ARR, "url": None}, "url is required"),
        ({**ARR, "url": "ftp://192.0.2.10"}, "url must be"),
        ({**ARR, "url": "http://192.0.2.10/?apikey=x"}, "url must be"),
        ({**ARR, "url": "http://user:pw@192.0.2.10/"}, "url must be"),
        ({**ARR, "url": "http://192.0.2.10/\n"}, "url must be"),
        ({"kind": "fakefile", "name": "logs", "url": "http://192.0.2.10"}, "takes no url"),
        (
            {**ARR, "credential": {"api_key": {"stored": True}, "token": {"stored": True}}},
            "unknown credential parts",
        ),
        ({**ARR, "credential": {}}, "missing credential parts"),
        ({**ARR, "options": {"page_size": "many"}}, "invalid options: page_size"),
        ({**ARR, "options": {"other": 1}}, "invalid options: other"),
        ({**ARR, "name": "Main"}, "name"),
        ({**ARR, "name": "a" * 40}, "name"),
    ],
)
def test_invalid_instances_stop_startup(
    instance: dict[str, Any], message: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match=message):
        parse({"instances": [instance]}, kinds, tools)


def test_duplicate_instance_names_stop_startup(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match="used twice"):
        parse({"instances": [ARR, ARR]}, kinds, tools)


def test_credential_sources(kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> None:
    login = {
        "kind": "fakelogin",
        "name": "qbt",
        "url": "http://192.0.2.20:8080/",
        "credential": {
            "username": {"env": "QBT_USER"},
            "password": {"file": "/run/secrets/qbt.yml", "format": "yaml", "key": "qbt.pass"},
        },
    }
    config = parse({"instances": [ARR, login]}, kinds, tools)
    parts = config.instances[1].credential
    assert parts["username"] == EnvReference(env="QBT_USER")
    assert isinstance(parts["password"], FileReference)
    assert parts["password"].identity == "file:/run/secrets/qbt.yml#qbt.pass"
    assert config.instances[0].credential["api_key"] == StoredCredential(stored=True)


@pytest.mark.parametrize(
    "source",
    [
        {"file": "relative/path"},
        {"file": "/x", "format": "raw", "key": "k"},
        {"file": "/x", "format": "dotenv"},
        {"file": "/x", "format": "dotenv", "key": "not a name"},
        {"file": "/x", "format": "dotenv", "key": "KEY\n"},
        {"file": "/x", "format": "yaml", "key": "a..b"},
        {"file": "/x", "format": "toml", "key": "a"},
        {"env": "1BAD"},
        {"stored": False},
    ],
)
def test_invalid_credential_sources_stop_startup(
    source: dict[str, Any], kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError):
        parse({"instances": [{**ARR, "credential": {"api_key": source}}]}, kinds, tools)


@pytest.mark.parametrize(
    ("server", "message"),
    [
        ({"bind": "localhost"}, "bind must be an IP address"),
        ({"port": 0}, "port"),
        ({"port": 70000}, "port"),
        ({"url_base": "mcparr"}, "url_base"),
        ({"url_base": "/a b"}, "url_base"),
        ({"activity_retention_days": 0}, "activity_retention_days"),
        ({"changed_credentials_held_days": -1}, "changed_credentials_held_days"),
        ({"changed_credentials_held_days": 3651}, "changed_credentials_held_days"),
        ({"log_level": "verbose"}, "log_level"),
        ({"allowed_hosts": ["host:8080"]}, "not a host name"),
        ({"allowed_hosts": ["http://host"]}, "not a host name"),
        ({"allowed_hosts": ["ho st"]}, "not a host name"),
        ({"allowed_origins": ["host"]}, "not an origin"),
        ({"allowed_origins": ["http://user@host"]}, "not an origin"),
        ({"allowed_origins": ["http://host/path"]}, "not an origin"),
        ({"allowed_origins": ["http://host:99999"]}, "port out of range"),
        ({"trusted_proxies": ["proxy.example.com"]}, "trusted_proxies"),
        ({"trusted_proxies": [5]}, "trusted_proxies"),
    ],
)
def test_invalid_server_settings_stop_startup(
    server: dict[str, Any], message: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match=message):
        parse({"server": server}, kinds, tools)


def test_server_settings_are_normalized(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    config = parse(
        {
            "server": {
                "bind": "::",
                "url_base": "/mcparr/",
                "allowed_hosts": [
                    "MCParr.Example.COM",
                    "[2001:db8::1]",
                    "192.0.2.5",
                    "mcparr.example.com",
                ],
                "allowed_origins": ["HTTP://MCParr.example.com", "https://[2001:db8::1]:9797/"],
            }
        },
        kinds,
        tools,
    )
    assert config.server.bind == "::"
    assert config.server.url_base == "/mcparr"
    assert config.server.allowed_hosts == ("mcparr.example.com", "2001:db8::1", "192.0.2.5")
    assert config.server.allowed_origins == (
        "http://mcparr.example.com:80",
        "https://[2001:db8::1]:9797",
    )


def test_default_allowlists(kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> None:
    hosts, origins = effective_allowlists(parse({"server": {"port": 9000}}, kinds, tools), {})
    assert (hosts.values, hosts.source) == (("localhost",), "default")
    assert origins.values == ("http://localhost:9000", "https://localhost:9000")
    assert origins.source == "default"


def test_config_allowlists(kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> None:
    config = parse(
        {
            "server": {
                "allowed_hosts": ["mcparr.example.com"],
                "allowed_origins": ["http://mcparr.example.com"],
            }
        },
        kinds,
        tools,
    )
    hosts, origins = effective_allowlists(config, {})
    assert (hosts.values, hosts.source) == (("mcparr.example.com",), "config")
    assert (origins.values, origins.source) == (("http://mcparr.example.com:80",), "config")


def test_environment_allowlists_win(kinds: Mapping[str, KindSchema], tools: frozenset[str]) -> None:
    config = parse({"server": {"allowed_hosts": ["mcparr.example.com"]}}, kinds, tools)
    env = {
        "MCPARR_ALLOWED_HOSTS": " 192.0.2.7 , other.example.com,,",
        "MCPARR_ALLOWED_ORIGINS": "http://192.0.2.7:9797",
    }
    hosts, origins = effective_allowlists(config, env)
    assert (hosts.values, hosts.source) == (("192.0.2.7", "other.example.com"), "environment")
    assert (origins.values, origins.source) == (("http://192.0.2.7:9797",), "environment")


def test_the_bind_address_and_where_it_comes_from(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    default = parse({}, kinds, tools)
    assert effective_bind(default, {}) == effective_bind(default, {ENV_BIND: "  "})
    assert (effective_bind(default, {}).value, effective_bind(default, {}).source) == (
        "127.0.0.1",
        "default",
    )
    config = parse({"server": {"bind": "192.0.2.4"}}, kinds, tools)
    found = effective_bind(config, {})
    assert (found.value, found.source) == ("192.0.2.4", "config")
    found = effective_bind(config, {ENV_BIND: " 0.0.0.0 "})
    assert (found.value, found.source) == ("0.0.0.0", "environment")  # noqa: S104 - a value
    found = effective_bind(config, {ENV_BIND: "2001:DB8::1"})
    assert (found.value, found.source) == ("2001:db8::1", "environment")


@pytest.mark.parametrize("value", ["localhost", "0.0.0.0:9797", "192.0.2.256", "*"])
def test_a_bind_from_the_environment_must_be_an_address(
    kinds: Mapping[str, KindSchema], tools: frozenset[str], value: str
) -> None:
    with pytest.raises(ConfigError, match="MCPARR_BIND must be an IP address"):
        effective_bind(parse({}, kinds, tools), {ENV_BIND: value})


def test_bad_environment_allowlist_is_a_config_error(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match="allowlist"):
        effective_allowlists(parse({}, kinds, tools), {"MCPARR_ALLOWED_HOSTS": "a:1"})


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("server: [unclosed", "not valid YAML at line 1"),
        ("- a list\n", "must hold a mapping"),
        ("server: !ENV X\n", "not valid YAML"),
        ("server:\n  port: !!python/object:os.system x\n", "not valid YAML"),
    ],
)
def test_bad_yaml_stops_startup(
    tmp_path: Path, text: str, message: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(path, kinds=kinds, tools=tools)


def test_unreadable_config_stops_startup(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError, match="cannot be read: UnicodeDecodeError"):
        load_config(path, kinds=kinds, tools=tools)


def test_config_errors_hold_no_credential_value(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError) as caught:
        parse({"instances": [{**ARR, "api_key": "fake-secret-value"}]}, kinds, tools)
    assert "fake-secret-value" not in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://host./",
        "http://[::1/",
        "http://host:99999/",
        "http://host:0/",
        "http://host:abc/",
        "http://exa%6dple.com/",
        "http://a\\b/",
        "http://good.com:80\\.evil.com/",
        "http://192.0.2.10:8989/x\\y",
        "http://bücher.example:8989/",
    ],
)
def test_urls_the_client_cannot_use_stop_startup(
    url: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match="url must be"):
        parse({"instances": [{**ARR, "url": url}]}, kinds, tools)


@pytest.mark.parametrize(
    "server", [{"allowed_hosts": [1]}, {"allowed_origins": [None]}, {"allowed_hosts": [["a"]]}]
)
def test_non_string_allowlist_entries_are_config_errors(
    server: dict[str, Any], kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match="must be a string"):
        parse({"server": server}, kinds, tools)


def test_a_non_ascii_port_digit_is_refused(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match="not an origin"):
        parse({"server": {"allowed_origins": ["http://localhost:\u0668\u0660"]}}, kinds, tools)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("server:\n  port: 1\nserver:\n  port: 2\n", "duplicate key 'server' at line 3"),
        ("tools:\n  default: enabled\n  default: disabled\n", "duplicate key 'default'"),
        ("a: &x [1]\nb: *x\n", "aliases are not allowed"),
        ("[" * 100_000, "nested deeper"),
        ("a:\n" + "".join("  " * i + "- \n" for i in range(1, 40)), "nested deeper"),
    ],
)
def test_strict_yaml_stops_startup(
    tmp_path: Path, text: str, message: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(path, kinds=kinds, tools=tools)


def test_a_huge_config_is_refused(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("#" * (1024 * 1024 + 1), encoding="utf-8")
    with pytest.raises(ConfigError, match="larger than"):
        load_config(path, kinds=kinds, tools=tools)


@pytest.mark.parametrize("value", ["", "  ", " , ,"])
def test_an_empty_environment_allowlist_counts_as_unset(
    value: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    config = parse({"server": {"allowed_hosts": ["mcparr.example.com"]}}, kinds, tools)
    hosts, origins = effective_allowlists(
        config, {"MCPARR_ALLOWED_HOSTS": value, "MCPARR_ALLOWED_ORIGINS": value}
    )
    assert (hosts.values, hosts.source) == (("mcparr.example.com",), "config")
    assert origins.source == "default"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("? [a]\n: 1\n", "mapping keys must be plain values"),
        ("? {a: 1}\n: 1\n", "mapping keys must be plain values"),
        ("server:\n  port: " + "9" * 5000 + "\n", "cannot be read: ValueError"),
        ("a: !!set {[1]: null}\n", "mapping keys must be plain values"),
        ("a: 2026-13-45\n", "cannot be read: ValueError"),
    ],
)
def test_yaml_values_python_cannot_build_are_config_errors(
    tmp_path: Path, text: str, message: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(path, kinds=kinds, tools=tools)


def test_a_control_character_in_a_credential_path_stops_startup(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    source = {"file": "/run/a\x00b"}
    with pytest.raises(ConfigError, match="control characters"):
        parse(
            {"instances": [{**ARR, "enabled": False, "credential": {"api_key": source}}]},
            kinds,
            tools,
        )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ({"file": "relative/path"}, "absolute path"),
        ({"bogus": 1}, "one of env:, file: or stored: true"),
        ("API_KEY", "one of env:, file: or stored: true"),
        ({"env": "A", "file": "/a"}, "Extra inputs"),
    ],
)
def test_credential_source_errors_name_the_right_kind(
    source: object, message: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    with pytest.raises(ConfigError, match=message):
        parse({"instances": [{**ARR, "credential": {"api_key": source}}]}, kinds, tools)


@pytest.mark.parametrize(
    "text",
    [
        "a: !!bool x\n",
        "a: !!timestamp 99999-1-1\n",
        'a: "\\UFFFFFFFF"\n',
        'a: "\\U00110000"\n',
        "? !!bool x\n: 1\n",
        "a: [!!timestamp 99999-1-1]\n",
        "a: !!float x\n",
        "a: !!binary '!'\n",
    ],
)
def test_any_parser_failure_is_a_config_error(
    tmp_path: Path, text: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path, kinds=kinds, tools=tools)


@pytest.mark.parametrize("kind", ["fifo", "device", "directory"])
def test_a_config_that_is_not_a_regular_file_is_refused(
    tmp_path: Path, kind: str, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    path = tmp_path / "config.yaml"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "device":
        os.symlink("/dev/zero", path)
    else:
        path.mkdir()
    with pytest.raises(ConfigError, match=r"not a regular file|cannot be read"):
        load_config(path, kinds=kinds, tools=tools)


def test_trusted_proxies_are_networks(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    config = parse(
        {
            "server": {
                "trusted_proxies": ["192.0.2.7", "192.0.2.0/24", "2001:db8::/48", "192.0.2.7"]
            }
        },
        kinds,
        tools,
    )
    assert [str(n) for n in config.server.trusted_proxies] == [
        "192.0.2.7/32",
        "192.0.2.0/24",
        "2001:db8::/48",
    ]
    assert parse({}, kinds, tools).server.trusted_proxies == ()


# --- a credential given one of several ways (qBittorrent's login or API key) --------------------

PAIR_OR_KEY = KindSchema(
    name="fakeqbit",
    credential_parts=frozenset({"username", "password", "api_key"}),
    required_parts=frozenset(),
    options=FAKE_KINDS["fakearr"].options,
    alternative_parts=(frozenset({"username", "password"}), frozenset({"api_key"})),
)


def _qbit(credential: Mapping[str, Any]) -> dict[str, Any]:
    stored = {part: {"stored": True} for part in credential}
    return {"kind": "fakeqbit", "name": "main", "url": "http://192.0.2.10", "credential": stored}


@pytest.mark.parametrize("parts", [{"username", "password"}, {"api_key"}], ids=["login", "key"])
def test_one_whole_alternative_is_accepted(parts: set[str]) -> None:
    config = parse(
        {"instances": [_qbit(dict.fromkeys(parts))]}, {"fakeqbit": PAIR_OR_KEY}, frozenset()
    )
    assert set(config.instances[0].credential) == parts


@pytest.mark.parametrize(
    "parts",
    [
        set(),
        {"username"},
        {"password"},
        {"username", "api_key"},
        {"username", "password", "api_key"},
    ],
    ids=["none", "half", "other-half", "mixed", "both"],
)
def test_anything_but_one_whole_alternative_stops_startup(parts: set[str]) -> None:
    with pytest.raises(
        ConfigError, match="give exactly one credential: username and password, or api_key"
    ):
        parse({"instances": [_qbit(dict.fromkeys(parts))]}, {"fakeqbit": PAIR_OR_KEY}, frozenset())


@pytest.mark.parametrize(
    ("alternatives", "required", "message"),
    [
        ((frozenset({"api_key"}),), frozenset(), "two or more"),
        ((frozenset({"api_key"}), frozenset()), frozenset(), "two or more"),
        ((frozenset({"api_key"}), frozenset({"api_key", "username"})), frozenset(), "overlap"),
        ((frozenset({"api_key"}), frozenset({"token"})), frozenset(), "required or unknown"),
        ((frozenset({"api_key"}), frozenset({"username"})), frozenset({"username"}), "required"),
    ],
)
def test_a_kind_cannot_declare_impossible_alternatives(
    alternatives: tuple[frozenset[str], ...], required: frozenset[str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        KindSchema(
            name="fakeqbit",
            credential_parts=frozenset({"username", "password", "api_key"}),
            required_parts=required,
            options=FAKE_KINDS["fakearr"].options,
            alternative_parts=alternatives,
        )


def test_credential_parts_are_shown_user_name_first_with_labels() -> None:
    parts = ["token", "api_key", "password", "username", "cookie_name"]
    assert sorted(parts, key=part_order) == [
        "username",
        "password",
        "api_key",
        "cookie_name",
        "token",
    ]
    assert [part_label(p) for p in ("username", "api_key", "cookie_name")] == [
        "User name",
        "API key",
        "Cookie name",
    ]
    assert [part_is_secret(p) for p in ("username", "password", "token")] == [False, True, True]
