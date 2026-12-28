"""The free places added for lists and names: a second list of numbers in a JSON body, a list of
names that a form sends as one value with commas, and a container's name in a path. Each is as
closed as the places before it: no key, value or name that means every item gets in."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest

from mcparr.outbound.rules import BodyKind, RequestNotAllowed
from mcparr.writes.wrules import (
    Flag,
    IdList,
    Names,
    Numbers,
    RoundTripRule,
    Text,
    WholeNumber,
    WriteList,
    WriteRule,
    build_write_request,
)

BASE = "http://192.0.2.10:8989"
HASH = "0123456789abcdef0123456789abcdef01234567"

EDIT_TAGS = WriteRule(
    name="tags",
    method="PUT",
    path="/api/v3/series/editor",
    body=BodyKind.JSON,
    ids=IdList("seriesIds", cap=1),
    free_body={"tags": Numbers(cap=3)},
    fixed_body={"applyTags": "add"},
)
ADD_TAGS = WriteRule(
    name="add_tags",
    method="POST",
    path="/api/v2/torrents/addTags",
    body=BodyKind.FORM,
    free_body={"hashes": Text("[0-9a-f]{40}"), "tags": Names(r"[^\x00]+", cap=3)},
)
RESTART = WriteRule(name="restart", method="POST", path="/containers/{name:container}/restart")
RULES = WriteList("fake", (EDIT_TAGS, ADD_TAGS, RESTART))


def built(rule: str, **kwargs: Any) -> httpx.Request:
    return build_write_request(RULES, rule, BASE, **kwargs)


def refused(rule: str, **kwargs: Any) -> None:
    with pytest.raises(RequestNotAllowed):
        built(rule, **kwargs)


# --- a second list of numbers ---------------------------------------------------------------------


def test_the_editor_takes_its_ids_and_a_second_list() -> None:
    request = built("tags", body={"seriesIds": [1], "tags": [2, 3, 4]})
    assert request.content == b'{"applyTags":"add","seriesIds":[1],"tags":[2,3,4]}'


@pytest.mark.parametrize(
    "tags", [[], [1, 2, 3, 4], [1, 1], [0], [-1], [True], ["2"], [2.0], ["all"], 2, None, [[2]]]
)
def test_a_second_list_of_anything_else_is_refused(tags: Any) -> None:
    refused("tags", body={"seriesIds": [1], "tags": tags})


def test_the_second_list_cannot_be_left_out() -> None:
    refused("tags", body={"seriesIds": [1]})


@pytest.mark.parametrize("cap", [0, 101, 2.0, True])
def test_a_list_of_numbers_has_a_cap(cap: Any) -> None:
    with pytest.raises(ValueError, match="cap"):
        Numbers(cap)


# --- names in a form ------------------------------------------------------------------------------


def test_names_go_as_one_value_that_the_serializer_encodes() -> None:
    request = built("add_tags", body={"hashes": HASH, "tags": ["a b", "x&y=1", "50%"]})
    assert dict(parse_qsl(request.content.decode())) == {"hashes": HASH, "tags": "a b,x&y=1,50%"}
    assert b"x%26y%3D1" in request.content


@pytest.mark.parametrize(
    "tags",
    [
        [],
        ["a", "b", "c", "d"],
        [""],
        ["a", ""],
        ["a,b"],
        ["all"],
        ["ALL"],
        ["*"],
        ["a*"],
        [" a"],
        ["a "],
        ["a\nb"],
        ["a", "A"],
        [1],
        "a,b",
        "a",
        None,
        ["x" * 129],
        # Characters that do not show.
        ["\ufe0f"],
        ["all\ufe0f"],
        ["\u3164"],
        ["a\u115f"],
        ["\u034f"],
        ["\u2800"],
    ],
)
def test_names_that_could_mean_something_else_are_refused(tags: Any) -> None:
    refused("add_tags", body={"hashes": HASH, "tags": tags})


def test_each_name_is_held_to_the_pattern() -> None:
    rule = WriteRule(
        name="plain",
        method="POST",
        path="/api/v2/torrents/addTags",
        body=BodyKind.FORM,
        free_body={"tags": Names("[a-z]+")},
    )
    listed = WriteList("fake", (rule,))
    build_write_request(listed, "plain", BASE, body={"tags": ["ab", "cd"]})
    with pytest.raises(RequestNotAllowed):
        build_write_request(listed, "plain", BASE, body={"tags": ["ab", "c d"]})


@pytest.mark.parametrize("sent", [b"tags=a%2C%2Cb", b"tags=all", b"tags=a%2Call", b"tags="])
def test_a_form_changed_on_the_way_is_off_its_rule(sent: bytes) -> None:
    request = httpx.Request(
        "POST",
        f"{BASE}/api/v2/torrents/addTags",
        content=b"hashes=" + HASH.encode() + b"&" + sent,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    with pytest.raises(RequestNotAllowed):
        RULES.check("add_tags", request)


# --- where the new places may stand ---------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": BodyKind.FORM, "free_body": {"tags": Numbers()}},
        {"body": BodyKind.JSON, "free_body": {"tags": Names("a")}},
        {"free_query": {"tags": Numbers()}},
        {"free_query": {"tags": Names("a")}},
        # The keys and the values that no rule names stay refused beside them.
        {"body": BodyKind.FORM, "free_body": {"deleteFiles": Names("a")}},
        {"body": BodyKind.JSON, "free_body": {"moveFiles": Numbers()}},
        {"body": BodyKind.JSON, "free_body": {"path": Numbers()}},
        {"body": BodyKind.JSON, "free_body": {"searchNow": Numbers()}},
        {
            "body": BodyKind.JSON,
            "fixed_body": {"applyTags": "replace"},
            "free_body": {"tags": Numbers()},
        },
    ],
)
def test_a_place_where_it_does_not_belong_cannot_be_built(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"^bad: "):
        WriteRule(name="bad", method="POST", path="/api/v3/item", **kwargs)


@pytest.mark.parametrize("key", ["applyTags", "hashes"])
def test_a_list_cannot_fill_a_key_that_takes_one_known_value(key: str) -> None:
    rule = WriteRule(
        name="odd",
        method="POST",
        path="/api/v3/item",
        body=BodyKind.JSON,
        free_body={key: Numbers()},
    )
    with pytest.raises(RequestNotAllowed):
        build_write_request(WriteList("fake", (rule,)), "odd", BASE, body={key: [1]})


def test_a_command_still_names_what_it_acts_on_by_its_ids() -> None:
    with pytest.raises(ValueError, match="by ids"):
        WriteRule(
            name="search",
            method="POST",
            path="/api/v3/command",
            body=BodyKind.JSON,
            fixed_body={"name": "RefreshSeries"},
            free_body={"seriesIds": Numbers()},
        )


# --- a container's name ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["app", "my-app_1.2", "A", "db", "cafe", "deadbeef0000a", "0123456789ab-x", "x" * 128]
)
def test_a_containers_name_is_one_path_segment(name: str) -> None:
    request = built("restart", path={"name": name})
    assert str(request.url) == f"{BASE}/containers/{name}/restart"


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        ".hidden",
        "-x",
        "_x",
        "a/b",
        "a\\b",
        "a b",
        "a?b",
        "a#b",
        "a%2e",
        "all",
        "*",
        "x" * 129,
        "0123456789ab",
        "0123456789AB",
        "f" * 64,
        1,
        None,
    ],
)
def test_no_other_text_is_a_containers_name(name: Any) -> None:
    # What cannot be one path segment at all is turned away by the encoder, before the rule.
    with pytest.raises((RequestNotAllowed, ValueError)):
        built("restart", path={"name": name})


@pytest.mark.parametrize("segment", ["0123456789ab", "..", "a%20b", "all"])
def test_a_path_changed_on_the_way_is_off_its_rule(segment: str) -> None:
    request = httpx.Request("POST", BASE)
    request.url = httpx.URL(BASE).copy_with(raw_path=f"/containers/{segment}/restart".encode())
    with pytest.raises(RequestNotAllowed):
        RULES.check("restart", request)


def test_a_delete_is_not_named_by_a_containers_name() -> None:
    with pytest.raises(ValueError, match="by its id"):
        WriteRule(name="remove", method="DELETE", path="/containers/{name:container}")


def test_a_round_trip_still_ends_in_a_number() -> None:
    with pytest.raises(ValueError, match="ends in"):
        RoundTripRule(
            name="round",
            method="PUT",
            path="/containers/{id:container}",
            changes=frozenset({"monitored"}),
        )


def test_a_rule_that_did_not_ask_for_a_name_takes_none() -> None:
    rule = WriteRule(
        name="one",
        method="POST",
        path="/containers/{id:int}/restart",
        free_query={"t": WholeNumber(1), "f": Flag()},
    )
    with pytest.raises(RequestNotAllowed):
        build_write_request(
            WriteList("fake", (rule,)), "one", BASE, path={"id": "app"}, query={"t": 1, "f": True}
        )
