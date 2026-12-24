"""The R1 request list and R3 encoding, with request lists shaped like the real services' APIs."""

import json

import httpx
import pytest

from mcparr.outbound.rules import (
    BodyKind,
    RequestList,
    RequestNotAllowed,
    RequestRule,
    build_request,
    encode_segment,
)

BASE = "http://192.0.2.10:8181"

TAUTULLI = RequestList(
    kind="tautulli",
    rules=(
        RequestRule("activity", "GET", "/api/v2", fixed_query={"cmd": "get_activity"}),
        RequestRule(
            "history",
            "GET",
            "/api/v2",
            fixed_query={"cmd": "get_history"},
            free_query=frozenset({"length", "search"}),
        ),
    ),
    auth_query=frozenset({"apikey"}),
)

TDARR = RequestList(
    kind="tdarr",
    rules=(
        RequestRule(
            "file",
            "POST",
            "/api/v2/cruddb",
            body=BodyKind.JSON,
            fixed_body={"data.collection": "FileJSONDB", "data.mode": "getById"},
            free_body=frozenset({"data.docID"}),
        ),
    ),
)

TABLES = RequestList(
    kind="tdarr",
    rules=(
        RequestRule(
            "failed",
            "POST",
            "/api/v2/client/status-tables",
            body=BodyKind.JSON,
            fixed_body={"data.start": 0, "data.opts.table": "table3"},
            free_body=frozenset({"data.pageSize"}),
            empty_arrays=frozenset({"data.filters", "data.sorts"}),
        ),
    ),
)

SONARR = RequestList(
    kind="sonarr",
    rules=(
        RequestRule("series", "GET", "/api/v3/series/{id}"),
        RequestRule("lookup_local", "GET", "/api/v3/series", free_query=frozenset({"title"})),
        RequestRule("episode_file", "GET", "/api/v3/series/{series}/file/{name}"),
    ),
)

PLEX = RequestList(
    kind="plex", rules=(RequestRule("section_all", "GET", "/library/sections/{id}/all"),)
)

QBT = RequestList(
    kind="qbittorrent",
    rules=(
        RequestRule(
            "login",
            "POST",
            "/api/v2/auth/login",
            body=BodyKind.FORM,
            free_body=frozenset({"username", "password"}),
        ),
    ),
)


def _req(method: str, url: str, **kwargs: object) -> httpx.Request:
    return httpx.Request(method, url, **kwargs)  # type: ignore[arg-type]


# --- Tautulli: the operation is the `cmd` parameter ----------------------------------------------


def test_tautulli_cmd_on_the_list_matches() -> None:
    assert (
        TAUTULLI.match(_req("GET", f"{BASE}/api/v2?cmd=get_activity&apikey=fake")).name
        == "activity"
    )


@pytest.mark.parametrize("cmd", ["delete_history", "get_activity_x", "GET_ACTIVITY", ""])
def test_tautulli_cmd_outside_the_list_is_refused(cmd: str) -> None:
    with pytest.raises(RequestNotAllowed):
        TAUTULLI.match(_req("GET", f"{BASE}/api/v2?cmd={cmd}"))


def test_tautulli_missing_cmd_is_refused() -> None:
    with pytest.raises(RequestNotAllowed):
        TAUTULLI.match(_req("GET", f"{BASE}/api/v2"))


def test_duplicate_cmd_parameter_is_refused() -> None:
    with pytest.raises(RequestNotAllowed):
        TAUTULLI.match(_req("GET", f"{BASE}/api/v2?cmd=get_activity&cmd=delete_history"))


def test_unlisted_parameter_is_refused() -> None:
    with pytest.raises(RequestNotAllowed):
        TAUTULLI.match(_req("GET", f"{BASE}/api/v2?cmd=get_activity&row_id=1"))


def test_free_query_values_are_built_as_single_values() -> None:
    request = build_request(
        TAUTULLI, "history", BASE, query={"search": "a&cmd=delete_history", "length": 5}
    )
    assert request.url.params.get_list("cmd") == ["get_history"]
    assert request.url.params["search"] == "a&cmd=delete_history"
    assert TAUTULLI.match(request).name == "history"


def test_error_message_holds_no_url() -> None:
    with pytest.raises(RequestNotAllowed) as caught:
        TAUTULLI.match(_req("GET", f"{BASE}/api/v2?cmd=delete_all&apikey=fake-key"))
    message = str(caught.value)
    assert "192.0.2.10" not in message
    assert "fake-key" not in message
    assert "delete_all" not in message


# --- Tdarr: the operation is in the JSON body ---------------------------------------------------


def test_tdarr_read_mode_matches() -> None:
    request = build_request(TDARR, "file", BASE, body={"data.docID": "/media/a.mkv"})
    assert json.loads(request.content) == {
        "data": {"collection": "FileJSONDB", "mode": "getById", "docID": "/media/a.mkv"}
    }
    assert TDARR.match(request).name == "file"


@pytest.mark.parametrize("mode", ["removeOne", "insert", "update", "getAll", None, 1])
def test_tdarr_mode_outside_the_list_is_refused(mode: object) -> None:
    body = json.dumps({"data": {"collection": "FileJSONDB", "mode": mode, "docID": "x"}})
    request = _req(
        "POST", f"{BASE}/api/v2/cruddb", content=body, headers={"content-type": "application/json"}
    )
    with pytest.raises(RequestNotAllowed):
        TDARR.match(request)


def test_tdarr_argument_holding_a_json_fragment_stays_one_string() -> None:
    fragment = '","mode":"removeOne","x":"'
    request = build_request(TDARR, "file", BASE, body={"data.docID": fragment})
    parsed = json.loads(request.content)
    assert parsed["data"]["mode"] == "getById"
    assert parsed["data"]["docID"] == fragment
    assert TDARR.match(request).name == "file"


def test_tdarr_extra_body_key_is_refused() -> None:
    body = json.dumps(
        {"data": {"collection": "FileJSONDB", "mode": "getById", "docID": "x", "obj": {}}}
    )
    request = _req(
        "POST", f"{BASE}/api/v2/cruddb", content=body, headers={"content-type": "application/json"}
    )
    with pytest.raises(RequestNotAllowed):
        TDARR.match(request)


@pytest.mark.parametrize(
    "body",
    [
        '{"data": {"collection": "FileJSONDB", "mode": "getById", "docID": ["a"]}}',
        '{"data": {"collection": "FileJSONDB", "mode": "getById", "docID": {"$ne": null}}}',
        '["FileJSONDB"]',
        "not json",
        '{"data.mode": "getById"}',
    ],
)
def test_tdarr_malformed_or_nested_bodies_are_refused(body: str) -> None:
    request = _req(
        "POST", f"{BASE}/api/v2/cruddb", content=body, headers={"content-type": "application/json"}
    )
    with pytest.raises(RequestNotAllowed):
        TDARR.match(request)


def test_json_body_needs_json_content_type() -> None:
    body = json.dumps({"data": {"collection": "FileJSONDB", "mode": "getById"}})
    request = _req(
        "POST", f"{BASE}/api/v2/cruddb", content=body, headers={"content-type": "text/plain"}
    )
    with pytest.raises(RequestNotAllowed):
        TDARR.match(request)


def test_non_scalar_body_argument_is_refused_when_building() -> None:
    with pytest.raises(TypeError, match="single scalar"):
        build_request(TDARR, "file", BASE, body={"data.docID": {"$ne": None}})  # type: ignore[dict-item]


def test_fixed_body_keys_cannot_be_overridden_by_arguments() -> None:
    with pytest.raises(ValueError, match="does not take"):
        build_request(TDARR, "file", BASE, body={"data.mode": "removeOne"})


# --- Path templates: exact segments, no prefix matching -----------------------------------------


def test_plex_side_effecting_get_under_a_listed_prefix_is_refused() -> None:
    assert PLEX.match(_req("GET", f"{BASE}/library/sections/1/all")).name == "section_all"
    for path in [
        "/library/sections/1/refresh",
        "/library/sections/1/all/extra",
        "/library/sections/1",
    ]:
        with pytest.raises(RequestNotAllowed):
            PLEX.match(_req("GET", f"{BASE}{path}"))


def test_method_is_part_of_the_pin() -> None:
    with pytest.raises(RequestNotAllowed):
        PLEX.match(_req("POST", f"{BASE}/library/sections/1/all"))


def test_path_argument_with_question_mark_and_ampersand_is_one_segment() -> None:
    title = "AC-DC: Live? Rock & Roll #1 %2F"
    request = build_request(SONARR, "episode_file", BASE, path={"series": 7, "name": title})
    raw = request.url.raw_path.decode()
    assert raw.count("/") == 6
    assert "?" not in raw
    assert request.url.query == b""
    assert SONARR.match(request).name == "episode_file"


@pytest.mark.parametrize("value", ["AC/DC", "../x", "a\\b"])
def test_path_argument_with_a_slash_or_backslash_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="slash"):
        build_request(SONARR, "episode_file", BASE, path={"series": 7, "name": value})


@pytest.mark.parametrize("segment", ["AC%2FDC", "..%2Fx", "a%5Cb", "a%2fb"])
def test_encoded_slash_in_a_placeholder_is_refused_when_matching(segment: str) -> None:
    with pytest.raises(RequestNotAllowed):
        SONARR.match(_req("GET", f"{BASE}/api/v3/series/7/file/{segment}"))


def test_title_with_slash_question_mark_and_ampersand_is_one_query_value() -> None:
    title = "AC/DC? a=b & title=other"
    request = build_request(SONARR, "lookup_local", BASE, query={"title": title})
    assert request.url.params.get_list("title") == [title]
    assert SONARR.match(request).name == "lookup_local"


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_empty_and_dot_segments_are_refused_when_building(value: str) -> None:
    with pytest.raises(ValueError, match="dot segment"):
        encode_segment(value)


@pytest.mark.parametrize("value", [True, 1.5, None, b"x"])
def test_only_strings_and_integers_are_path_arguments(value: object) -> None:
    with pytest.raises(TypeError):
        encode_segment(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("path", ["/api/v3/series/..", "/api/v3/series/%2e%2e", "/api/v3/series/"])
def test_dot_and_empty_segments_are_refused_when_matching(path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        SONARR.match(_req("GET", f"{BASE}{path}"))


def test_base_path_is_required_and_stripped() -> None:
    base = "http://192.0.2.10:8989/sonarr"
    request = build_request(SONARR, "series", base, path={"id": 3})
    assert request.url.raw_path == b"/sonarr/api/v3/series/3"
    assert SONARR.match(request, "/sonarr").name == "series"
    with pytest.raises(RequestNotAllowed):
        SONARR.match(_req("GET", "http://192.0.2.10:8989/api/v3/series/3"), "/sonarr")
    with pytest.raises(RequestNotAllowed):
        SONARR.match(_req("GET", "http://192.0.2.10:8989/sonarrx/api/v3/series/3"), "/sonarr")


def test_fragment_is_refused() -> None:
    with pytest.raises(RequestNotAllowed):
        SONARR.match(_req("GET", f"{BASE}/api/v3/series/3#x"))


def test_get_with_a_body_is_refused() -> None:
    with pytest.raises(RequestNotAllowed):
        SONARR.match(_req("GET", f"{BASE}/api/v3/series/3", content=b"{}"))


def test_build_checks_path_arguments() -> None:
    with pytest.raises(ValueError, match="needs path arguments"):
        build_request(SONARR, "series", BASE, path={})
    with pytest.raises(ValueError, match="takes no body"):
        build_request(SONARR, "series", BASE, path={"id": 1}, body={"x": 1})
    with pytest.raises(ValueError, match="does not take"):
        build_request(SONARR, "series", BASE, path={"id": 1}, query={"x": 1})
    with pytest.raises(RequestNotAllowed):
        build_request(SONARR, "nope", BASE)


def test_query_values_are_rendered_as_text() -> None:
    request = build_request(TAUTULLI, "history", BASE, query={"length": True, "search": None})
    assert dict(request.url.params) == {"cmd": "get_history", "length": "true"}


# --- Form bodies (logins) ------------------------------------------------------------------------


def test_form_login_matches_and_takes_only_its_fields() -> None:
    request = build_request(QBT, "login", BASE, body={"username": "user", "password": "fake&pw=x"})
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert QBT.match(request).name == "login"
    extra = _req(
        "POST",
        f"{BASE}/api/v2/auth/login",
        content=b"username=u&password=p&admin=1",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    with pytest.raises(RequestNotAllowed):
        QBT.match(extra)


@pytest.mark.parametrize(
    ("content", "content_type"),
    [
        (b"username=u&username=v", "application/x-www-form-urlencoded"),
        (b"username=u", "application/json"),
        (b"\xff\xfe", "application/x-www-form-urlencoded"),
        (b"novalue", "application/x-www-form-urlencoded"),
    ],
)
def test_bad_form_bodies_are_refused(content: bytes, content_type: str) -> None:
    request = _req(
        "POST", f"{BASE}/api/v2/auth/login", content=content, headers={"content-type": content_type}
    )
    with pytest.raises(RequestNotAllowed):
        QBT.match(request)


def test_fixed_form_values_are_compared_as_text() -> None:
    rl = RequestList(
        kind="x",
        rules=(
            RequestRule("r", "POST", "/a", body=BodyKind.FORM, fixed_body={"op": "read", "n": 1}),
        ),
    )
    assert rl.match(build_request(rl, "r", BASE)).name == "r"
    wrong = _req(
        "POST",
        f"{BASE}/a",
        content=b"op=write&n=1",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    with pytest.raises(RequestNotAllowed):
        rl.match(wrong)


# --- Empty arrays: pinned, never filled ----------------------------------------------------------


def _tables(body: object) -> httpx.Request:
    content = body if isinstance(body, str) else json.dumps(body)
    return _req(
        "POST",
        f"{BASE}/api/v2/client/status-tables",
        content=content,
        headers={"content-type": "application/json"},
    )


def test_a_pinned_empty_array_is_built_and_matched() -> None:
    request = build_request(TABLES, "failed", BASE, body={"data.pageSize": 10})
    assert json.loads(request.content) == {
        "data": {
            "start": 0,
            "opts": {"table": "table3"},
            "pageSize": 10,
            "filters": [],
            "sorts": [],
        }
    }
    assert TABLES.match(request).name == "failed"


@pytest.mark.parametrize(
    "body",
    [
        # an array with an item: a filter, a sort, or the write keys hidden in one
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": [{"id": "file", "value": "x"}],
                "sorts": [],
                "opts": {"table": "table3"},
            }
        },
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": [],
                "sorts": [{"id": "x", "desc": True}],
                "opts": {"table": "table3"},
            }
        },
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": [],
                "sorts": [[]],
                "opts": {"table": "table3"},
            }
        },
        # a pinned array left out, or one more array
        {"data": {"start": 0, "pageSize": 1, "filters": [], "opts": {"table": "table3"}}},
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": [],
                "sorts": [],
                "extra": [],
                "opts": {"table": "table3"},
            }
        },
        # a pinned array given as something else
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": {},
                "sorts": [],
                "opts": {"table": "table3"},
            }
        },
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": None,
                "sorts": [],
                "opts": {"table": "table3"},
            }
        },
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": "",
                "sorts": [],
                "opts": {"table": "table3"},
            }
        },
        # an empty array where a value is pinned or free
        {
            "data": {
                "start": 0,
                "pageSize": [],
                "filters": [],
                "sorts": [],
                "opts": {"table": "table3"},
            }
        },
        {"data": {"start": 0, "pageSize": 1, "filters": [], "sorts": [], "opts": {"table": []}}},
        # the write keys of the same endpoint
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": [],
                "sorts": [],
                "opts": {"table": "table3", "setAll": True},
            }
        },
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": [],
                "sorts": [],
                "opts": {"table": "table3", "updatedObj": {"a": 1}},
            }
        },
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": [],
                "sorts": [],
                "opts": {"table": "table3", "applyToAllStaged": True},
            }
        },
        {
            "data": {
                "start": 0,
                "pageSize": 1,
                "filters": [],
                "sorts": [],
                "opts": {"table": "table6"},
            }
        },
        # the whole body as an array
        [],
        '{"data":{"start":0,"pageSize":1,"filters":[],"filters":[],"sorts":[],"opts":{"table":"table3"}}}',
    ],
)
def test_an_array_off_its_pin_is_refused(body: object) -> None:
    with pytest.raises(RequestNotAllowed):
        TABLES.match(_tables(body))


def test_an_empty_array_cannot_be_an_argument() -> None:
    with pytest.raises(TypeError, match="single scalar"):
        build_request(TABLES, "failed", BASE, body={"data.pageSize": []})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="does not take"):
        build_request(TABLES, "failed", BASE, body={"data.filters": "x"})


def test_a_rule_without_empty_arrays_refuses_one() -> None:
    body = {"data": {"collection": "FileJSONDB", "mode": "getById", "docID": "x", "extra": []}}
    request = _req(
        "POST",
        f"{BASE}/api/v2/cruddb",
        content=json.dumps(body),
        headers={"content-type": "application/json"},
    )
    with pytest.raises(RequestNotAllowed):
        TDARR.match(request)


SORTED = RequestList(
    kind="tdarr",
    rules=(
        RequestRule(
            "healthy",
            "POST",
            "/api/v2/client/status-tables",
            body=BodyKind.JSON,
            fixed_body={"data.opts.table": "table5"},
            free_body=frozenset({"data.start", "data.pageSize"}),
            empty_arrays=frozenset({"data.filters"}),
            fixed_arrays={"data.sorts": ({"id": "lastHealthCheckDate", "desc": True},)},
        ),
    ),
)


def _sorted(sorts: object) -> httpx.Request:
    body = {
        "data": {
            "start": 40,
            "pageSize": 20,
            "filters": [],
            "sorts": sorts,
            "opts": {"table": "table5"},
        }
    }
    return _req(
        "POST",
        f"{BASE}/api/v2/client/status-tables",
        content=json.dumps(body),
        headers={"content-type": "application/json"},
    )


def test_a_pinned_array_is_sent_and_matched() -> None:
    request = build_request(SORTED, "healthy", BASE, body={"data.start": 40, "data.pageSize": 20})
    assert json.loads(request.content)["data"]["sorts"] == [
        {"id": "lastHealthCheckDate", "desc": True}
    ]
    assert SORTED.match(request).name == "healthy"
    assert SORTED.match(_sorted([{"desc": True, "id": "lastHealthCheckDate"}])).name == "healthy"


@pytest.mark.parametrize(
    "sorts",
    [
        [],
        [{"id": "lastHealthCheckDate", "desc": False}],
        [{"id": "lastHealthCheckDate", "desc": 1}],
        [{"id": "lastHealthCheckDate", "desc": "true"}],
        [{"id": "lastTranscodeDate", "desc": True}],
        [{"id": "lastHealthCheckDate"}],
        [{"id": "lastHealthCheckDate", "desc": True, "extra": 1}],
        [{"id": "lastHealthCheckDate", "desc": True}, {"id": "file", "desc": True}],
        [[{"id": "lastHealthCheckDate", "desc": True}]],
        {"id": "lastHealthCheckDate", "desc": True},
        "lastHealthCheckDate",
        None,
    ],
)
def test_an_array_other_than_the_pinned_one_is_refused(sorts: object) -> None:
    with pytest.raises(RequestNotAllowed):
        SORTED.match(_sorted(sorts))


def test_a_pinned_array_must_be_sent() -> None:
    body = {"data": {"start": 0, "pageSize": 1, "filters": [], "opts": {"table": "table5"}}}
    request = _req(
        "POST",
        f"{BASE}/api/v2/client/status-tables",
        content=json.dumps(body),
        headers={"content-type": "application/json"},
    )
    with pytest.raises(RequestNotAllowed):
        SORTED.match(request)


def test_a_pinned_array_cannot_be_an_argument_and_is_read_only() -> None:
    with pytest.raises(ValueError, match="does not take"):
        build_request(SORTED, "healthy", BASE, body={"data.sorts": "x"})
    rule = SORTED.rule("healthy")
    with pytest.raises(TypeError):
        rule.fixed_arrays["data.sorts"] = ()  # type: ignore[index]
    with pytest.raises(TypeError):
        rule.fixed_arrays["data.sorts"][0]["desc"] = False  # type: ignore[index]


# --- Rule and list validation -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"method": "DELETE", "path": "/a"}, "method"),
        ({"method": "GET", "path": "a"}, "path must start"),
        ({"method": "GET", "path": "/a/{x}y"}, "bad path segment"),
        ({"method": "GET", "path": "/a/../b"}, "dot segment"),
        ({"method": "GET", "path": "/a", "free_query": frozenset({"a b"})}, "bad query parameter"),
        (
            {
                "method": "GET",
                "path": "/a",
                "fixed_query": {"a": "1"},
                "free_query": frozenset({"a"}),
            },
            "both fixed and free",
        ),
        ({"method": "GET", "path": "/a", "free_body": frozenset({"x"})}, "no body"),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "fixed_body": {"a": 1},
                "free_body": frozenset({"a"}),
            },
            "both fixed and free",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "free_body": frozenset({"a..b"}),
            },
            "bad body key",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.FORM,
                "empty_arrays": frozenset({"a"}),
            },
            "needs a JSON body",
        ),
        ({"method": "GET", "path": "/a", "empty_arrays": frozenset({"a"})}, "needs a JSON body"),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "fixed_body": {"a": 1},
                "empty_arrays": frozenset({"a"}),
            },
            "both an empty array and a value",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "free_body": frozenset({"a"}),
                "empty_arrays": frozenset({"a"}),
            },
            "both an empty array and a value",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "empty_arrays": frozenset({"a."}),
            },
            "bad body key",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "fixed_body": {"data.a.b": 1},
                "empty_arrays": frozenset({"data.a"}),
            },
            "holds another",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "fixed_body": {"data": 1},
                "free_body": frozenset({"data.x"}),
            },
            "holds another",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.FORM,
                "fixed_arrays": {"a": ({"id": "x"},)},
            },
            "pinned array needs a JSON body",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "empty_arrays": frozenset({"a"}),
                "fixed_arrays": {"a": ({"id": "x"},)},
            },
            "also another key",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "free_body": frozenset({"a"}),
                "fixed_arrays": {"a": ({"id": "x"},)},
            },
            "also another key",
        ),
        (
            {"method": "POST", "path": "/a", "body": BodyKind.JSON, "fixed_arrays": {"a": ()}},
            "list of objects",
        ),
        (
            {"method": "POST", "path": "/a", "body": BodyKind.JSON, "fixed_arrays": {"a": ({},)}},
            "list of objects",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "fixed_arrays": {"a": ({"x.y": 1},)},
            },
            "list of objects",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "fixed_arrays": {"a.": ({"x": 1},)},
            },
            "bad body key",
        ),
        (
            {
                "method": "POST",
                "path": "/a",
                "body": BodyKind.JSON,
                "fixed_body": {"data.a.b": 1},
                "fixed_arrays": {"data.a": ({"x": 1},)},
            },
            "holds another",
        ),
    ],
)
def test_invalid_rules_are_refused(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        RequestRule("r", **kwargs)  # type: ignore[arg-type]


def test_rule_mappings_are_read_only() -> None:
    rule = RequestRule("r", "GET", "/a", fixed_query={"cmd": "x"})
    with pytest.raises(TypeError):
        rule.fixed_query["cmd"] = "delete"  # type: ignore[index]


def test_request_list_refuses_duplicate_names_and_credential_name_reuse() -> None:
    rule = RequestRule("r", "GET", "/a")
    with pytest.raises(ValueError, match="duplicate"):
        RequestList("x", (rule, rule))
    with pytest.raises(ValueError, match="credential parameter"):
        RequestList(
            "x",
            (RequestRule("r", "GET", "/a", free_query=frozenset({"apikey"})),),
            frozenset({"apikey"}),
        )


def test_conflicting_body_keys_are_refused_when_the_rule_is_made() -> None:
    with pytest.raises(ValueError, match="holds another"):
        RequestRule(
            "r",
            "POST",
            "/a",
            body=BodyKind.JSON,
            fixed_body={"a": 1},
            free_body=frozenset({"a.b"}),
        )


@pytest.mark.parametrize(
    "body",
    [
        '{"data": {"collection": "FileJSONDB", "mode": "removeOne", "mode": "getById"}}',
        '{"data": {"collection": "FileJSONDB", "mode": "getById"}, "data": {}}',
        '{"data": {"collection": "FileJSONDB", "mode": "getById", "docID": NaN}}',
        '{"data": {"collection": "FileJSONDB", "mode": "getById", "docID": Infinity}}',
    ],
)
def test_duplicate_keys_and_non_finite_numbers_are_refused(body: str) -> None:
    request = _req(
        "POST", f"{BASE}/api/v2/cruddb", content=body, headers={"content-type": "application/json"}
    )
    with pytest.raises(RequestNotAllowed):
        TDARR.match(request)


def test_non_finite_number_is_refused_when_building() -> None:
    with pytest.raises(ValueError, match="JSON compliant"):
        build_request(TDARR, "file", BASE, body={"data.docID": float("nan")})


@pytest.mark.parametrize("path", ["/a\n", "/{x}\n"])
def test_rule_path_with_a_trailing_newline_is_refused(path: str) -> None:
    with pytest.raises(ValueError, match="path"):
        RequestRule("r", "GET", path)


SERIES = RequestList(
    kind="sonarr",
    rules=(RequestRule("series", "GET", "/api/v3/series/{id:int}"),),
)


def test_a_whole_number_placeholder_takes_only_a_positive_whole_number() -> None:
    request = build_request(SERIES, "series", BASE, path={"id": 42})
    assert request.url.path == "/api/v3/series/42"
    assert SERIES.match(request).name == "series"


@pytest.mark.parametrize("segment", ["lookup", "0", "007", "-1", "1.5", "4%32", "12345678901"])
def test_a_word_cannot_take_a_whole_number_placeholder(segment: str) -> None:
    # Sonarr's /api/v3/series/lookup searches TVDB; it must never match /series/{id:int}.
    with pytest.raises(RequestNotAllowed):
        SERIES.match(httpx.Request("GET", f"{BASE}/api/v3/series/{segment}"))


@pytest.mark.parametrize("value", ["42", "lookup", True])
def test_a_whole_number_placeholder_is_built_only_from_an_integer(value: object) -> None:
    with pytest.raises(TypeError):
        build_request(SERIES, "series", BASE, path={"id": value})  # type: ignore[dict-item]


VIOLATION = RequestList(
    kind="tracearr",
    rules=(RequestRule("violation", "GET", "/api/v2/public/violations/{id:uuid}"),),
)
UUID = "c7e1f9a3-5d2b-4c8e-a1f6-3b9d7e2c5a84"


def test_a_uuid_placeholder_takes_only_a_uuid() -> None:
    request = build_request(VIOLATION, "violation", BASE, path={"id": UUID})
    assert request.url.path == f"/api/v2/public/violations/{UUID}"
    assert VIOLATION.match(request).name == "violation"
    assert VIOLATION.match(httpx.Request("GET", f"{BASE}/api/v2/public/violations/{UUID.upper()}"))


@pytest.mark.parametrize(
    "segment",
    [
        "stats",
        "1",
        UUID[:-1],
        UUID + "0",
        UUID.replace("-", ""),
        f"{UUID}%2F..",
        f"..%2F{UUID}",
        UUID.replace("c7", "g7", 1),
        f"%20{UUID}",
        f"{UUID}%0A",
    ],
)
def test_a_word_or_a_crafted_id_cannot_take_a_uuid_placeholder(segment: str) -> None:
    with pytest.raises(RequestNotAllowed):
        VIOLATION.match(httpx.Request("GET", f"{BASE}/api/v2/public/violations/{segment}"))


@pytest.mark.parametrize("value", [1, True, "stats", UUID + "/x", f"{UUID}\n", None])
def test_a_uuid_placeholder_is_built_only_from_a_uuid(value: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        build_request(VIOLATION, "violation", BASE, path={"id": value})  # type: ignore[dict-item]


def test_a_json_body_nested_past_the_recursion_limit_is_refused() -> None:
    # Refused as any other body that does not match, not raised as RecursionError (#163).
    deep = b'{"data": ' + b"[" * 100_000 + b"]" * 100_000 + b"}"
    request = httpx.Request(
        "POST", f"{BASE}/api/v2/cruddb", content=deep, headers={"content-type": "application/json"}
    )
    with pytest.raises(RequestNotAllowed):
        TDARR.match(request)


_TDARR_BODY = '{"data": {"collection": "FileJSONDB", "mode": "getById", "docID": "x"}}'


@pytest.mark.parametrize(
    "content",
    [
        b"\xef\xbb\xbf" + _TDARR_BODY.encode(),
        _TDARR_BODY.encode("utf-16"),
        _TDARR_BODY.encode("utf-16-le"),
        _TDARR_BODY.encode("utf-32"),
        _TDARR_BODY.replace('"x"', '"\ud800"').encode("utf-8", "surrogatepass"),
        _TDARR_BODY.replace('"x"', '"x\xff"').encode("latin-1"),
    ],
    ids=["utf-8-bom", "utf-16", "utf-16-le", "utf-32", "encoded-surrogate", "invalid-byte"],
)
def test_a_json_body_that_is_not_strict_utf_8_is_refused(content: bytes) -> None:
    # json.loads on bytes guesses UTF-16 or UTF-32 and takes a BOM (#4).
    request = _req(
        "POST",
        f"{BASE}/api/v2/cruddb",
        content=content,
        headers={"content-type": "application/json"},
    )
    with pytest.raises(RequestNotAllowed):
        TDARR.match(request)


def test_a_strict_utf_8_json_body_still_matches() -> None:
    content = _TDARR_BODY.replace('"x"', '"caf\u00e9"').encode()
    request = _req(
        "POST",
        f"{BASE}/api/v2/cruddb",
        content=content,
        headers={"content-type": "application/json"},
    )
    assert TDARR.match(request).name == "file"


def test_a_path_may_end_in_one_slash_and_then_only_that_path_matches() -> None:
    rule = RequestRule("r", "POST", "/api/", body=BodyKind.JSON, fixed_body={"cmd": "status"})
    requests = RequestList(kind="svc", rules=(rule,))
    built = build_request(requests, "r", "http://192.0.2.10:1")
    assert built.url.raw_path == b"/api/"
    assert requests.match(built) is rule
    for path in ("/api", "/api//", "/api/x", "/"):
        other = httpx.Request("POST", f"http://192.0.2.10:1{path}", json={"cmd": "status"})
        with pytest.raises(RequestNotAllowed):
            requests.match(other)


@pytest.mark.parametrize("path", ["/", "//", "/a//", "/a///", "/a//b", "//a"])
def test_any_other_empty_segment_in_a_rule_path_is_refused(path: str) -> None:
    with pytest.raises(ValueError, match="bad path segment"):
        RequestRule("r", "GET", path)


def test_a_closing_slash_rule_works_under_a_base_url_with_a_path() -> None:
    rule = RequestRule("r", "POST", "/api/", body=BodyKind.JSON, fixed_body={"cmd": "status"})
    requests = RequestList(kind="svc", rules=(rule,))
    base = "http://192.0.2.10:1/tf"
    built = build_request(requests, "r", base)
    assert built.url.raw_path == b"/tf/api/"
    assert requests.match(built, "/tf") is rule
    for path in ("/tf/api", "/api/", "/tf/tf/api/", "/tfx/api/", "/tf//api/"):
        other = httpx.Request("POST", f"http://192.0.2.10:1{path}", json={"cmd": "status"})
        with pytest.raises(RequestNotAllowed):
            requests.match(other, "/tf")


@pytest.mark.parametrize(
    "path", ["/api/.", "/api/..", "/api/%2e", "/api/%2E%2E", "/api%2F", "/api/%2F"]
)
def test_a_closing_slash_rule_refuses_a_dot_or_an_encoded_slash_after_it(path: str) -> None:
    rule = RequestRule("r", "POST", "/api/", body=BodyKind.JSON, fixed_body={"cmd": "status"})
    requests = RequestList(kind="svc", rules=(rule,))
    request = httpx.Request("POST", f"http://192.0.2.10:1{path}", json={"cmd": "status"})
    with pytest.raises(RequestNotAllowed):
        requests.match(request)


def test_a_trailing_slash_is_part_of_a_pinned_path() -> None:
    rules = RequestList(kind="slash", rules=(RequestRule("status", "GET", "/api/"),))
    assert rules.match(httpx.Request("GET", f"{BASE}/api/")).name == "status"
    for path in ("/api", "/api//", "/api/x", "/"):
        with pytest.raises(RequestNotAllowed):
            rules.match(httpx.Request("GET", f"{BASE}{path}"))


@pytest.mark.parametrize("path", ["/", "//", "/api//", "/a//b", "//api"])
def test_an_empty_segment_other_than_one_trailing_slash_is_not_a_valid_pin(path: str) -> None:
    with pytest.raises(ValueError, match="bad path segment"):
        RequestRule("x", "GET", path)
