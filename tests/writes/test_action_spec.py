"""The spec of an action, and the plan it makes."""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
import pickle
from collections.abc import Callable
from typing import Any

import pytest

from mcparr.outbound.rules import RequestRule
from mcparr.writes import shipped
from mcparr.writes.classes import ActionClass, Audience, Confirmer, Effect
from mcparr.writes.spec import ActionSpecError, Change, OwnerSetting, Plan, Raw, Target
from mcparr.writes.token import Unencodable, fingerprint
from writes.action_fixtures import WriteRuleStub, action

NOTIFY = frozenset({Effect.NOTIFY})


class Effects(frozenset[Effect]):
    pass


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"cls": ActionClass.DESTRUCTIVE, "confirmer": Confirmer.MODEL}, "destructive"),
        ({"effects": frozenset({Effect.DATA_LOSS})}, "lose data"),
        ({"effects": NOTIFY}, "other people"),
        ({"effects": NOTIFY, "confirmer": Confirmer.MODEL}, "other people"),
        ({"effects": NOTIFY, "audience": Audience.REQUESTER}, "other people"),
        ({"effects": NOTIFY, "audience": Audience.ADMINS}, "other people"),
        ({"effects": NOTIFY, "audience": Audience.OTHERS}, "other people"),
        ({"audience": Audience.APP_CHANNELS}, "only with the NOTIFY"),
    ],
)
def test_a_spec_weaker_than_allowed_is_refused(changed: dict[str, Any], why: str) -> None:
    with pytest.raises(ActionSpecError, match=why):
        action(**changed)


def test_a_spec_cannot_be_weakened_by_a_copy() -> None:
    spec = action(cls=ActionClass.DESTRUCTIVE)
    with pytest.raises(ActionSpecError):
        dataclasses.replace(spec, confirmer=Confirmer.MODEL)


@pytest.mark.parametrize(
    ("changed", "confirmed_by"),
    [
        ({}, Confirmer.MODEL),
        ({"cls": ActionClass.INDEXER}, Confirmer.MODEL),
        ({"cls": ActionClass.DESTRUCTIVE}, Confirmer.PERSON),
        ({"confirmer": Confirmer.PERSON}, Confirmer.PERSON),
        ({"effects": NOTIFY, "confirmer": Confirmer.PERSON}, Confirmer.PERSON),
        ({"effects": NOTIFY, "audience": Audience.APP_CHANNELS}, Confirmer.MODEL),
        (
            {"effects": frozenset({Effect.DATA_LOSS}), "confirmer": Confirmer.PERSON},
            Confirmer.PERSON,
        ),
    ],
)
def test_who_confirms(changed: dict[str, Any], confirmed_by: Confirmer) -> None:
    assert action(**changed).confirmed_by is confirmed_by


@pytest.mark.parametrize(
    "changed",
    [
        {"cls": "local"},
        {"cls": None},
        {"effects": {Effect.SEARCH}},
        {"effects": Effects()},
        {"effects": frozenset({"notify"})},
        {"confirmer": "model"},
        {"audience": "app_channels", "effects": NOTIFY, "confirmer": Confirmer.PERSON},
        {"targets_torrent": None},
        {"owner_settings": {OwnerSetting.TAGS}},
        {"owner_settings": frozenset({"tags"})},
    ],
)
def test_an_unknown_value_is_refused(changed: dict[str, Any]) -> None:
    with pytest.raises(ActionSpecError):
        action(**changed)


@pytest.mark.parametrize(
    ("rules", "why"),
    [
        ((WriteRuleStub(method="GET"),), "POST, PUT, PATCH or DELETE"),
        ((WriteRuleStub(method="put"),), "POST, PUT, PATCH or DELETE"),
        ((RequestRule("search", "POST", "/api/v3/thing"),), "rule for reading"),
        ((WriteRuleStub(), WriteRuleStub(method="DELETE")), "one name"),
    ],
)
def test_a_write_rule_writes(rules: tuple[Any, ...], why: str) -> None:
    with pytest.raises(ActionSpecError, match=why):
        action(write_rules=rules)


class Name(str):
    pass


class Rules(tuple[Any, ...]):
    pass


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"plan_reads": ["item"]}, "plan_reads is a tuple"),
        ({"plan_reads": (name for name in ("item",))}, "plan_reads is a tuple"),
        ({"plan_reads": Rules(("item",))}, "plan_reads is a tuple"),
        ({"plan_reads": "item"}, "plan_reads is a tuple"),
        ({"plan_reads": (Name("item"),)}, "plan_reads is a tuple"),
        ({"plan_reads": (1,)}, "plan_reads is a tuple"),
        ({"write_rules": [WriteRuleStub()]}, "write_rules is a tuple"),
        (
            {"write_rules": (rule for rule in (WriteRuleStub(), WriteRuleStub(method="GET")))},
            "write_rules is a tuple",
        ),
        ({"write_rules": Rules((WriteRuleStub(),))}, "write_rules is a tuple"),
    ],
)
def test_the_rules_are_in_a_plain_tuple(changed: dict[str, Any], why: str) -> None:
    with pytest.raises(ActionSpecError, match=why):
        action(**changed)


SECRET = "value-only-in-the-raw-object"


def plan(**changed: Any) -> Plan:
    values: dict[str, Any] = {
        "target": Target("tvdb:1", "A title"),
        "changes": (Change("monitored", True, False),),
        "facts": {"monitored": True},
        "raw": Raw({"hidden": SECRET}),
    }
    return Plan(**{**values, **changed})


def test_the_raw_object_is_not_in_repr_logs_or_a_dump(caplog: pytest.LogCaptureFixture) -> None:
    made = plan()
    assert made.raw is not None
    assert made.raw.get() == {"hidden": SECRET}
    dumped = dataclasses.asdict(made)
    with caplog.at_level(logging.INFO):
        logging.getLogger("mcparr").info("%s %r %s %r", made, made, made.raw, dumped)
    shown = [repr(made), str(made), repr(made.raw), str(made.raw), f"{made.raw}", repr(dumped)]
    shown += [repr(dataclasses.astuple(made)), repr(copy.deepcopy(made)), caplog.text]
    assert copy.copy(made.raw) is made.raw
    assert not any(SECRET in text for text in shown)
    assert "raw=" not in repr(made)
    with pytest.raises(TypeError):
        json.dumps(dumped, default=vars)
    with pytest.raises(TypeError):
        pickle.dumps(made)


def test_a_raw_object_must_be_wrapped() -> None:
    with pytest.raises(TypeError, match="wrapped"):
        plan(raw={"hidden": SECRET})


def test_a_plan_with_no_change_lists_none() -> None:
    assert plan(changes=(), no_change=True).no_change
    with pytest.raises(ValueError, match="no change"):
        plan(no_change=True)


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"items_word": "Two words"}, "items_word"),
        ({"items_word": ""}, "items_word"),
        ({"refusal_notes": {500: "A note."}}, "refusal_notes"),
        ({"refusal_notes": {403: ""}}, "refusal_notes"),
        ({"unknown_statuses": frozenset({200})}, "unknown_statuses"),
        ({"unknown_statuses": {404}}, "unknown_statuses"),
        ({"meaning_names_audience": True}, "meaning_names_audience"),
        ({"meaning_names_audience": 1}, "meaning_names_audience"),
        ({"own_words": 1}, "own_words"),
    ],
)
def test_what_an_answer_is_worded_by_is_held_to_its_form(changed: dict[str, Any], why: str) -> None:
    with pytest.raises(ActionSpecError, match=why):
        action(**changed)


@pytest.mark.parametrize(
    "change",
    [
        lambda facts: facts.__setitem__("id", 2),
        lambda facts: facts.__delitem__("id"),
        lambda facts: facts.pop("id"),
        lambda facts: facts.popitem(),
        lambda facts: facts.clear(),
        lambda facts: facts.update(id=2),
        lambda facts: facts.setdefault("more", 2),
        lambda facts: facts.__ior__({"id": 2}),
        lambda facts: facts["deep"].__setitem__("one", 2),
        lambda facts: facts["listed"][0].__setitem__("one", 2),
    ],
)
def test_the_facts_of_a_plan_are_read_only(change: Callable[[Any], object]) -> None:
    given: dict[str, Any] = {"id": 1, "deep": {"one": 1}, "listed": [{"one": 1}]}
    made = plan(facts=given)
    with pytest.raises((TypeError, AttributeError)):
        change(made.facts)
    # Nor through what the plan was made from.
    given["listed"].append(2)
    given["deep"]["one"] = 2
    assert made.facts == {"id": 1, "deep": {"one": 1}, "listed": ({"one": 1},)}
    assert copy.deepcopy(made).facts == made.facts
    assert json.loads(json.dumps(made.facts)) == {
        "id": 1,
        "deep": {"one": 1},
        "listed": [{"one": 1}],
    }


def test_every_shipped_action_says_that_its_words_are_its_own() -> None:
    """A value an app gave would otherwise be hidden in them, and the gap would tell it."""
    assert [spec.name for spec in shipped.ACTIONS if not spec.own_words] == []


def test_an_action_does_not_say_by_default_that_its_words_are_its_own() -> None:
    """Without it, what a call declared is looked for in them too."""
    assert action().own_words is False


def test_facts_that_hold_themselves_are_refused_where_they_are_written() -> None:
    listed: list[Any] = []
    listed.append(listed)
    made = plan(facts={"listed": listed})
    with pytest.raises(Unencodable):
        fingerprint(made)


# What an app or a caller wrote: none of it may stand in a sentence that is said to be MCParr's.
SENTINEL = "zzsentinel"
HEX = "5e47" * 16


class Everything(dict[str, Any]):
    """Facts that give ``value`` for every key that ``given`` does not name."""

    def __init__(self, value: object, given: dict[str, Any]) -> None:
        super().__init__(given)
        self.value = value

    def __missing__(self, key: str) -> Any:
        return self.value

    def get(self, key: str, default: Any = None) -> Any:
        return self[key]


def sentinel_plans(name: str) -> list[Plan]:
    """Plans of the action ``name`` with the sentinel wherever an app's or a caller's text can
    stand, one for each way its sentences can go."""
    target = Target(f"{SENTINEL}:1", SENTINEL, SENTINEL)
    made: list[tuple[Target, Change, dict[str, Any]]] = []
    facts: dict[str, Any]
    if name == "docker_restart_container":
        for stop in (None, 10, -1):
            facts = {"name": SENTINEL, "id": HEX, "started": "2030-01-01T00:00:00Z", "stop": stop}
            where = Target(f"container:{SENTINEL}", SENTINEL)
            made.append((where, Change("restarted", False, True), facts))
    elif name == "qbittorrent_change_tags":
        for how, old, new in (("add", (), (SENTINEL,)), ("remove", (SENTINEL,), ())):
            facts = {"hash": HEX[:40], "change": how, "tags": old}
            made.append((target, Change("tags", old, new), facts))
    elif name == "seerr_approve_request":
        for value in (SENTINEL, True, False, None):
            facts = {"type": value, "prevent_search": value}
            made.append((target, Change("approved", False, True), facts))
        each = ({"type": SENTINEL, "prevent_search": False},) * 2
        made.append((target, Change("approved", False, True), {"each": each}))
    else:
        for value in (SENTINEL, True, False, None):
            for after in (SENTINEL, False):
                change = Change(SENTINEL, SENTINEL, after)
                made.append((target, change, Everything(value, {})))
    plans = []
    for where, change, facts in made:
        found = Plan(target=where, changes=(change,), items=(SENTINEL,), facts={})
        object.__setattr__(found, "facts", facts)
        plans.append(found)
    return plans


@pytest.mark.parametrize("spec", shipped.ACTIONS, ids=lambda spec: spec.name)
def test_no_shipped_actions_sentence_holds_what_an_app_or_a_caller_wrote(spec: Any) -> None:
    """``own_words`` says so: such a sentence is not searched for what the call declared."""
    plans = sentinel_plans(spec.name)
    assert plans
    for found in plans:
        for sentence in (spec.meaning(found), spec.phrase(found)):
            assert SENTINEL not in sentence.lower(), sentence
            assert HEX[:12] not in sentence, sentence
