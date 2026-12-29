"""The ``writes`` section: what switches an action on, and what a value that cannot be read
does."""

from __future__ import annotations

import datetime
import json
from typing import Any

import pytest
from pydantic import BaseModel

from mcparr.config import Instance, KindSchema, parse_config
from mcparr.writes.classes import ActionClass, Audience, Confirmer, Effect
from mcparr.writes.settings import WriteSettings, resolve
from writes.action_fixtures import action

SET = action()
DROP = action(name="fakearr_drop_item", cls=ActionClass.DESTRUCTIVE)
TELL = action(
    name="fakearr_tell",
    cls=ActionClass.EXTERNAL,
    effects=frozenset({Effect.NOTIFY}),
    audience=Audience.REQUESTER,
    confirmer=Confirmer.PERSON,
)
ACTIONS = {a.name: a for a in (SET, DROP, TELL)}
MAIN = Instance(kind="fakearr", name="main", url="http://sock-proxy.example.com:2375")
SPARE = Instance(kind="fakearr", name="spare", url="http://192.0.2.11:8989")
OTHER = Instance(kind="other", name="other", url="http://192.0.2.12:80")
INSTANCES = (MAIN, SPARE, OTHER)


class _NoOptions(BaseModel):
    pass


ON: dict[str, Any] = {
    "enabled": True,
    "instances": {"main": {"local": True, "actions": {"fakearr_set_flag": True}}},
}


def read(raw: object) -> WriteSettings:
    return resolve(raw, INSTANCES, ACTIONS)


def on(raw: object, instance: Instance = MAIN) -> bool:
    return read(raw).on(SET, instance)


def with_instance(**entry: Any) -> dict[str, Any]:
    return {"enabled": True, "instances": {"main": entry}}


def test_the_three_switches_together_switch_an_action_on() -> None:
    assert on(ON)
    assert read(ON).instances_on(SET, INSTANCES) == ["main"]
    assert read(ON).problems == ()


def test_no_section_switches_nothing_on() -> None:
    settings = read(None)
    assert not settings.on(SET, MAIN)
    assert settings.policy() == {}
    assert settings.problems == ()
    assert settings == resolve(None)


def test_the_defaults_are_the_ones_of_an_absent_section() -> None:
    settings = read({})
    assert (settings.preview_minutes, settings.elicit_seconds, settings.min_person_ms) == (
        5,
        90,
        1500,
    )
    assert settings.journal_retention_days == 90
    assert settings.person_clients == frozenset()
    assert settings.notify_model == frozenset()
    assert settings.acting_user == {}
    assert settings.policy() == {}


@pytest.mark.parametrize(
    "raw",
    [
        # One switch missing at a time.
        {"instances": ON["instances"]},
        {**ON, "enabled": False},
        with_instance(actions={"fakearr_set_flag": True}),
        with_instance(local=False, actions={"fakearr_set_flag": True}),
        with_instance(local=True),
        with_instance(local=True, actions={}),
        with_instance(local=True, actions={"fakearr_set_flag": False}),
        # The switch of another class, or of another action.
        with_instance(external=True, actions={"fakearr_set_flag": True}),
        with_instance(local=True, actions={"fakearr_drop_item": True}),
        # Wildcards.
        with_instance(local=True, actions={"*": True}),
        with_instance(local=True, actions={"fakearr_*": True}),
        {"enabled": True, "instances": {"*": ON["instances"]["main"]}},
        with_instance(**{"*": True, "actions": {"fakearr_set_flag": True}}),
        with_instance(local=True, actions=True),
        # Values that cannot be read.
        {**ON, "enabled": "true"},
        {**ON, "enabled": "on"},
        {**ON, "enabled": 1},
        {**ON, "enabled": None},
        with_instance(local="on", actions={"fakearr_set_flag": True}),
        with_instance(local=1, actions={"fakearr_set_flag": True}),
        with_instance(local=True, actions={"fakearr_set_flag": "yes"}),
        with_instance(local=True, actions=["fakearr_set_flag"]),
        {"enabled": True, "instances": ["main"]},
        {"enabled": True, "instances": {"main": True}},
        True,
        "on",
        [ON],
        # An unknown key beside the switches switches everything off.
        {**ON, "confirmer": {}},
        {**ON, "new_tools": "enabled"},
        dict([*list(ON.items()), (7, True)]),
    ],
)
def test_nothing_else_switches_an_action_on(raw: object) -> None:
    assert not on(raw)


@pytest.mark.parametrize(
    "raw",
    [
        {**ON, "enabled": "true"},
        with_instance(local="on", actions={"fakearr_set_flag": True}),
        with_instance(local=True, actions={"fakearr_set_flag": "yes"}),
        with_instance(local=True, colour=True),
        with_instance(local=True, actions={"fakearr_newer": True}),
        {**ON, "confirmer": {}},
        "on",
    ],
)
def test_what_cannot_be_used_is_told(raw: object) -> None:
    assert read(raw).problems


def test_an_unknown_key_in_an_instance_does_not_stop_the_rest() -> None:
    """A setting of a later release, read by this one after a downgrade."""
    entry = {**ON["instances"]["main"], "newer": True}
    entry["actions"] = {**entry["actions"], "fakearr_newer": True}
    settings = read(with_instance(**entry))
    assert settings.on(SET, MAIN)
    assert len(settings.problems) == 2


def test_a_switch_is_for_its_own_enabled_instance_of_the_actions_app() -> None:
    raw = {"enabled": True, "instances": {n: ON["instances"]["main"] for n in ("main", "other")}}
    settings = read(raw)
    assert settings.instances_on(SET, INSTANCES) == ["main"]
    assert not settings.on(SET, SPARE)
    assert not settings.on(SET, MAIN.model_copy(update={"enabled": False}))
    assert any("writes.instances.other" in p for p in settings.problems)


def test_an_entry_of_an_instance_that_is_not_configured_is_left_out() -> None:
    settings = read({"enabled": True, "instances": {"gone": ON["instances"]["main"]}})
    assert settings.instances == {}
    assert settings.problems == ("writes.instances.gone: no instance has this name",)


# --- who confirms -------------------------------------------------------------------------------


def test_a_setting_only_makes_an_action_stricter() -> None:
    settings = read({"confirmers": {"fakearr_set_flag": "person", "fakearr_tell": "model"}})
    assert settings.confirmer(SET) is Confirmer.PERSON
    assert settings.confirmer(TELL) is Confirmer.PERSON
    assert settings.confirmer(DROP) is Confirmer.PERSON
    assert read({}).confirmer(SET) is Confirmer.MODEL


@pytest.mark.parametrize(
    "confirmers",
    [{"fakearr_set_flag": "persn"}, {"fakearr_set_flag": None}, "person", ["fakearr_set_flag"]],
)
def test_a_confirmer_that_cannot_be_read_asks_a_person(confirmers: object) -> None:
    settings = read({"confirmers": confirmers})
    assert settings.confirmer(SET) is Confirmer.PERSON
    assert settings.problems


@pytest.mark.parametrize(
    "typed",
    ["fakearr_set_flg", "Fakearr_set_flag", "fakearr set flag", 7, 16**5000],
    ids=["typo", "case", "spaces", "number", "huge"],
)
def test_a_mistyped_confirmer_asks_a_person_for_every_action(typed: object) -> None:
    settings = read({**ON, "confirmers": {typed: "person"}})
    assert settings.confirmer(SET) is Confirmer.PERSON
    (problem,) = [p for p in settings.problems if "confirmers" in p]
    assert "correct the name or remove the entry" in problem
    assert ("a number" if typed == 16**5000 else repr(typed)) in problem


@pytest.mark.parametrize(
    "raw",
    [
        {"limits": {"bulk_max": 16**5000}},
        {"limits": {"local": {"per_hour": -(16**5000)}}},
        {16**5000: 1},
        {"limits": {16**5000: 1}},
        {"instances": {"main": {16**5000: True}}},
    ],
    ids=["cap", "negative", "top", "limit-key", "instance-key"],
)
def test_a_huge_number_is_never_written_out(raw: dict[Any, Any]) -> None:
    settings = read(raw)
    assert json.dumps(settings.policy())
    assert str(settings.problems)


def test_a_model_confirmer_for_a_destructive_action_leaves_a_person_and_is_named() -> None:
    settings = read({"confirmers": {"fakearr_drop_item": "model", "fakearr_set_flag": "model"}})
    assert settings.confirmer(DROP) is Confirmer.PERSON
    assert settings.confirmer(SET) is Confirmer.MODEL
    assert settings.problems == (
        "writes.confirmers.fakearr_drop_item: a person confirms this action, whatever is set",
    )


# --- tags, containers, people -------------------------------------------------------------------


def test_tags() -> None:
    tags = read({"tags": {"allowed": ["reviewed"], "protected": ["do-not-touch"]}}).tags
    assert tags.allowed == {"reviewed"}
    assert tags.protected == frozenset({"do-not-touch"})


@pytest.mark.parametrize(
    "tags",
    [{"protectd": ["x"]}, {"protected": "x"}, {"protected": [1]}, ["x"], {"protected": ["a\nb"]}],
)
def test_protected_tags_that_cannot_be_read_protect_every_tag(tags: object) -> None:
    settings = read({"tags": tags})
    assert settings.tags.protected is None
    assert settings.tags.allowed == frozenset()
    assert settings.problems


@pytest.mark.parametrize("allowed", ["x", [1], ["a\nb"], {"x": True}], ids=repr)
def test_allowed_tags_that_cannot_be_read_allow_none(allowed: object) -> None:
    """An empty allowed list allows every tag, so an unreadable one may not read as empty."""
    settings = read({"tags": {"allowed": allowed, "protected": ["y"]}})
    assert settings.tags.protected is None
    assert settings.problems


def docker(**entry: Any) -> WriteSettings:
    return read({"docker": {"main": entry}})


def test_restart_lists() -> None:
    restarts = docker(
        restartable=["sonarr", "radarr", "npm"],
        safe_to_bounce=["sonarr", "elsewhere", "npm"],
        essential=["npm"],
    ).docker["main"]
    assert restarts.restartable == {"sonarr", "radarr"}
    assert restarts.safe_to_bounce == {"sonarr"}
    assert restarts.essential == {"npm"}


@pytest.mark.parametrize(
    "entry",
    [
        {"restartable": ["sonarr"], "esential": ["sonarr"]},
        {"restartable": ["sonarr"], "essential": "sonarr"},
        {"restartable": "sonarr"},
        {"restartable": ["so narr"]},
    ],
)
def test_a_restart_list_that_cannot_be_read_allows_no_restart(entry: dict[str, Any]) -> None:
    settings = docker(**entry)
    assert settings.docker["main"].restartable == frozenset()
    assert settings.problems


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("http://sock-proxy.example.com:1", "sock-proxy"),
        ("http://sock-proxy.example.com:1", "SOCK-PROXY"),
        ("http://sock-proxy.example.com:1", "sock-proxy.example.com"),
        ("http://SOCK-PROXY:1", "sock-proxy"),
        ("http://192.0.2.20:1", "192.0.2.20"),
    ],
)
@pytest.mark.parametrize("key", ["restartable", "safe_to_bounce"])
def test_the_instances_own_proxy_is_no_restart_target_and_is_named(
    url: str, name: str, key: str
) -> None:
    listed = {"restartable": ["sonarr"], "safe_to_bounce": ["sonarr"]}
    listed[key] = [name, "sonarr"]
    if key == "safe_to_bounce":
        listed["restartable"] = [name, "sonarr"]
    document = {
        "instances": [{"kind": "docker", "name": "main", "url": url}],
        "writes": {"docker": {"main": listed}},
    }
    schema = KindSchema("docker", frozenset(), frozenset(), _NoOptions)
    config = parse_config(document, kinds={"docker": schema}, tools=frozenset())
    settings = resolve(config.writes, config.instances, ACTIONS)
    restarts = settings.docker["main"]
    assert restarts.restartable == restarts.safe_to_bounce == frozenset({"sonarr"})
    assert (
        f"writes.docker.main.{key}: names the instance's own proxy, never restarted"
        in settings.problems
    )


def test_the_people_settings() -> None:
    settings = read(
        {
            "acting_user": {"main": 7, "spare": True},
            "notify_confirm": {"main": "model", "spare": "maybe"},
            "person_clients": ["a-client"],
            "limits": {"preview_minutes": 30, "elicit_seconds": 10, "min_person_ms": 500},
        }
    )
    assert settings.acting_user == {"main": 7}
    assert settings.notify_model == {"main"}
    assert settings.person_clients == {"a-client"}
    assert (settings.preview_minutes, settings.elicit_seconds, settings.min_person_ms) == (
        30,
        10,
        500,
    )
    assert len(settings.problems) == 2


@pytest.mark.parametrize(
    ("key", "value", "used"),
    [
        ("preview_minutes", 0, 5),
        ("preview_minutes", 31, 5),
        ("preview_minutes", "10", 5),
        ("elicit_seconds", 9, 90),
        ("elicit_seconds", 301, 90),
        ("min_person_ms", -1, 1500),
        ("min_person_ms", 0, 1500),
        ("min_person_ms", 499, 1500),
        ("min_person_ms", True, 1500),
        ("min_person_ms", 600_001, 1500),
    ],
)
def test_a_timer_out_of_bounds_keeps_its_default(key: str, value: object, used: int) -> None:
    settings = read({"limits": {key: value}})
    assert getattr(settings, key) == used
    assert settings.problems


@pytest.mark.parametrize(
    ("value", "used"),
    [(30, 30), (3650, 3650), (29, 3650), (3651, 3650), ("forever", 3650), (None, 3650)],
)
def test_retention_that_cannot_be_read_keeps_the_records(value: object, used: int) -> None:
    assert read({"journal_retention_days": value}).journal_retention_days == used


@pytest.mark.parametrize("value", ["no", [1], {"a": 1}, [""]])
def test_person_clients_that_cannot_be_read_trust_nobody(value: object) -> None:
    assert read({"person_clients": value}).person_clients == frozenset()


def test_the_limits_are_handed_on_as_written_and_as_a_copy() -> None:
    raw = {"limits": {"local": {"per_hour": "off"}, "bulk_max": 25, "pause_minutes": 5}}
    settings = read(raw)
    assert settings.limits == raw["limits"]
    assert settings.problems == ()
    raw["limits"]["local"]["per_hour"] = 1  # type: ignore[index]
    assert settings.policy()["writes.limits.local.per_hour"] == "off"
    assert read({"limits": {"destructiv": {}}}).problems


def test_every_setting_is_part_of_what_a_record_compares() -> None:
    raw = {
        **ON,
        "confirmers": {"fakearr_set_flag": "person"},
        "tags": {"allowed": ["b", "a"], "protected": ["c"]},
        "docker": {"main": {"restartable": ["x"], "safe_to_bounce": ["x"], "essential": ["y"]}},
        "acting_user": {"main": 7},
        "notify_confirm": {"main": "model"},
        "person_clients": ["z"],
        "journal_retention_days": 30,
        "limits": {
            "local": {"per_hour": 1},
            "cooldown_minutes": datetime.date(2000, 1, 1),
            "preview_minutes": 6,
            "elicit_seconds": 20,
            "min_person_ms": 501,
        },
    }
    assert read(raw).policy() == {
        "writes.enabled": True,
        "writes.instances.main.local": True,
        "writes.instances.main.actions.fakearr_set_flag": True,
        "writes.confirmers.fakearr_set_flag": "person",
        "writes.tags.allowed": ["a", "b"],
        "writes.tags.protected": ["c"],
        "writes.docker.main.restartable": ["x"],
        "writes.docker.main.safe_to_bounce": ["x"],
        "writes.docker.main.essential": ["y"],
        "writes.acting_user.main": 7,
        "writes.notify_confirm.main": "model",
        "writes.person_clients": ["z"],
        "writes.journal_retention_days": 30,
        "writes.limits.local.per_hour": 1,
        "writes.limits.cooldown_minutes": "cannot be read",
        "writes.limits.preview_minutes": 6,
        "writes.limits.elicit_seconds": 20,
        "writes.limits.min_person_ms": 501,
        "writes.instance_is.main": read(raw).targets["main"],
    }


def test_the_resolver_never_lists_the_instances_own_proxy() -> None:
    restarts = docker(
        restartable=["sock-proxy", "Sock-Proxy.example.com", "sonarr"],
        safe_to_bounce=["sock-proxy"],
    ).docker["main"]
    assert restarts.restartable == frozenset({"sonarr"})
    assert restarts.safe_to_bounce == frozenset()
