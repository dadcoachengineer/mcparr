"""The rules for requests that change an app: what can be built, and what matches as sent."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from mcparr.kinds import KINDS
from mcparr.outbound.rules import (
    BodyKind,
    FreeStr,
    RequestList,
    RequestNotAllowed,
    RequestRule,
)
from mcparr.writes.wrules import (
    DEFAULT_ID_CAP,
    Flag,
    IdList,
    RoundTripRule,
    Text,
    WholeNumber,
    WriteList,
    WriteRule,
    build_write_request,
)

BASE = "http://192.0.2.10:8989"
HASH = "a" * 40

EDITOR = WriteRule(
    name="set_monitored",
    method="PUT",
    path="/api/v3/series/editor",
    body=BodyKind.JSON,
    ids=IdList("seriesIds"),
    free_body={"monitored": Flag()},
)
COMMAND = WriteRule(
    name="rescan",
    method="POST",
    path="/api/v3/command",
    body=BodyKind.JSON,
    fixed_body={"name": "RescanSeries"},
    free_body={"seriesId": WholeNumber(1)},
)
PAUSE = WriteRule(
    name="pause",
    method="POST",
    path="/api/v2/torrents/stop",
    body=BodyKind.FORM,
    free_body={"hashes": Text(".*")},
)
TAGS = WriteRule(
    name="add_tag",
    method="POST",
    path="/api/v3/tag",
    body=BodyKind.JSON,
    free_body={"label": Text(".*")},
)
DEQUEUE = WriteRule(
    name="dequeue",
    method="DELETE",
    path="/api/v3/queue/{id:int}",
    fixed_query={"removeFromClient": "false", "skipRedownload": "true"},
)
RPC = WriteRule(
    name="stop",
    method="POST",
    path="/transmission/rpc",
    body=BodyKind.JSON,
    json_body={"method": "torrent-stop", "arguments": {"ids": [FreeStr("hash", ".*")]}},
)
LIMITS = WriteRule(
    name="limits",
    method="POST",
    path="/api/v3/thing/{id:int}",
    fixed_query={"moveFiles": "false"},
    free_query={"level": WholeNumber(0, 5), "force": Flag()},
    body=BodyKind.JSON,
    fixed_arrays={"filters": ({"key": "one"},)},
)
ROUND = RoundTripRule(
    name="put_series",
    method="PUT",
    path="/api/v3/series/{id:int}",
    fixed_query={"moveFiles": "false"},
    changes=frozenset({"monitored"}),
)
RULES = WriteList("sonarr", (EDITOR, COMMAND, PAUSE, TAGS, DEQUEUE, RPC, LIMITS, ROUND))

SERIES: dict[str, Any] = {
    "id": 5,
    "monitored": True,
    "title": "All",
    "rating": 7.0,
    "votes": 1,
    "ended": False,
    "network": None,
    "note": "",
    "seasons": [{"seasonNumber": 1, "monitored": True}],
    "images": [],
    "statistics": {"sizeOnDisk": 9007199254740993, "percent": 50.5},
    "path": "/tv/all",
    **{f"extra{n}": f"value {n}" for n in range(28)},
}
READ = json.dumps(SERIES, indent=2).encode()


def build(rule: str, **kwargs: Any) -> httpx.Request:
    return build_write_request(RULES, rule, BASE, **kwargs)


def sent(rule: str, **kwargs: Any) -> Any:
    return json.loads(build(rule, **kwargs).content)


def checked(rule: str, request: httpx.Request, read: bytes | None = None) -> None:
    RULES.check(rule, request, "/", read)


def put(method: str, path: str, **kwargs: Any) -> httpx.Request:
    return httpx.Request(method, f"{BASE}{path}", **kwargs)


# --- what is built ---------------------------------------------------------------------------


def test_the_editor_request_is_its_pinned_keys_only() -> None:
    request = build("set_monitored", body={"seriesIds": [3, 4], "monitored": False})
    assert (request.method, str(request.url)) == ("PUT", f"{BASE}/api/v3/series/editor")
    assert json.loads(request.content) == {"seriesIds": [3, 4], "monitored": False}


def test_a_command_a_form_a_delete_and_a_json_rpc_body_are_built() -> None:
    assert sent("rescan", body={"seriesId": 3}) == {"name": "RescanSeries", "seriesId": 3}
    assert build("pause", body={"hashes": HASH}).content == f"hashes={HASH}".encode()
    gone = build("dequeue", path={"id": 9})
    assert gone.url.raw_path == b"/api/v3/queue/9?removeFromClient=false&skipRedownload=true"
    assert gone.content == b""
    assert sent("stop", body={"hash": HASH})["arguments"] == {"ids": [HASH]}
    limits = build("limits", path={"id": 1}, query={"level": 0, "force": True})
    assert limits.url.params["force"] == "true"
    assert json.loads(limits.content) == {"filters": [{"key": "one"}]}


def test_the_base_path_of_an_instance_is_kept() -> None:
    request = build_write_request(
        RULES, "set_monitored", f"{BASE}/sonarr/", body={"seriesIds": [1], "monitored": True}
    )
    assert request.url.raw_path == b"/sonarr/api/v3/series/editor"
    with pytest.raises(RequestNotAllowed):
        RULES.check("set_monitored", request, "/other")


# --- the list of ids -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ids",
    [
        [],
        None,
        3,
        "3",
        "all",
        ["3"],
        [True],
        [1.0],
        [0],
        [-1],
        [1, 1],
        [2**31],
        [[1]],
        list(range(1, DEFAULT_ID_CAP + 2)),
    ],
)
def test_a_bad_list_of_ids_is_refused(ids: object) -> None:
    with pytest.raises(RequestNotAllowed):
        build("set_monitored", body={"seriesIds": ids, "monitored": True})


def test_the_cap_itself_is_sent() -> None:
    ids = list(range(1, DEFAULT_ID_CAP + 1))
    assert sent("set_monitored", body={"seriesIds": ids, "monitored": True})["seriesIds"] == ids


@pytest.mark.parametrize(
    "body",
    [
        {"monitored": True},
        {"seriesIds": [1]},
        {"seriesId": [1], "monitored": True},
        {"seriesIds": [1], "monitored": 1},
        {"seriesIds": [1], "monitored": "true"},
        {"seriesIds": [1], "monitored": True, "moveFiles": True},
        {"seriesIds": [1], "monitored": True, "rootFolderPath": "/tv"},
    ],
)
def test_a_missing_extra_misspelled_or_mistyped_key_is_refused(body: dict[str, object]) -> None:
    with pytest.raises(RequestNotAllowed):
        build("set_monitored", body=body)


@pytest.mark.parametrize("cap", [0, -1, True, 101, 1.5])
def test_an_id_list_has_a_cap(cap: Any) -> None:
    with pytest.raises(ValueError, match="cap"):
        IdList("seriesIds", cap)


# --- the request as finally sent -------------------------------------------------------------

GOOD: dict[str, Any] = {"json": {"seriesIds": [1], "monitored": True}}


@pytest.mark.parametrize(
    "request_",
    [
        put("POST", "/api/v3/series/editor", **GOOD),
        put("PUT", "/api/v3/series/editor/", **GOOD),
        put("PUT", "/api/v3/series/editor/extra", **GOOD),
        put("PUT", "/api/v3/Series/editor", **GOOD),
        put("PUT", "/api/v3/series/editor?moveFiles=true", **GOOD),
        put("PUT", "/api/v3/series/editor#x", **GOOD),
        put("PUT", "/api/v3/series/editor", content=b'{"seriesIds":[1],"monitored":true}'),
        put(
            "PUT",
            "/api/v3/series/editor",
            content=b'{"seriesIds":[],"seriesIds":[1],"monitored":true}',
            headers={"content-type": "application/json"},
        ),
        put(
            "PUT",
            "/api/v3/series/editor",
            content=b"[1]",
            headers={"content-type": "application/json"},
        ),
        httpx.Request("PUT", "http://user:pass@192.0.2.10:8989/api/v3/series/editor", **GOOD),
    ],
)
def test_a_request_changed_on_the_way_is_off_its_rule(request_: httpx.Request) -> None:
    with pytest.raises(RequestNotAllowed):
        checked("set_monitored", request_)


def test_a_request_must_match_the_rule_it_is_sent_as() -> None:
    request = build("rescan", body={"seriesId": 3})
    checked("rescan", request)
    with pytest.raises(RequestNotAllowed):
        checked("set_monitored", request)
    with pytest.raises(RequestNotAllowed, match="no write rule"):
        checked("series", request)


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?removeFromClient=true&skipRedownload=true",
        "?removeFromClient=false",
        "?removeFromClient=false&skipRedownload=true&blocklist=true",
        "?removeFromClient=false&skipRedownload=true&removeFromClient=true",
        "?removefromclient=false&skipRedownload=true",
    ],
)
def test_every_pinned_query_value_must_be_sent(query: str) -> None:
    with pytest.raises(RequestNotAllowed):
        checked("dequeue", put("DELETE", f"/api/v3/queue/9{query}"))


@pytest.mark.parametrize(
    ("path", "query"),
    [
        ({}, {}),
        ({"id": "9"}, {}),
        ({"id": True}, {}),
        ({"id": 0}, {}),
        ({"id": 9, "other": 1}, {}),
        ({"id": 9}, {"removeFromClient": "true"}),
        ({"id": 9}, {"extra": 1}),
    ],
)
def test_bad_arguments_of_a_path_or_query_are_refused(
    path: dict[str, Any], query: dict[str, Any]
) -> None:
    with pytest.raises(RequestNotAllowed):
        build("dequeue", path=path, query=query)


@pytest.mark.parametrize(
    "query", [{}, {"level": 1}, {"level": 6, "force": True}, {"level": 1, "force": "yes"}]
)
def test_a_free_query_value_is_typed_and_required(query: dict[str, Any]) -> None:
    with pytest.raises(RequestNotAllowed):
        build("limits", path={"id": 1}, query=query)


def test_a_pinned_key_cannot_be_given_and_a_bodiless_rule_takes_none() -> None:
    with pytest.raises(RequestNotAllowed, match="pins"):
        build("rescan", body={"seriesId": 3, "name": "RescanSeries"})
    with pytest.raises(RequestNotAllowed, match="no body"):
        build("dequeue", path={"id": 1}, body={"a": 1})
    with pytest.raises(RequestNotAllowed, match="needs hash"):
        build("stop", body={})
    with pytest.raises(RequestNotAllowed, match="does not take"):
        build("stop", body={"hash": HASH, "method": "torrent-remove"})


# --- values that mean every item -------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["all", "ALL", " all ", "*", "tv*", "", "   ", "MissingEpisodeSearch", "missingAlbumSearch"],
)
def test_a_value_that_means_every_item_is_never_sent(value: str) -> None:
    with pytest.raises(RequestNotAllowed):
        build("add_tag", body={"label": value})


def test_an_ordinary_value_is_sent() -> None:
    assert sent("add_tag", body={"label": "allowed"}) == {"label": "allowed"}


@pytest.mark.parametrize(
    "value", ["all", "", "abc", f"{HASH}|{'b' * 40}", f"{HASH},{HASH}", "a" * 41]
)
def test_a_hash_is_exactly_one_hash(value: str) -> None:
    with pytest.raises(RequestNotAllowed):
        build("pause", body={"hashes": value})
    build("pause", body={"hashes": "F" * 64})


@pytest.mark.parametrize("value", ["all", "", "*"])
def test_a_free_place_of_a_pinned_body_is_checked_too(value: str) -> None:
    with pytest.raises(RequestNotAllowed):
        build("stop", body={"hash": value})


@pytest.mark.parametrize(
    "ids",
    [[], [HASH, "b" * 40], HASH, None],
)
def test_a_pinned_body_keeps_its_one_id(ids: object) -> None:
    body = {"method": "torrent-stop", "arguments": {"ids": ids}}
    with pytest.raises(RequestNotAllowed):
        checked("stop", put("POST", "/transmission/rpc", json=body))
    with pytest.raises(RequestNotAllowed):
        checked("stop", put("POST", "/transmission/rpc", json={"method": "torrent-stop"}))


# --- rules that cannot be built --------------------------------------------------------------


def write(**kwargs: Any) -> WriteRule:
    fields: dict[str, Any] = {
        "name": "bad",
        "method": "POST",
        "path": "/api/v3/thing",
        "body": BodyKind.JSON,
        "free_body": {"monitored": Flag()},
    }
    return WriteRule(**{**fields, **kwargs})


def test_the_base_of_the_refusals_below_is_a_rule_that_builds() -> None:
    write()


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "post", "TRACE"])
def test_a_write_rule_is_never_a_read_method(method: str) -> None:
    with pytest.raises(ValueError, match="POST, PUT, PATCH or DELETE"):
        write(method=method)


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "post"])
def test_a_read_rule_is_never_a_write_method(method: str) -> None:
    with pytest.raises(ValueError, match="GET or POST"):
        RequestRule("bad", method, "/api/v3/thing")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"path": "api/v3/thing"},
        {"path": "/api/v3/{name}"},
        {"path": "/api/v3/*"},
        {"path": "/api/v3/thing/"},
        {"path": "/api/../thing"},
        {"path": "/api/{id:int}/{id:int}"},
        {"path": "/api/v3/release"},
        {"path": "/api/v3/Release"},
        {"path": "/api/v1/indexer/{id:int}"},
        {"path": "/api/v3/downloadclient/test"},
        {"path": "/api/v3/queue/bulk"},
        {"path": "/api/v3/history/failed/{id:int}"},
        {"fixed_body": {"moveFiles": True}},
        {"fixed_body": {"deleteFiles": "true"}},
        {"free_body": {"deleteFiles": Flag()}},
        {"fixed_query": {"moveFiles": "true"}},
        {"free_query": {"deleteFiles": Flag()}},
        {"free_body": {"rootFolderPath": Text(".*")}},
        {"free_body": {"addOptions": Text(".*")}},
        {"free_body": {"searchForMovie": Flag()}},
        {"free_query": {"search": Flag()}},
        {"free_body": {"path": Text(".*")}},
        {"free_body": {"url": Text(".*")}},
        {"free_body": {"urls": Text(".*")}},
        {"free_body": {"savepath": Text(".*")}},
        {"free_body": {"command": Text(".*")}},
        {"free_body": {"monitored": None}},
        {"free_body": {"monitored": Flag}},
        {"free_body": {"a.b": Flag()}},
        {"free_body": {"monitored": Flag(), "Monitored": Flag()}},
        {"fixed_body": {"monitored": True}},
        {"fixed_body": {"hashes": "all"}},
        {"fixed_body": {"value": "All"}},
        {"fixed_query": {"value": "*"}},
        {"fixed_body": {"tags": ""}},
        {"fixed_body": {"name": "MissingEpisodeSearch"}},
        {"fixed_body": {"name": "MissingAlbumSearch"}},
        {"fixed_body": {"name": "MissingMoviesSearch"}},
        {"fixed_body": {"name": "RenameSeries"}},
        {"fixed_body": {"x": [1]}},
        {"fixed_arrays": {"x": ()}},
        {"fixed_arrays": {"x": ({},)}},
        {"fixed_arrays": {"x": ({"a": "all"},)}},
        {"free_body": {}},
        {"body": BodyKind.NONE},
        {"body": BodyKind.FORM, "free_body": {}, "ids": IdList("ids")},
        {"body": BodyKind.FORM, "fixed_body": {"a": True}},
        {"json_body": {"a": 1}},
        {"free_body": {}, "json_body": {}},
        {"free_body": {}, "json_body": {"ids": []}},
        {"free_body": {}, "json_body": {"a": {"ids": []}}},
        {"free_body": {}, "json_body": {"ids": "all"}},
        {"free_body": {}, "json_body": {"moveFiles": True}},
        {"free_body": {}, "json_body": {"deleteFiles": FreeStr("x", ".*")}},
        {"free_body": {}, "json_body": {"path": "x"}},
    ],
    ids=repr,
)
def test_a_rule_that_could_ask_for_too_much_cannot_be_built(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"^bad:|free place|pinned"):
        write(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"path": "/api/v3/series"},
        {"path": "/api/v3/series/editor"},
        {"path": "/api/v3/tag/{id:int}", "body": BodyKind.JSON, "free_body": {"a": Flag()}},
        {"path": "/api/v3/queue/{id:int}"},
        {"path": "/api/v3/queue/{id:int}", "fixed_query": {"removeFromClient": "false"}},
        {"path": "/api/v3/queue/{id:int}", "fixed_query": {"skipRedownload": "true"}},
    ],
    ids=repr,
)
def test_a_delete_names_one_item_and_keeps_the_download(kwargs: dict[str, Any]) -> None:
    fields: dict[str, Any] = {"body": BodyKind.NONE, "free_body": {}, "method": "DELETE"}
    with pytest.raises(ValueError, match=r"^bad: (a DELETE|a queue item)"):
        write(**{**fields, **kwargs})


@pytest.mark.parametrize(
    "kwargs",
    [
        # No name.
        {"ids": IdList("seriesIds")},
        {"free_body": {"name": Text(".*")}, "ids": IdList("seriesIds")},
        # A refresh or a search with nothing to act on takes the whole library.
        {"fixed_body": {"name": "RefreshSeries"}, "free_body": {}},
        {"fixed_body": {"name": "RescanFolders"}, "free_body": {}},
        {"fixed_body": {"name": "SeasonSearch"}, "free_body": {"seriesId": WholeNumber(0)}},
        {"fixed_body": {"name": "SeasonSearch"}, "free_body": {"seasonNumber": WholeNumber(1)}},
        # A refresh takes the list, since a single id may be ignored.
        {"fixed_body": {"name": "RefreshSeries"}, "free_body": {"seriesId": WholeNumber(1)}},
        {"body": BodyKind.FORM, "fixed_body": {"name": "RescanSeries"}},
    ],
    ids=repr,
)
def test_a_command_pins_its_name_and_names_its_ids(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"^bad: a command"):
        write(path="/api/v3/command", **{"free_body": {}, **kwargs})


@pytest.mark.parametrize(
    ("name", "key"),
    [("RefreshSeries", "seriesIds"), ("RefreshMovie", "movieIds"), ("RefreshArtist", "artistIds")],
)
def test_a_refresh_takes_its_ids_under_the_apps_own_key(name: str, key: str) -> None:
    write(path="/api/v3/command", fixed_body={"name": name}, free_body={}, ids=IdList(key))
    for wrong in (key[:-1], key.lower(), "ids"):
        with pytest.raises(ValueError, match="own key"):
            write(
                path="/api/v3/command", fixed_body={"name": name}, free_body={}, ids=IdList(wrong)
            )
    with pytest.raises(ValueError, match="own key"):
        write(
            path="/api/v3/command",
            fixed_body={"name": "RefreshEverything"},
            free_body={},
            ids=IdList(key),
        )


def test_tags_are_added_or_removed_and_never_replaced() -> None:
    with pytest.raises(ValueError, match="never sent"):
        write(fixed_body={"applyTags": "replace"})
    rules = WriteList("sonarr", (write(free_body={"applyTags": Text(".*")}),))
    for value in ("add", "remove"):
        build_write_request(rules, "bad", BASE, body={"applyTags": value})
    with pytest.raises(RequestNotAllowed):
        build_write_request(rules, "bad", BASE, body={"applyTags": "replace"})


def test_a_route_with_a_uuid_takes_a_uuid() -> None:
    rule = write(path="/api/v1/thing/{id:uuid}")
    rules = WriteList("sonarr", (rule,))
    ident = "00000000-0000-4000-8000-000000000000"
    request = build_write_request(rules, "bad", BASE, path={"id": ident}, body={"monitored": True})
    assert request.url.path.endswith(ident)
    for wrong in ("all", "../x", 5):
        with pytest.raises((RequestNotAllowed, ValueError)):
            build_write_request(rules, "bad", BASE, path={"id": wrong}, body={"monitored": True})


def test_a_form_with_a_number_and_a_flag_is_sent_as_text() -> None:
    rule = write(
        body=BodyKind.FORM,
        fixed_body={"deleteFiles": "false"},
        free_body={"level": WholeNumber(0, 9), "force": Flag()},
    )
    rules = WriteList("qbittorrent", (rule,))
    request = build_write_request(rules, "bad", BASE, body={"level": 0, "force": False})
    assert request.content == b"deleteFiles=false&level=0&force=false"
    for wrong in ("1", True, 1.0, 10, -1, "x", None, [1]):
        with pytest.raises(RequestNotAllowed):
            build_write_request(rules, "bad", BASE, body={"level": wrong, "force": False})


@pytest.mark.parametrize(
    "content",
    [b"a=%zz&a=1", b"hashes=1&hashes=2", b"\xff=1", b"hashes"],
)
def test_a_malformed_form_is_off_its_rule(content: bytes) -> None:
    request = put(
        "POST",
        "/api/v2/torrents/stop",
        content=content,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    with pytest.raises(RequestNotAllowed):
        checked("pause", request)
    with pytest.raises(RequestNotAllowed):
        checked("pause", put("POST", "/api/v2/torrents/stop", json={"hashes": HASH}))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"method": "POST"},
        {"method": "DELETE"},
        {"path": "/api/v3/series"},
        {"path": "/api/v3/series/editor"},
        {"path": "/api/v3/series/{id:int}/more"},
        {"path": "/api/v3/series/{seriesId:int}"},
        {"path": "/api/v3/series/{id:uuid}"},
        {"changes": frozenset()},
        {"changes": frozenset({"id"})},
        {"changes": frozenset({"ID"})},
        {"changes": frozenset({"path"})},
        {"changes": frozenset({"rootFolderPath"})},
        {"changes": frozenset({"addOptions"})},
        {"changes": frozenset({"moveFiles"})},
        {"changes": frozenset({"seasons.monitored"})},
        {"changes": frozenset({"seasons[0]"})},
        {"changes": frozenset({"*"})},
        {"fixed_query": {"moveFiles": "true"}},
    ],
    ids=repr,
)
def test_a_round_trip_rule_is_narrow(kwargs: dict[str, Any]) -> None:
    fields: dict[str, Any] = {
        "name": "bad",
        "method": "PUT",
        "path": "/api/v3/series/{id:int}",
        "changes": frozenset({"monitored"}),
    }
    RoundTripRule(**fields)
    with pytest.raises(ValueError, match=r"^bad:"):
        RoundTripRule(**{**fields, **kwargs})


def test_a_whole_lidarr_artist_is_never_sent_back() -> None:
    rule = RoundTripRule(
        name="artist",
        method="PUT",
        path="/api/v1/artist/{id:int}",
        changes=frozenset({"monitored"}),
    )
    with pytest.raises(ValueError, match="move"):
        WriteList("lidarr", (rule,))


@pytest.mark.parametrize(
    "path",
    ["/api/v1/Artist", "/api/v1/artist", "/api/v1/ARTIST/{id:int}", "/api/v1/artist/{id:int}"],
)
def test_no_put_reaches_a_whole_lidarr_artist(path: str) -> None:
    rule = write(method="PUT", path=path)
    with pytest.raises(ValueError, match="move"):
        WriteList("lidarr", (rule,))


def test_the_lidarr_editor_and_other_artist_requests_are_not_refused() -> None:
    editor = write(name="editor", method="PUT", path="/api/v1/artist/editor")
    add = write(name="add", method="POST", path="/api/v1/artist")
    WriteList("lidarr", (editor, add))


@pytest.mark.parametrize(
    "path",
    ["/api/v3/RELEASE", "/api/v3/History/Failed/{id:int}", "/api/v3/Queue/BULK"],
)
def test_a_refused_route_is_refused_in_any_letter_case(path: str) -> None:
    with pytest.raises(ValueError, match="never"):
        write(path=path)


def test_a_command_and_a_queue_are_known_in_any_letter_case() -> None:
    with pytest.raises(ValueError, match="command"):
        write(path="/api/v3/COMMAND")
    with pytest.raises(ValueError, match="queue item"):
        write(method="DELETE", path="/api/v3/QUEUE/{id:int}", body=BodyKind.NONE, free_body={})


@pytest.mark.parametrize(
    ("value", "other"),
    [
        ([{"seasonNumber": 1}], []),
        ({"a": 1}, {}),
        (None, None),
    ],
    ids=["list", "object", "null"],
)
def test_a_changed_value_is_a_scalar(value: object, other: object) -> None:
    rule = RoundTripRule(
        name="seasons",
        method="PUT",
        path="/api/v3/series/{id:int}",
        changes=frozenset({"seasons"}),
    )
    rules = WriteList("sonarr", (rule,))
    read = json.dumps({"id": 1, "seasons": value}).encode()
    with pytest.raises(RequestNotAllowed):
        build_write_request(
            rules, "seasons", BASE, path={"id": 1}, body={"id": 1, "seasons": other}, read=read
        )


@pytest.mark.parametrize("value", [True, 1.0, "1"], ids=repr)
def test_a_whole_number_place_takes_only_a_whole_number(value: Any) -> None:
    assert not WholeNumber(0, 5).accepts(value)
    with pytest.raises(RequestNotAllowed):
        build("rescan", body={"seriesId": value})
    with pytest.raises(RequestNotAllowed):
        build("limits", path={"id": 1}, query={"level": value, "force": True})
    # And as sent, whatever built it.
    request = put("POST", "/api/v3/command", json={"name": "RescanSeries", "seriesId": value})
    with pytest.raises(RequestNotAllowed):
        checked("rescan", request)


def test_a_write_list_holds_write_rules_with_one_name_each() -> None:
    with pytest.raises(ValueError, match="write rules only"):
        WriteList("sonarr", (RequestRule("a", "POST", "/a"),))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="duplicate"):
        WriteList("sonarr", (EDITOR, EDITOR))


@pytest.mark.parametrize("bounds", [(1, 0), (-1, 5), (True, 5), (0, 1.5)])
def test_a_number_place_has_sound_bounds(bounds: tuple[Any, Any]) -> None:
    with pytest.raises(ValueError, match="bounds"):
        WholeNumber(*bounds)


def test_a_text_place_has_a_pattern_and_a_length() -> None:
    with pytest.raises(ValueError, match="regular expression"):
        Text("(")
    with pytest.raises(ValueError, match="max_length"):
        Text(".*", 0)
    assert not Text(".*", 3).accepts("abcd")
    assert not Text("[a-z]+").accepts("a1")


# --- the round trip --------------------------------------------------------------------------


def round_trip(body: dict[str, Any], *, read: bytes | None = READ, ident: int = 5) -> Any:
    return sent("put_series", path={"id": ident}, body=body, read=read)


def test_the_object_goes_back_with_one_key_of_forty_changed() -> None:
    assert len(SERIES) == 40
    changed = {**SERIES, "monitored": False}
    result = round_trip(changed)
    assert result == changed
    assert result["statistics"]["sizeOnDisk"] == 9007199254740993
    # Titles and paths that would be refused as new values go back as the app gave them.
    assert result["title"] == "All"


@pytest.mark.parametrize(
    "body",
    [
        {**SERIES, "extra": 1},
        {k: v for k, v in SERIES.items() if k != "extra3"},
        {**SERIES, "extra3": "other"},
        {**SERIES, "votes": True},
        {**SERIES, "votes": 1.0},
        {**SERIES, "rating": 7},
        {**SERIES, "network": ""},
        {**SERIES, "note": None},
        {**SERIES, "ended": 0},
        {**SERIES, "seasons": [{"seasonNumber": 1, "monitored": False}]},
        {**SERIES, "seasons": []},
        {**SERIES, "images": {}},
        {**SERIES, "statistics": {"sizeOnDisk": 9007199254740992, "percent": 50.5}},
        {**SERIES, "path": "/tv/other"},
        {**SERIES, "id": 6},
        {**SERIES, "monitored": 0},
        {**SERIES, "monitored": "false"},
        {**SERIES, "monitored": None},
        {**SERIES, "monitored": [False]},
        {"monitored": False},
        {},
    ],
)
def test_any_other_difference_is_refused(body: dict[str, Any]) -> None:
    with pytest.raises(RequestNotAllowed):
        round_trip(body)


def test_the_route_names_the_object_that_was_read() -> None:
    with pytest.raises(RequestNotAllowed):
        round_trip(dict(SERIES), ident=6)


@pytest.mark.parametrize(
    "read",
    [
        None,
        b"",
        b"[]",
        b"not json",
        b'{"id":5,"id":5,"monitored":true}',
        b'{"id":"5","monitored":true}',
        b'{"id":5.0,"monitored":true}',
        b'{"monitored":true}',
        b'{"id":5,"other":true}',
        b"[" * 100_000,
    ],
)
def test_without_a_sound_read_nothing_goes_back(read: bytes | None) -> None:
    body = {"id": 5, "monitored": True}
    with pytest.raises(RequestNotAllowed):
        round_trip(body, read=read)


def test_a_changed_key_the_app_did_not_give_is_refused() -> None:
    read = b'{"id":5,"title":"x"}'
    with pytest.raises(RequestNotAllowed):
        round_trip({"id": 5, "title": "x"}, read=read)


def test_a_changed_string_cannot_mean_every_item() -> None:
    rule = RoundTripRule(
        name="kind", method="PATCH", path="/api/v3/x/{id:int}", changes=frozenset({"kind"})
    )
    rules = WriteList("sonarr", (rule,))
    read = b'{"id":1,"kind":"one"}'
    ok = build_write_request(
        rules, "kind", BASE, path={"id": 1}, body={"id": 1, "kind": "two"}, read=read
    )
    assert json.loads(ok.content)["kind"] == "two"
    with pytest.raises(RequestNotAllowed):
        build_write_request(
            rules, "kind", BASE, path={"id": 1}, body={"id": 1, "kind": "all"}, read=read
        )


@pytest.mark.parametrize("value", [float("nan"), float("inf"), object(), {1}])
def test_a_body_that_is_not_json_is_refused(value: object) -> None:
    with pytest.raises(RequestNotAllowed):
        round_trip({**SERIES, "extra3": value})


# --- no reader can hold one ------------------------------------------------------------------


@pytest.mark.parametrize("rule", [EDITOR, ROUND])
def test_a_list_for_reading_cannot_hold_a_write_rule(rule: Any) -> None:
    with pytest.raises(ValueError, match="for reading only"):
        RequestList("sonarr", (rule,))


def test_no_shipped_kind_reads_with_anything_but_a_read_rule() -> None:
    lists = [kind.request_list for kind in KINDS.values() if kind.request_list is not None]
    assert lists
    for request_list in lists:
        for rule in request_list.rules:
            assert type(rule) is RequestRule
            assert rule.method in {"GET", "POST"}


def test_a_key_sent_twice_is_refused_even_with_the_same_value() -> None:
    form = put(
        "POST",
        "/api/v2/torrents/stop",
        content=f"hashes={HASH}&hashes={HASH}".encode(),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    with pytest.raises(RequestNotAllowed):
        checked("pause", form)
    query = "removeFromClient=false&skipRedownload=true&skipRedownload=true"
    with pytest.raises(RequestNotAllowed):
        checked("dequeue", put("DELETE", f"/api/v3/queue/9?{query}"))
