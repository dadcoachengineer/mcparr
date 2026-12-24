"""A rule that pins a JSON-RPC request exactly: its method, its params of any nesting, and only the
named places free, each by type and range or pattern (PRD rule R1)."""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest

from mcparr.outbound.rules import (
    BodyKind,
    FreeInt,
    FreeStr,
    RequestList,
    RequestNotAllowed,
    RequestRule,
    build_request,
)
from mcparr.web.tools import rule_view

BASE = "http://192.0.2.10:9091"
PATH = "/rpc"
FIELDS = ("name", "status", "totalSize")
STATS = ("payload_download_rate", "payload_upload_rate", "dht.dht_nodes")
CONFIG_KEYS = ("max_download_speed", "max_upload_speed")
DIR = FreeStr("path", r"/[A-Za-z0-9_./-]{0,200}")


def rule(name: str, body: dict[str, object], path: str = PATH) -> RequestRule:
    return RequestRule(name, "POST", path, body=BodyKind.JSON, json_body=body)  # type: ignore[arg-type]


LIST = RequestList(
    kind="jsonrpc",
    rules=(
        rule("torrents", {"method": "torrent-get", "arguments": {"fields": list(FIELDS)}}),
        rule("free", {"method": "free-space", "arguments": {"path": DIR}}),
        rule("version", {"method": "session-get", "arguments": {"fields": ["version"]}}),
        rule("groups", {"method": "listgroups", "params": [0]}, "/jsonrpc"),
        rule("log", {"method": "log", "params": [0, FreeInt("count", 1, 500)]}, "/jsonrpc"),
        rule("history", {"method": "history", "params": [False]}, "/jsonrpc"),
        rule("status", {"method": "status", "params": []}, "/jsonrpc"),
        rule(
            "deluge_torrents",
            {"method": "core.get_torrents_status", "params": [{}, list(STATS)], "id": 1},
            "/json",
        ),
        rule(
            "deluge_config",
            {"method": "core.get_config_values", "params": [list(CONFIG_KEYS)], "id": 1},
            "/json",
        ),
    ),
)


def send(body: object, path: str = PATH, content_type: str = "application/json") -> httpx.Request:
    content = body if isinstance(body, bytes | str) else json.dumps(body)
    return httpx.Request(
        "POST", f"{BASE}{path}", content=content, headers={"content-type": content_type}
    )


def allowed(body: object, path: str = PATH) -> str:
    return LIST.match(send(body, path)).name


def refused(body: object, path: str = PATH, **kwargs: str) -> None:
    with pytest.raises(RequestNotAllowed):
        LIST.match(send(body, path, **kwargs))


# --- what is allowed ---------------------------------------------------------------------------


def test_each_pinned_request_is_allowed_as_pinned() -> None:
    assert allowed({"method": "torrent-get", "arguments": {"fields": list(FIELDS)}}) == "torrents"
    assert allowed({"method": "session-get", "arguments": {"fields": ["version"]}}) == "version"
    assert allowed({"method": "listgroups", "params": [0]}, "/jsonrpc") == "groups"
    assert allowed({"method": "history", "params": [False]}, "/jsonrpc") == "history"
    assert allowed({"method": "status", "params": []}, "/jsonrpc") == "status"
    deluge = {"method": "core.get_torrents_status", "params": [{}, list(STATS)], "id": 1}
    assert allowed(deluge, "/json") == "deluge_torrents"
    config = {"method": "core.get_config_values", "params": [list(CONFIG_KEYS)], "id": 1}
    assert allowed(config, "/json") == "deluge_config"


def test_several_rules_share_a_path_and_the_body_tells_them_apart() -> None:
    assert allowed({"method": "free-space", "arguments": {"path": "/data/x"}}) == "free"
    assert allowed({"method": "session-get", "arguments": {"fields": ["version"]}}) == "version"
    assert allowed({"method": "torrent-get", "arguments": {"fields": list(FIELDS)}}) == "torrents"


def test_the_order_of_keys_does_not_matter_and_the_order_of_an_array_does() -> None:
    assert allowed({"arguments": {"fields": list(FIELDS)}, "method": "torrent-get"}) == "torrents"
    refused({"method": "torrent-get", "arguments": {"fields": list(reversed(FIELDS))}})


def test_a_free_whole_number_and_a_free_string_are_taken_within_their_limits() -> None:
    for count in (1, 250, 500):
        assert allowed({"method": "log", "params": [0, count]}, "/jsonrpc") == "log"
    for path in ("/", "/data", "/mnt/media-1/dl", "/" + "a" * 200):
        assert allowed({"method": "free-space", "arguments": {"path": path}}) == "free"


def test_the_content_type_may_carry_a_charset() -> None:
    request = send(
        {"method": "listgroups", "params": [0]}, "/jsonrpc", "application/json; charset=utf-8"
    )
    assert LIST.match(request).name == "groups"


# --- what is refused ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"method": "torrent-remove", "arguments": {"fields": list(FIELDS)}},
        {"method": "torrent-get ", "arguments": {"fields": list(FIELDS)}},
        {"method": "Torrent-Get", "arguments": {"fields": list(FIELDS)}},
        {"arguments": {"fields": list(FIELDS)}},
        {"method": ["torrent-get"], "arguments": {"fields": list(FIELDS)}},
        {"method": "torrent-get", "arguments": {"fields": list(FIELDS)}, "tag": 1},
        {"method": "torrent-get", "arguments": {"fields": list(FIELDS), "ids": [1]}},
        {"method": "torrent-get", "arguments": {"fields": [*FIELDS, "downloadDir"]}},
        {"method": "torrent-get", "arguments": {"fields": list(FIELDS)[:2]}},
        {"method": "torrent-get", "arguments": {"fields": ["name", "status", "totalSizes"]}},
        {"method": "torrent-get", "arguments": {"fields": []}},
        {"method": "torrent-get", "arguments": {"fields": {"name": 1}}},
        {"method": "torrent-get", "arguments": {}},
        {"method": "torrent-get", "arguments": None},
        {"method": "torrent-get"},
        {"method": "torrent-get", "arguments": [{"fields": list(FIELDS)}]},
        {},
        [],
        None,
        "torrent-get",
        1,
    ],
)
def test_anything_not_pinned_or_named_is_refused(body: object) -> None:
    refused(body)


@pytest.mark.parametrize(
    "body",
    [
        {"method": "listgroups", "params": [0, 0]},
        {"method": "listgroups", "params": []},
        {"method": "listgroups", "params": [1]},
        {"method": "listgroups", "params": [0.0]},
        {"method": "listgroups", "params": [False]},
        {"method": "listgroups", "params": ["0"]},
        {"method": "listgroups", "params": [[0]]},
        {"method": "listgroups", "params": [None]},
        {"method": "listgroups", "params": {"0": 0}},
        {"method": "listgroups", "params": 0},
        {"method": "listgroups"},
        {"method": "listgroups", "params": [0], "id": 1},
        {"method": "listgroups", "params": [0], "jsonrpc": "2.0"},
        {"method": "editqueue", "params": [0]},
    ],
)
def test_a_pinned_array_takes_no_other_length_type_or_value(body: object) -> None:
    refused(body, "/jsonrpc")


@pytest.mark.parametrize("wrong", [1, 0, "false", "true", None, [False], 0.0, 1.0])
def test_one_is_not_true_and_zero_is_not_false(wrong: object) -> None:
    refused({"method": "history", "params": [wrong]}, "/jsonrpc")
    allowed({"method": "history", "params": [False]}, "/jsonrpc")


@pytest.mark.parametrize("wrong", [True, False, 1, 0.0, -0.0, "0", None, [0], {}])
def test_zero_is_not_false_nor_0_0_nor_a_string(wrong: object) -> None:
    refused({"method": "listgroups", "params": [wrong]}, "/jsonrpc")


@pytest.mark.parametrize(
    "body",
    [
        {"method": "core.get_torrents_status", "params": [{}, list(STATS)]},
        {"method": "core.get_torrents_status", "params": [{}, list(STATS)], "id": 2},
        {"method": "core.get_torrents_status", "params": [{}, list(STATS)], "id": True},
        {"method": "core.get_torrents_status", "params": [{}, list(STATS)], "id": 1.0},
        {"method": "core.get_torrents_status", "params": [{}, list(STATS)], "id": "1"},
        {
            "method": "core.get_torrents_status",
            "params": [{"state": "Active"}, list(STATS)],
            "id": 1,
        },
        {"method": "core.get_torrents_status", "params": [[], list(STATS)], "id": 1},
        {"method": "core.get_torrents_status", "params": [{}, [*STATS, "trackers"]], "id": 1},
        {"method": "core.get_torrents_status", "params": [{}, list(STATS)[:-1]], "id": 1},
        {"method": "core.get_torrents_status", "params": [{}, list(STATS), 1], "id": 1},
        {"method": "core.get_torrents_status", "params": [list(STATS)], "id": 1},
        {"method": "core.get_torrents_status", "params": [{}, "payload_download_rate"], "id": 1},
        {"method": "core.get_torrents_status", "params": [[{}], list(STATS)], "id": 1},
        {"method": "core.get_config", "params": [], "id": 1},
        {"method": "core.get_config_values", "params": [["proxy"]], "id": 1},
        {"method": "core.get_config_values", "params": [["max_download_speed"]], "id": 1},
        {"method": "core.get_config_values", "params": [list(CONFIG_KEYS), []], "id": 1},
    ],
)
def test_nested_params_are_pinned_all_the_way_down(body: object) -> None:
    refused(body, "/json")


@pytest.mark.parametrize("count", [0, 501, -1, 10**9, 2.5, 5.0, True, False, "5", None, [5], {}])
def test_a_free_whole_number_refuses_what_is_outside_its_type_or_range(count: object) -> None:
    refused({"method": "log", "params": [0, count]}, "/jsonrpc")


@pytest.mark.parametrize(
    "path",
    [
        "data",
        "",
        "/data\n",
        "\n/data",
        "/data ",
        "/da ta",
        "/data?x=1",
        "/data;rm",
        "/" + "a" * 201,
        5,
        None,
        True,
        ["/data"],
        {"path": "/data"},
    ],
)
def test_a_free_string_refuses_what_its_pattern_or_type_does_not_take(path: object) -> None:
    refused({"method": "free-space", "arguments": {"path": path}})


def test_a_free_place_cannot_be_given_twice_or_with_another_key_beside_it() -> None:
    refused({"method": "free-space", "arguments": {"path": "/a", "extra": "/b"}})
    refused({"method": "free-space", "arguments": {}})
    refused({"method": "free-space", "arguments": {"path": "/a"}, "path": "/b"})
    refused({"method": "log", "params": [0]}, "/jsonrpc")
    refused({"method": "log", "params": [0, 5, 6]}, "/jsonrpc")
    refused({"method": "log", "params": [1, 5]}, "/jsonrpc")


@pytest.mark.parametrize(
    "raw",
    [
        '{"method":"listgroups","method":"listgroups","params":[0]}',
        '{"method":"listgroups","params":[0],"params":[0]}',
        '{"method":"free-space","arguments":{"path":"/a","path":"/b"}}',
        '{"method":"listgroups","params":[NaN]}',
        '{"method":"listgroups","params":[0],"x":Infinity}',
        '{"method":"listgroups","params":[0]} {"method":"listgroups","params":[0]}',
        '{"method":"listgroups","params":[0]}x',
        '{"method":"listgroups","params":[0],}',
        "",
        "{",
        "\ufeff" + '{"method":"listgroups","params":[0]}',
    ],
)
def test_a_body_with_a_duplicate_key_a_constant_or_junk_is_refused(raw: str) -> None:
    refused(raw, "/jsonrpc")


@pytest.mark.parametrize(
    "encoded",
    [
        '{"method":"listgroups","params":[0]}'.encode("utf-16"),
        '{"method":"listgroups","params":[0]}'.encode("utf-32"),
        b"\xef\xbb\xbf" + b'{"method":"listgroups","params":[0]}',
        b'{"method":"listgroups","params":[0]}\xff',
    ],
)
def test_a_body_that_is_not_strict_utf_8_is_refused(encoded: bytes) -> None:
    refused(encoded, "/jsonrpc")


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", ""])
def test_the_body_must_be_declared_as_json(content_type: str) -> None:
    refused({"method": "listgroups", "params": [0]}, "/jsonrpc", content_type=content_type)


def test_the_method_and_the_path_are_part_of_the_pin() -> None:
    body = {"method": "listgroups", "params": [0]}
    with pytest.raises(RequestNotAllowed):
        LIST.match(httpx.Request("GET", f"{BASE}/jsonrpc"))
    with pytest.raises(RequestNotAllowed):
        LIST.match(
            httpx.Request(
                "PUT",
                f"{BASE}/jsonrpc",
                content=json.dumps(body),
                headers={"content-type": "application/json"},
            )
        )
    refused(body, "/other")
    refused(body, "/jsonrpc/")
    refused(body, PATH)  # the rules of /rpc do not take this method


def test_a_deeply_nested_body_is_refused_not_a_crash() -> None:
    refused("[" * 100_000 + "]" * 100_000, "/jsonrpc")
    refused('{"method":"listgroups","params":' + "[" * 5000 + "0" + "]" * 5000 + "}", "/jsonrpc")


def test_a_list_narrowed_to_one_rule_refuses_the_body_of_another_on_the_same_path() -> None:
    narrowed = dataclasses.replace(LIST, rules=tuple(r for r in LIST.rules if r.name == "version"))
    assert narrowed.match(send({"method": "session-get", "arguments": {"fields": ["version"]}}))
    with pytest.raises(RequestNotAllowed):
        narrowed.match(send({"method": "torrent-get", "arguments": {"fields": list(FIELDS)}}))


# --- building ----------------------------------------------------------------------------------


def test_a_pinned_request_is_built_exactly_and_matches_its_own_rule() -> None:
    request = build_request(LIST, "torrents", BASE)
    assert request.content == (
        b'{"method":"torrent-get","arguments":{"fields":["name","status","totalSize"]}}'
    )
    assert request.headers["content-type"] == "application/json"
    assert LIST.match(request).name == "torrents"
    deluge = build_request(LIST, "deluge_torrents", BASE)
    assert json.loads(deluge.content) == {
        "method": "core.get_torrents_status",
        "params": [{}, list(STATS)],
        "id": 1,
    }
    assert LIST.match(deluge).name == "deluge_torrents"
    history = build_request(LIST, "history", BASE)
    assert history.content == b'{"method":"history","params":[false]}'


def test_free_places_are_filled_by_name() -> None:
    request = build_request(LIST, "log", BASE, body={"count": 25})
    assert request.content == b'{"method":"log","params":[0,25]}'
    request = build_request(LIST, "free", BASE, body={"path": "/data/dl"})
    assert json.loads(request.content) == {
        "method": "free-space",
        "arguments": {"path": "/data/dl"},
    }


def test_a_path_with_quotes_and_unicode_stays_one_json_string() -> None:
    ok = FreeStr("path", r"[^\x00-\x1f]{1,64}")
    one = RequestList("x", (rule("p", {"method": "m", "params": [ok]}),))
    value = '/a","method":"torrent-remove\\ \u00e9'
    request = build_request(one, "p", BASE, body={"path": value})
    assert json.loads(request.content) == {"method": "m", "params": [value]}


@pytest.mark.parametrize(
    "arg",
    [
        {"count": 0},
        {"count": 501},
        {"count": True},
        {"count": 1.5},
        {"count": "5"},
        {"count": None},
    ],
)
def test_a_free_whole_number_out_of_its_type_or_range_is_not_built(arg: dict[str, object]) -> None:
    with pytest.raises(RequestNotAllowed):
        build_request(LIST, "log", BASE, body=arg)  # type: ignore[arg-type]


@pytest.mark.parametrize("path", ["data", "/a b", "/" + "a" * 201, "/x\n", "", 5])
def test_a_free_string_out_of_its_pattern_is_not_built(path: object) -> None:
    with pytest.raises(RequestNotAllowed):
        build_request(LIST, "free", BASE, body={"path": path})  # type: ignore[dict-item]


def test_the_free_places_are_all_and_only_those_the_rule_names() -> None:
    with pytest.raises(ValueError, match="needs body arguments"):
        build_request(LIST, "log", BASE)
    with pytest.raises(ValueError, match="needs body arguments"):
        build_request(LIST, "free", BASE, body={})
    with pytest.raises(ValueError, match="does not take"):
        build_request(LIST, "log", BASE, body={"count": 5, "method": "editqueue"})
    with pytest.raises(ValueError, match="does not take"):
        build_request(LIST, "torrents", BASE, body={"method": "torrent-remove"})
    with pytest.raises(ValueError, match="does not take"):
        build_request(LIST, "torrents", BASE, body={"arguments.fields": "x"})
    with pytest.raises(ValueError, match="does not take"):
        build_request(LIST, "history", BASE, query={"x": 1}, body={"x": 1})


def test_a_pinned_body_is_a_rule_of_its_own_and_not_a_flat_key() -> None:
    assert LIST.rule("log").free_places == frozenset({"count"})
    assert LIST.rule("torrents").free_places == frozenset()


# --- the rules themselves ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"json_body": {}}, "non-empty object"),
        ({"json_body": {"a": 1}, "fixed_body": {"b": 1}}, "no other body key"),
        ({"json_body": {"a": 1}, "free_body": frozenset({"b"})}, "no other body key"),
        ({"json_body": {"a": 1}, "empty_arrays": frozenset({"b"})}, "no other body key"),
        ({"json_body": {"a": 1}, "body": BodyKind.FORM}, "needs a JSON body"),
        ({"json_body": {"a": 1}, "body": BodyKind.NONE}, "needs a JSON body"),
        ({"json_body": [1]}, "non-empty object"),
        ({"json_body": {"a": {1, 2}}}, "not JSON"),
        ({"json_body": {"a": object()}}, "not JSON"),
        ({"json_body": {"a": float("nan")}}, "not finite"),
        ({"json_body": {"a": float("inf")}}, "not finite"),
        ({"json_body": {1: "a"}}, "not a string"),
        ({"json_body": {"a": [FreeInt("n", 0, 1), FreeInt("n", 0, 1)]}}, "stands twice"),
        ({"json_body": {"a": {"b": {"c": {"d": [[[[[[[[[[[[[[[[[1]]]]]]]]]]]]]]]]]}}}}}, "deeply"),
    ],
)
def test_a_pinned_body_is_checked_when_the_rule_is_made(
    kwargs: dict[str, object], message: str
) -> None:
    base: dict[str, object] = {"body": BodyKind.JSON}
    with pytest.raises(ValueError, match=message):
        RequestRule("r", "POST", "/rpc", **{**base, **kwargs})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "make",
    [
        lambda: FreeInt("Count", 0, 1),
        lambda: FreeInt("", 0, 1),
        lambda: FreeInt("a.b", 0, 1),
        lambda: FreeInt("n", 5, 1),
        lambda: FreeInt("n", True, 5),
        lambda: FreeInt("n", 0, 2**60),
        lambda: FreeInt("n", 0.5, 1),  # type: ignore[arg-type]
        lambda: FreeStr("Path", "a"),
        lambda: FreeStr("p", "("),
        lambda: FreeStr("p", "a", max_length=0),
        lambda: FreeStr("p", "a", max_length=100_000),
        lambda: FreeStr("p", "a", max_length=True),
    ],
)
def test_a_free_place_is_checked_when_it_is_made(make: object) -> None:
    with pytest.raises(ValueError, match=r"\S"):
        make()  # type: ignore[operator]


def test_a_pinned_body_is_frozen() -> None:
    pinned: dict[str, object] = {"method": "m", "params": [[1, 2], {"a": True}]}
    made = rule("r", pinned)
    pinned["params"] = ["changed"]
    assert made.json_body is not None
    assert made.json_body["params"] == (((1, 2)), {"a": True})
    with pytest.raises(TypeError):
        made.json_body["method"] = "x"  # type: ignore[index]


def test_the_rule_view_shows_the_pin_and_each_free_place() -> None:
    view = rule_view("jsonrpc", LIST.rule("log"), frozenset())
    assert view["json_body"] == {
        "method": "log",
        "params": [
            0,
            {"free": "count", "type": "integer", "minimum": 1, "maximum": 500},
        ],
    }
    view = rule_view("jsonrpc", LIST.rule("free"), frozenset())
    assert view["json_body"]["arguments"]["path"]["pattern"] == DIR.pattern
    assert rule_view("jsonrpc", LIST.rule("history"), frozenset())["json_body"] == {
        "method": "history",
        "params": [False],
    }


def test_a_free_string_is_cut_at_its_own_length_even_where_the_pattern_allows_more() -> None:
    short = RequestList("x", (rule("p", {"method": "m", "params": [FreeStr("s", r".*", 5)]}),))
    for value in ("", "abcde"):
        assert build_request(short, "p", BASE, body={"s": value})
    with pytest.raises(RequestNotAllowed):
        build_request(short, "p", BASE, body={"s": "abcdef"})
    assert short.match(send({"method": "m", "params": ["abcde"]}))
    with pytest.raises(RequestNotAllowed):
        short.match(send({"method": "m", "params": ["abcdef"]}))
