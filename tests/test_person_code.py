"""A code for a person, the same in every app that knows their media server account (#534).

Each app is run on hand-built answers through the same guarded client the server uses. Which id is
the same account in each app is read from the apps' sources and set out in ``mcparr.person_code``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from kind_harness import TEST_SECRET, call, dumped
from mcp import Client
from pydantic import ValidationError

from mcparr import download_code, person_code
from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import mediabrowser as mb
from mcparr.kinds import plex as px
from mcparr.kinds import seerr as se
from mcparr.kinds import tautulli as ta
from mcparr.kinds import tracearr as tr
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.plex import PLEX
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.tautulli import TAUTULLI
from mcparr.kinds.tracearr import TRACEARR
from mcparr.runtime import load_runtime
from mcparr.service import McpService
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

ACCOUNT = 4_821_377  # a plex.tv account id
GUID = "0123456789abcdef0123456789abcdef"
OTHER_GUID = "fedcba9876543210fedcba9876543210"
API = "/api/v2/public"
SERVER = "3a7c91d4-62b8-4f05-9e1a-d84b0c7f2e56"
OTHER_SERVER = "9b1d52e0-7c3a-4e8f-a6d4-1f20b3c4d5e6"


# --- the module -----------------------------------------------------------------------------------


def test_a_code_has_its_own_form_that_is_not_a_download_codes() -> None:
    found = person_code.code("plex", ACCOUNT)
    assert found is not None
    assert re.fullmatch(r"pn-[a-hj-km-np-z2-9]{9}", found)
    assert person_code.is_code(found)
    assert not download_code.is_code(found)
    assert not person_code.is_code(download_code.code(GUID * 2))
    assert not set("il01o") & set(found[3:])


@pytest.mark.parametrize("given", [ACCOUNT, str(ACCOUNT), f" {ACCOUNT} "])
def test_a_plex_account_id_gives_one_code_as_a_number_or_its_text(given: object) -> None:
    assert person_code.code("plex", given) == person_code.code("plex", ACCOUNT)


@pytest.mark.parametrize(
    "given",
    [GUID.upper(), f" {GUID} ", "01234567-89ab-cdef-0123-456789abcdef"],
)
def test_a_guid_gives_one_code_in_any_case_and_with_or_without_dashes(given: str) -> None:
    assert person_code.code("jellyfin", given) == person_code.code("jellyfin", GUID)


def test_the_same_id_of_another_kind_of_server_is_another_person() -> None:
    assert person_code.code("jellyfin", GUID) != person_code.code("emby", GUID)
    assert person_code.code("jellyfin", GUID) != person_code.code("jellyfin", OTHER_GUID)
    assert person_code.code("plex", 12) != person_code.code("plex", 13)


@pytest.mark.parametrize(
    ("server", "given"),
    [
        ("plex", 1),  # the server's owner, in Plex's own answers: not a person
        ("plex", "1"),
        ("plex", " 1 "),
        ("plex", 0),
        ("plex", -5),
        ("plex", True),
        ("plex", "12a"),
        ("plex", "012"),
        ("plex", 1.5),
        ("plex", "1" * 13),
        ("plex", None),
        ("plex", GUID),
        ("jellyfin", ACCOUNT),
        ("jellyfin", "12"),
        ("jellyfin", GUID[:-1]),
        ("jellyfin", GUID + "0"),
        ("jellyfin", "g" * 32),
        ("jellyfin", "0" * 32),
        ("jellyfin", "00000000-0000-0000-0000-000000000000"),
        ("jellyfin", None),
        ("jellyfin", 5),
        ("emby", 12),
        ("emby", "fake-user-guid"),
        ("tautulli", ACCOUNT),
        ("", ACCOUNT),
    ],
)
def test_an_id_that_is_not_in_its_form_gets_no_code(server: str, given: object) -> None:
    assert person_code.code(server, given) is None


def test_the_code_depends_on_the_installations_secret_and_on_no_other_label() -> None:
    mine = person_code.code("plex", ACCOUNT)
    with person_code.deriving(b"another installation"):
        assert person_code.code("plex", ACCOUNT) != mine
    # The same message under the download key is not the person's code: the label differs.
    with download_code.deriving(TEST_SECRET):
        key = download_code._KEY.get()
    assert key is not None
    assert mine == person_code.PREFIX + download_code.letters(
        download_code.derive_key(TEST_SECRET, person_code._LABEL), f"plex\x00{ACCOUNT}".encode()
    )
    assert mine != person_code.PREFIX + download_code.letters(key, f"plex\x00{ACCOUNT}".encode())


def test_a_code_cannot_be_made_outside_a_call() -> None:
    from mcparr import person_code as module

    token = module._KEY.set(None)
    try:
        with pytest.raises(RuntimeError, match="inside a tool call"):
            module.code("plex", ACCOUNT)
    finally:
        module._KEY.reset(token)


# --- one answer of each app -----------------------------------------------------------------------


def seerr_user(**fields: Any) -> dict[str, Any]:
    return {
        "id": 7,
        "email": "viewer@example.com",
        "displayName": "Example Viewer",
        "userType": 1,
        "plexId": ACCOUNT,
        "jellyfinUserId": None,
        **fields,
    }


async def seerr_person(user: dict[str, Any]) -> str | None:
    request = {
        "id": 12,
        "status": 2,
        "type": "movie",
        "is4k": False,
        "createdAt": "2026-12-01T10:00:00.000Z",
        "media": {"id": 40, "mediaType": "movie", "tmdbId": 603, "status": 5},
        "requestedBy": user,
    }
    listed = {"pageInfo": {"results": 1}, "results": [request]}
    output, _ = await call(SEERR, "seerr_requests", {"/api/v1/request": listed})
    assert isinstance(output, se.Requests)
    return output.requests[0].person


async def tautulli_people() -> tuple[str | None, str | None]:
    def envelope(data: object) -> dict[str, Any]:
        return {"response": {"result": "success", "data": data}}

    session = {
        "user_id": ACCOUNT,
        "friendly_name": "Example Viewer",
        "title": "T",
        "state": "playing",
    }
    play = {"user_id": str(ACCOUNT), "friendly_name": "Example Viewer", "full_title": "T"}
    answers = {
        "/api/v2": lambda r: httpx.Response(
            200,
            json=envelope(
                {"sessions": [session]}
                if r.url.params["cmd"] == "get_activity"
                else {"data": [play], "recordsFiltered": 1}
            ),
        )
    }
    seen, _ = await call(TAUTULLI, "tautulli_activity", answers)
    played, _ = await call(TAUTULLI, "tautulli_history", answers)
    assert isinstance(seen, ta.Activity)
    assert isinstance(played, ta.History)
    return seen.sessions[0].person, played.items[0].person


async def plex_person(account: object) -> str | None:
    meta = {
        "ratingKey": "5",
        "type": "movie",
        "title": "Example Film",
        "User": {"id": account, "title": "Example Viewer"},
        "Player": {"state": "playing"},
        "Session": {"location": "lan"},
    }
    answer = {"MediaContainer": {"size": 1, "Metadata": [meta]}}
    output, _ = await call(PLEX, "plex_sessions", {"/status/sessions": answer})
    assert isinstance(output, px.Sessions)
    return output.sessions[0].person


async def jellyfin_person(kind: object, route: str, user: object, **extra: object) -> str | None:
    session = {
        "Id": "s1",
        "UserId": user,
        "UserName": "Example Viewer",
        "NowPlayingItem": {"Id": "a" * 32, "Name": "Film", "Type": "Movie"},
        "PlayState": {},
    }
    output, _ = await call(kind, route, {"/Sessions": [session], "/emby/Sessions": [session]})  # type: ignore[arg-type]
    assert isinstance(output, mb.Sessions)
    return output.sessions[0].person


async def test_every_app_gives_one_person_one_code_by_the_account_it_knows() -> None:
    expected = person_code.code("plex", ACCOUNT)
    assert expected is not None
    assert await seerr_person(seerr_user()) == expected
    assert await tautulli_people() == (expected, expected)
    # Plex's sessions give a shared user's plex.tv id (the owner is 1: see below).
    assert await plex_person(str(ACCOUNT)) == expected
    assert await plex_person(ACCOUNT) == expected


async def test_jellyfin_and_emby_accounts_match_seerrs_jellyfin_user_id() -> None:
    jelly = person_code.code("jellyfin", GUID)
    assert jelly is not None
    seerr = await seerr_person(seerr_user(userType=3, plexId=None, jellyfinUserId=GUID))
    assert seerr == jelly
    # Seerr writes the id as the server returned it: dashes and capitals do not make another.
    dashed = "01234567-89AB-CDEF-0123-456789ABCDEF"
    assert await seerr_person(seerr_user(userType=3, plexId=None, jellyfinUserId=dashed)) == jelly
    assert await jellyfin_person(JELLYFIN, "jellyfin_sessions", GUID) == jelly
    emby = person_code.code("emby", GUID)
    assert emby != jelly
    assert await seerr_person(seerr_user(userType=4, plexId=None, jellyfinUserId=GUID)) == emby
    assert await jellyfin_person(EMBY, "emby_sessions", GUID) == emby


@pytest.mark.parametrize(
    "user",
    [
        seerr_user(userType=2, plexId=None),  # a local user has no media server account
        seerr_user(userType=2),  # a local user with a stale plexId is still not that account
        seerr_user(plexId=None),
        seerr_user(plexId=1),
        seerr_user(userType=3, plexId=None, jellyfinUserId=None),
        seerr_user(userType=3, plexId=ACCOUNT, jellyfinUserId=None),
        seerr_user(userType=3, plexId=None, jellyfinUserId="not-a-guid"),
        seerr_user(userType=9),
        seerr_user(userType=None),
        "viewer",
        None,
    ],
)
async def test_seerr_gives_no_code_where_it_has_no_media_server_account(user: Any) -> None:
    assert await seerr_person(user) is None


async def test_plexs_owner_has_no_code_in_any_app_that_gives_the_local_id() -> None:
    assert await plex_person("1") is None
    assert await plex_person(1) is None
    assert await plex_person(None) is None


async def test_a_plex_user_and_a_jellyfin_user_are_never_one_person() -> None:
    # A Plex account id that is a number and a GUID are not forms of each other.
    assert await jellyfin_person(JELLYFIN, "jellyfin_sessions", str(ACCOUNT)) is None
    assert await jellyfin_person(JELLYFIN, "jellyfin_sessions", None) is None


async def test_a_jellyfin_log_names_the_account_and_emby_reads_it_by_its_number() -> None:
    def stop(user: object) -> dict[str, Any]:
        return {
            "Id": 5,
            "Type": "VideoPlaybackStopped",
            "Date": "2025-12-16T17:00:00Z",
            "UserId": user,
            "ItemId": "a" * 32,
        }

    item = {"Items": [{"Id": "a" * 32, "Name": "Film", "Type": "Movie"}], "TotalRecordCount": 1}
    jelly, _ = await call(
        JELLYFIN,
        "jellyfin_history",
        {
            "/System/ActivityLog/Entries": {"Items": [stop(GUID)], "TotalRecordCount": 1},
            "/Users": [{"Name": "Example Viewer", "Id": GUID}],
            "/Items": item,
        },
    )
    assert isinstance(jelly, mb.History)
    assert jelly.items[0].person == person_code.code("jellyfin", GUID)
    emby, _ = await call(
        EMBY,
        "emby_history",
        {
            "/emby/System/ActivityLog/Entries": {"Items": [stop(12)], "TotalRecordCount": 1},
            "/emby/Users/12": {"Name": "Example Viewer", "Id": GUID},
            "/emby/Items": item,
        },
    )
    assert isinstance(emby, mb.History)
    assert emby.items[0].person == person_code.code("emby", GUID)
    # Emby's own number for the user is no account id: with no answer for it, no code.
    none, _ = await call(
        EMBY,
        "emby_history",
        {
            "/emby/System/ActivityLog/Entries": {"Items": [stop(12)], "TotalRecordCount": 1},
            "/emby/Items": item,
        },
    )
    assert isinstance(none, mb.History)
    assert none.items[0].person is None


# --- Tracearr -------------------------------------------------------------------------------------


def account(server_user: str, kind: str, external: object, server: str = SERVER) -> dict[str, Any]:
    return {
        "server_id": server,
        "server_type": kind,
        "server_user_id": server_user,
        "external_user_id": external,
        "username": "Example Viewer",
        "removed_at": None,
    }


def users(*identities: tuple[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {
        "data": [
            {
                "id": identity,
                "username": "viewer",
                "identity_name": "Example Viewer",
                "email": "viewer@example.com",
                "plex_account_id": "999",
                "accounts": accounts,
            }
            for identity, accounts in identities
        ],
        "meta": {"nextCursor": None, "pageSize": 100},
    }


IDENTITY = "11111111-1111-4111-8111-111111111111"
OTHER_IDENTITY = "22222222-2222-4222-8222-222222222222"
SU = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER_SU = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
THIRD_SU = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def play_of(server_user: str, identity: str = IDENTITY, **fields: Any) -> dict[str, Any]:
    return {
        "id": "e5b20f68-1c49-47d3-8a6e-0f93d2b7c1a8",
        "server_id": SERVER,
        "server_name": "Harbor",
        "server_type": "plex",
        "media_type": "movie",
        "media_title": "Example Film",
        "started_at": "2026-12-16T16:00:00.000Z",
        "duration_ms": 2_100_000,
        "user": {"id": identity, "server_user_id": server_user, "username": "Example Viewer"},
        **fields,
    }


def history(*plays: dict[str, Any]) -> dict[str, Any]:
    return {"data": list(plays), "meta": {"nextCursor": None, "pageSize": 25}}


async def test_tracearr_names_a_plays_person_by_the_accounts_media_server_id() -> None:
    answers = {
        f"{API}/history": history(play_of(SU), play_of(OTHER_SU, OTHER_IDENTITY)),
        f"{API}/users": users(
            (IDENTITY, [account(SU, "plex", str(ACCOUNT))]),
            (OTHER_IDENTITY, [account(OTHER_SU, "plex", "1")]),
        ),
    }
    output, context = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    shown, owner = output.items
    assert shown.person == person_code.code("plex", ACCOUNT)
    # The owner of a Plex server is 1 there, a local id and not a person.
    assert owner.person is None
    users_request = next(r for r in context.sent if r.url.path == f"{API}/users")
    assert dict(users_request.url.params) == {"include_removed": "true", "pageSize": "100"}
    # No name, mail or id is added: the Tracearr account ids and the identity's mail stay out.
    text = dumped(output)
    for secret in (str(ACCOUNT), "viewer@example.com", "999"):
        assert secret not in text


async def test_the_same_account_through_two_tracearr_users_is_one_person() -> None:
    # One Plex account on two Plex servers is two Tracearr users and one person.
    answers = {
        f"{API}/history": history(play_of(SU), play_of(OTHER_SU, OTHER_IDENTITY)),
        f"{API}/users": users(
            (IDENTITY, [account(SU, "plex", ACCOUNT)]),
            (OTHER_IDENTITY, [account(OTHER_SU, "plex", ACCOUNT, OTHER_SERVER)]),
        ),
    }
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert output.items[0].person == output.items[1].person is not None


async def test_the_same_name_on_two_servers_stays_two_people() -> None:
    answers = {
        f"{API}/history": history(play_of(SU), play_of(OTHER_SU, OTHER_IDENTITY)),
        f"{API}/users": users(
            (IDENTITY, [account(SU, "jellyfin", GUID)]),
            (OTHER_IDENTITY, [account(OTHER_SU, "jellyfin", OTHER_GUID, OTHER_SERVER)]),
        ),
    }
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    first, second = (p.person for p in output.items)
    assert first is not None
    assert second is not None
    assert first != second
    assert output.items[0].user == output.items[1].user  # the same name, shown the same


async def test_an_identity_with_accounts_on_two_kinds_of_server_gives_each_play_its_own() -> None:
    answers = {
        f"{API}/history": history(play_of(SU), play_of(OTHER_SU)),
        f"{API}/users": users(
            (IDENTITY, [account(SU, "plex", ACCOUNT), account(OTHER_SU, "jellyfin", GUID)])
        ),
    }
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert output.items[0].person == person_code.code("plex", ACCOUNT)
    assert output.items[1].person == person_code.code("jellyfin", GUID)


async def test_a_play_of_an_account_tracearr_does_not_list_has_no_person() -> None:
    answers = {
        f"{API}/history": history(play_of(THIRD_SU)),
        f"{API}/users": users((IDENTITY, [account(SU, "plex", ACCOUNT)])),
    }
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert output.items[0].person is None


@pytest.mark.parametrize("answer", [None, "x", {"data": "x"}, {"data": [1, "x"]}])
async def test_a_users_route_that_gives_nothing_usable_gives_no_person_and_no_error(
    answer: object,
) -> None:
    answers = {f"{API}/history": history(play_of(SU)), f"{API}/users": answer}
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert output.items[0].person is None


async def test_a_tracearr_without_the_users_route_still_answers() -> None:
    output, _ = await call(TRACEARR, "tracearr_history", {f"{API}/history": history(play_of(SU))})
    assert isinstance(output, tr.History)
    assert output.returned == 1
    assert output.items[0].person is None


async def test_the_users_are_read_only_until_the_accounts_wanted_are_found() -> None:
    def page(cursor: str | None) -> dict[str, Any]:
        found = users((IDENTITY, [account(SU, "plex", ACCOUNT)]))
        found["meta"]["nextCursor"] = cursor
        return found

    calls: list[str | None] = []

    def route(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params.get("cursor"))
        return httpx.Response(200, json=page("bmV4dA"))

    output, _ = await call(
        TRACEARR,
        "tracearr_history",
        {f"{API}/history": history(play_of(SU)), f"{API}/users": route},
    )
    assert isinstance(output, tr.History)
    assert output.items[0].person is not None
    assert calls == [None]  # found on the first page: no more is read
    calls.clear()
    await call(
        TRACEARR,
        "tracearr_history",
        {f"{API}/history": history(play_of(THIRD_SU)), f"{API}/users": route},
    )
    assert len(calls) == tr.MAX_USER_PAGES  # never found: a bounded number of pages


async def test_violations_have_the_person_too() -> None:
    violation = {
        "id": "33333333-3333-4333-8333-333333333333",
        "severity": "high",
        "created_at": "2026-12-16T16:00:00.000Z",
        "acknowledged_at": None,
        "rule": {"id": "r", "name": "Rule"},
        "server": {"id": SERVER, "name": "Harbor", "type": "plex"},
        "user": {"id": IDENTITY, "server_user_id": SU, "username": "Example Viewer"},
        "data": {},
    }
    answers = {
        f"{API}/violations": {"data": [violation], "meta": {"nextCursor": None}},
        f"{API}/users": users((IDENTITY, [account(SU, "plex", ACCOUNT)])),
    }
    output, _ = await call(TRACEARR, "tracearr_violations", answers)
    assert isinstance(output, tr.Violations)
    assert output.items[0].person == person_code.code("plex", ACCOUNT)


async def test_the_same_person_asked_who_asked_and_did_they_watch() -> None:
    requested = await seerr_person(seerr_user())
    answers = {
        f"{API}/history": history(play_of(SU)),
        f"{API}/users": users((IDENTITY, [account(SU, "plex", str(ACCOUNT))])),
    }
    watched, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(watched, tr.History)
    assert requested is not None
    assert watched.items[0].person == requested


# --- the filter -----------------------------------------------------------------------------------


async def test_a_person_filter_finds_the_one_tracearr_user_and_sends_its_id() -> None:
    code = person_code.code("plex", ACCOUNT)
    assert code is not None
    answers = {
        f"{API}/history": history(play_of(SU)),
        f"{API}/violations": {"data": [], "meta": {"nextCursor": None}},
        f"{API}/watched-media": {"data": [], "meta": {"nextCursor": None}},
        f"{API}/users": users(
            (OTHER_IDENTITY, [account(OTHER_SU, "plex", "77")]),
            (IDENTITY, [account(SU, "plex", ACCOUNT)]),
        ),
    }
    for name, path, extra in (
        ("tracearr_history", "history", {}),
        ("tracearr_violations", "violations", {}),
        ("tracearr_watched", "watched-media", {"view": "watched"}),
    ):
        _, context = await call(TRACEARR, name, answers, {"person": code, **extra})
        sent = next(r for r in context.sent if r.url.path == f"{API}/{path}")
        assert sent.url.params["user_id"] == IDENTITY, name
        assert "person" not in dict(sent.url.params)


async def test_a_person_no_tracearr_user_is_says_so_and_asks_nothing_else() -> None:
    code = person_code.code("plex", 555)
    answers = {
        f"{API}/history": history(play_of(SU)),
        f"{API}/users": users((IDENTITY, [account(SU, "plex", ACCOUNT)])),
    }
    with pytest.raises(ToolError, match="no Tracearr user has that code"):
        await call(TRACEARR, "tracearr_history", answers, {"person": code})


async def test_a_person_who_is_more_than_one_tracearr_user_is_not_guessed_at() -> None:
    code = person_code.code("plex", ACCOUNT)
    answers = {
        f"{API}/history": history(play_of(SU)),
        f"{API}/users": users(
            (IDENTITY, [account(SU, "plex", ACCOUNT)]),
            (OTHER_IDENTITY, [account(OTHER_SU, "plex", ACCOUNT, OTHER_SERVER)]),
        ),
    }
    with pytest.raises(ToolError, match=r"2 Tracearr users are this person; give user_id"):
        await call(TRACEARR, "tracearr_history", answers, {"person": code})


@pytest.mark.parametrize(
    "arguments",
    [
        {"person": str(ACCOUNT)},  # an id is not accepted, only a code
        {"person": GUID},
        {"person": "dl-k3m9x2pq7"},  # a download's code is not a person's
        {"person": "pn-K3M9X2PQ7"},
        {"person": "pn-k3m9x2pq"},
        {"person": "pn-k3m9x2pq7x"},
        {"person": "pn-0il1oooo0"},
        {"person": ""},
        {"person": 5},
        {"person": "pn-k3m9x2pq7", "user_id": IDENTITY},
    ],
)
async def test_the_person_argument_takes_the_form_of_a_code_only(arguments: dict[str, Any]) -> None:
    for name in ("tracearr_history", "tracearr_violations", "tracearr_watched"):
        with pytest.raises(ValidationError):
            await call(TRACEARR, name, {}, arguments)


async def test_a_wrong_person_argument_is_told_how_a_code_looks() -> None:
    with pytest.raises(ValidationError, match=r"not a person code\. Give a `person` value an app"):
        await call(TRACEARR, "tracearr_history", {}, {"person": str(ACCOUNT)})


async def test_the_top_view_and_a_single_violation_take_no_person() -> None:
    with pytest.raises(ValidationError):
        await call(TRACEARR, "tracearr_watched", {}, {"view": "top", "person": "pn-k3m9x2pq7"})
    with pytest.raises(ValidationError):
        await call(
            TRACEARR,
            "tracearr_violations",
            {},
            {"violation_id": IDENTITY, "person": "pn-k3m9x2pq7"},
        )


# --- privacy --------------------------------------------------------------------------------------


async def test_no_account_id_or_name_is_added_to_any_answer() -> None:
    seen, played = await tautulli_people()
    assert seen is not None
    assert played is not None
    # What each answer shows of the person is the code, and not the id it was made from.
    listed = {
        "pageInfo": {"results": 1},
        "results": [
            {
                "id": 1,
                "status": 2,
                "type": "movie",
                "media": {"id": 1, "mediaType": "movie", "tmdbId": 603},
                "requestedBy": seerr_user(),
            }
        ],
    }
    output, _ = await call(SEERR, "seerr_requests", {"/api/v1/request": listed})
    text = dumped(output)
    assert str(ACCOUNT) not in text
    assert "viewer@example.com" not in text
    mine = person_code.code("plex", ACCOUNT)
    assert mine is not None
    assert mine in text


def test_the_person_field_says_what_it_is_in_each_output() -> None:
    for model in (se.Request, ta.Session, ta.Play, px.Session, mb.Session, mb.Play, tr.Play):
        field = model.model_fields["person"]
        assert field.description is not None
        assert person_code.DESCRIPTION in field.description, model


# --- the codes are pinned -------------------------------------------------------------------------

PINNED_SECRET = b"a made-up secret for pinned codes"


def test_the_download_codes_are_pinned_for_a_made_up_secret() -> None:
    hashes = {
        "8c212779b4abde7c6bc608063a0d008b7e40ce32": "dl-zzz5d6xvn",
        "0123456789abcdef0123456789abcdef01234567": "dl-gdj7mvgw2",
        "fedcba9876543210fedcba9876543210fedcba98": "dl-y2u85zaet",
    }
    with download_code.deriving(PINNED_SECRET):
        assert {h: download_code.code(h) for h in hashes} == hashes


def test_the_person_codes_are_pinned_for_a_made_up_secret() -> None:
    with person_code.deriving(PINNED_SECRET):
        assert person_code.code("plex", 4821377) == "pn-m9fz5ph8w"
        assert person_code.code("jellyfin", GUID) == "pn-wuubveepq"
        assert person_code.code("emby", GUID) == "pn-965pg2prk"


# --- the wiring through the real service ----------------------------------------------------------

SEERR_URL = "http://192.0.2.30:5055"
TAUTULLI_URL = "http://192.0.2.31:8181"
SONARR_URL = "http://192.0.2.10:8989"
HASH = "8c212779b4abde7c6bc608063a0d008b7e40ce32"


def _service_handler(request: httpx.Request) -> httpx.Response:
    if request.url.host == "192.0.2.30" and request.url.path == "/api/v1/request":
        row = {
            "id": 1,
            "status": 2,
            "type": "movie",
            "media": {"id": 1, "mediaType": "movie", "tmdbId": 603},
            "requestedBy": seerr_user(),
        }
        return httpx.Response(200, json={"pageInfo": {"results": 1}, "results": [row]})
    if request.url.host == "192.0.2.31" and request.url.path == "/api/v2":
        play = {"user_id": ACCOUNT, "friendly_name": "Example Viewer", "full_title": "T"}
        data = {"data": [play], "recordsFiltered": 1}
        return httpx.Response(200, json={"response": {"result": "success", "data": data}})
    if request.url.host == "192.0.2.10" and request.url.path == "/api/v3/queue":
        row = {
            "id": 1,
            "title": "Show.S01E01",
            "downloadId": HASH.upper(),
            "status": "downloading",
            "size": 100,
            "sizeleft": 50,
        }
        body = {"page": 1, "pageSize": 500, "totalRecords": 1, "records": [row]}
        return httpx.Response(200, json=body)
    return httpx.Response(404)


async def test_a_call_through_the_real_service_derives_both_kinds_of_code(tmp_path: Path) -> None:
    """Taking either ``deriving`` out of ``McpService._run`` fails every tool that makes a code, in
    production, and no test of a kind alone sees it (the harness derives the keys itself)."""
    kinds = {"seerr": SEERR, "tautulli": TAUTULLI, "sonarr": SONARR, "radarr": RADARR}
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "instances": [
                    {
                        "kind": "seerr",
                        "name": "req",
                        "url": SEERR_URL,
                        "credential": {"api_key": {"env": "FAKE_KEY"}},
                    },
                    {
                        "kind": "tautulli",
                        "name": "tt",
                        "url": TAUTULLI_URL,
                        "credential": {"api_key": {"env": "FAKE_KEY"}},
                    },
                    {
                        "kind": "sonarr",
                        "name": "tv",
                        "url": SONARR_URL,
                        "credential": {"api_key": {"env": "FAKE_KEY"}},
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    db = Database(tmp_path / "mcparr.db")
    for url in (SEERR_URL, TAUTULLI_URL, SONARR_URL):
        db.confirm_binding("env:FAKE_KEY", url)
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in kinds.items()},
        tools=tool_names(kinds),
        env={"FAKE_KEY": "fake-api-key-0000"},
        create_credentials=True,
    )
    service = McpService(
        runtime=runtime,
        kinds=kinds,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(_service_handler),
    )
    async with Client(service.server, mode="legacy") as client:
        asked = await client.call_tool("seerr_requests", {})
        played = await client.call_tool("tautulli_history", {})
        queued = await client.call_tool("sonarr_queue", {})
    for result in (asked, played, queued):
        assert not result.is_error, result
        assert result.structured_content is not None
    secret = runtime.credentials.install_secret
    with person_code.deriving(secret), download_code.deriving(secret):
        expected = person_code.code("plex", ACCOUNT)
        download = download_code.code(HASH)
    assert expected is not None
    assert asked.structured_content is not None
    assert played.structured_content is not None
    assert queued.structured_content is not None
    assert asked.structured_content["requests"][0]["person"] == expected
    assert played.structured_content["items"][0]["person"] == expected
    assert queued.structured_content["items"][0]["download"] == download


# --- when Tracearr's users cannot be read, or are not all read ------------------------------------


def _failing(status: int) -> Any:
    return lambda _request: httpx.Response(status, json={"message": "secret detail"})


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "Tracearr refused the API key"),
        (403, "the API key is not an owner account's"),
        (404, "this Tracearr has no users route (an older release)"),
        (429, "Tracearr's limit on requests for this key was reached"),
        (500, "Tracearr answered HTTP 500"),
    ],
)
async def test_a_filter_whose_users_cannot_be_read_says_so_and_not_that_none_is_the_person(
    status: int, reason: str
) -> None:
    code = person_code.code("plex", ACCOUNT)
    answers = {f"{API}/history": history(play_of(SU)), f"{API}/users": _failing(status)}
    for name in ("tracearr_history", "tracearr_violations", "tracearr_watched"):
        with pytest.raises(ToolError) as caught:
            await call(TRACEARR, name, answers, {"person": code})
        message = str(caught.value)
        assert "Tracearr's users could not be read" in message, name
        assert reason in message, name
        assert "no Tracearr user has that code" not in message, name
        assert "secret detail" not in message, name


async def test_a_filter_whose_users_answer_is_not_a_list_says_it_could_not_read_them() -> None:
    code = person_code.code("plex", ACCOUNT)
    answers = {f"{API}/history": history(play_of(SU)), f"{API}/users": {"data": "x"}}
    with pytest.raises(ToolError, match="could not be read: its answer was not in a form"):
        await call(TRACEARR, "tracearr_history", answers, {"person": code})


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
async def test_plays_say_why_person_is_null_when_the_users_could_not_be_read(status: int) -> None:
    answers = {f"{API}/history": history(play_of(SU)), f"{API}/users": _failing(status)}
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert output.items[0].person is None
    assert output.person_note is not None
    assert output.person_note.startswith("person is null where Tracearr's users could not be read")
    assert output.person_note in output.text()
    assert "secret detail" not in dumped(output)


async def test_a_failure_after_the_first_page_keeps_what_was_found_and_says_why() -> None:
    first = users((IDENTITY, [account(SU, "plex", ACCOUNT)]))
    first["meta"]["nextCursor"] = "bmV4dA"

    def route(request: httpx.Request) -> httpx.Response:
        if "cursor" in request.url.params:
            return httpx.Response(500)
        return httpx.Response(200, json=first)

    answers = {f"{API}/history": history(play_of(SU), play_of(THIRD_SU)), f"{API}/users": route}
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert output.items[0].person == person_code.code("plex", ACCOUNT)
    assert output.items[1].person is None
    assert output.person_note is not None
    assert "HTTP 500" in output.person_note


async def test_violations_and_one_violation_say_why_person_is_null_too() -> None:
    violation = {
        "id": "33333333-3333-4333-8333-333333333333",
        "severity": "high",
        "created_at": "2026-12-16T16:00:00.000Z",
        "rule": {"id": "r", "name": "Rule"},
        "server": {"id": SERVER, "name": "Harbor", "type": "plex"},
        "user": {"id": IDENTITY, "server_user_id": SU, "username": "Example Viewer"},
        "data": {},
    }
    answers = {
        f"{API}/violations": {"data": [violation], "meta": {"nextCursor": None}},
        f"{API}/violations/{violation['id']}": violation,
        f"{API}/users": _failing(404),
    }
    many, _ = await call(TRACEARR, "tracearr_violations", answers)
    one, _ = await call(TRACEARR, "tracearr_violations", answers, {"violation_id": violation["id"]})
    for output in (many, one):
        assert isinstance(output, tr.Violations)
        assert output.items[0].person is None
        assert output.person_note is not None
        assert "no users route" in output.person_note
    ok, _ = await call(
        TRACEARR,
        "tracearr_violations",
        {**answers, f"{API}/users": users((IDENTITY, [account(SU, "plex", ACCOUNT)]))},
        {"violation_id": violation["id"]},
    )
    assert isinstance(ok, tr.Violations)
    assert ok.items[0].person == person_code.code("plex", ACCOUNT)
    assert ok.person_note is None


def _crowd(page: int) -> dict[str, Any]:
    """A page of 100 Tracearr users, none of whom is the one looked for."""
    found = users(
        *(
            (
                f"00000000-0000-4000-8000-{page:04d}{n:08d}",
                [
                    account(
                        f"00000001-0000-4000-8000-{page:04d}{n:08d}", "plex", 500 + page * 100 + n
                    )
                ],
            )
            for n in range(tr.USERS_PAGE)
        )
    )
    found["meta"]["nextCursor"] = f"cGFnZQ{page}"
    return found


def test_the_users_read_is_five_pages_of_a_hundred() -> None:
    # A change of either number changes how many users a person code can reach.
    assert (tr.MAX_USER_PAGES, tr.USERS_PAGE) == (5, 100)


async def test_the_users_are_read_five_pages_and_no_more_and_the_filter_says_how_far() -> None:
    pages: list[str | None] = []
    sizes: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params.get("cursor")
        pages.append(cursor)
        sizes.append(request.url.params["pageSize"])
        return httpx.Response(200, json=_crowd(len(pages)))

    answers = {f"{API}/history": history(play_of(SU)), f"{API}/users": route}
    with pytest.raises(ToolError) as caught:
        await call(TRACEARR, "tracearr_history", answers, {"person": person_code.code("plex", 77)})
    assert len(pages) == 5
    assert pages[0] is None
    assert pages[1:] == ["cGFnZQ1", "cGFnZQ2", "cGFnZQ3", "cGFnZQ4"]
    assert set(sizes) == {"100"}
    message = str(caught.value)
    assert "not among the first 500 Tracearr users" in message
    assert "no Tracearr user has that code" not in message
    assert "give user_id" in message


async def test_a_play_beyond_the_users_read_says_why_person_is_null() -> None:
    pages: list[str | None] = []

    def route(request: httpx.Request) -> httpx.Response:
        pages.append(request.url.params.get("cursor"))
        return httpx.Response(200, json=_crowd(len(pages)))

    answers = {f"{API}/history": history(play_of(THIRD_SU)), f"{API}/users": route}
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert len(pages) == 5
    assert output.items[0].person is None
    assert output.person_note is not None
    assert "not among the first 500 Tracearr users" in output.person_note
    assert "which is all that is read" in output.person_note


async def test_a_found_account_and_a_complete_list_give_no_note() -> None:
    answers = {
        f"{API}/history": history(play_of(SU), play_of(OTHER_SU)),
        f"{API}/users": users(
            (IDENTITY, [account(SU, "plex", ACCOUNT)]),
            (OTHER_IDENTITY, [account(OTHER_SU, "plex", "1")]),  # the owner: no code, no fault
        ),
    }
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert output.items[1].person is None
    assert output.person_note is None


async def test_a_complete_list_that_lacks_the_account_says_so() -> None:
    missing, _ = await call(
        TRACEARR,
        "tracearr_history",
        {f"{API}/history": history(play_of(THIRD_SU)), f"{API}/users": users()},
    )
    assert isinstance(missing, tr.History)
    assert missing.items[0].person is None
    assert missing.person_note == (
        "person is null for plays whose account Tracearr's users do not list "
        "(the whole list was read)"
    )
    assert missing.person_note in missing.text()


async def test_a_listed_account_without_a_code_ends_the_search_and_is_not_called_missing() -> None:
    """The owner of a Plex server is listed with the local id 1, which has no code. Listed is not
    found: the first page names the account, so no more is read and none is said to be missing."""
    pages: list[str | None] = []

    def route(request: httpx.Request) -> httpx.Response:
        pages.append(request.url.params.get("cursor"))
        page = users((OTHER_IDENTITY, [account(OTHER_SU, "plex", "1")]))
        page["meta"]["nextCursor"] = "bmV4dA"  # more users follow, which are not needed
        return httpx.Response(200, json=page)

    answers = {f"{API}/history": history(play_of(OTHER_SU, OTHER_IDENTITY)), f"{API}/users": route}
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert pages == [None]
    assert output.items[0].person is None
    assert output.person_note is None


# --- what the words say ---------------------------------------------------------------------------


def test_the_marker_and_the_code_are_told_apart_in_the_sentence_every_tool_carries() -> None:
    sentence = person_code.SENTENCE
    assert "the same marker means the same name" in sentence
    assert "the same code means the same account on a media server" in sentence
    assert "one marker and two codes" in sentence


def test_the_owner_is_said_to_be_missing_in_plexs_sessions_only() -> None:
    text = person_code.DESCRIPTION
    assert "plex_sessions gives the server's owner none" in text
    assert "in Seerr, Tautulli and Tracearr" in text
    plex = next(t for t in PLEX.tools if t.name == "plex_sessions").description
    assert "here (Plex calls the owner 1)" in plex
    assert "match Tautulli's and Tracearr's plays by code, not this tool's sessions" in plex
    tracearr = tr._PERSON
    assert "Plex server's owner" not in tracearr
    assert "1. The same name on two servers" in tracearr


def test_the_filter_says_it_also_returns_the_users_other_accounts() -> None:
    for model in (tr.HistoryInput, tr.ViolationsInput, tr.WatchedInput):
        description = model.model_fields["person"].description
        assert description is not None
        assert "also returns that user's plays on their other accounts" in description, model
        assert "whose person codes differ" in description, model
    assert "none is that person only when the whole list was read" in tr._PERSON_FILTER


@pytest.mark.parametrize(
    ("failure", "phrase"),
    [
        (httpx.ReadTimeout("slow"), "it did not answer in time"),
        (httpx.ConnectTimeout("slow"), "it did not answer in time"),
        (httpx.ConnectError("refused"), "it could not be reached"),
    ],
)
async def test_a_users_read_that_gets_no_answer_says_so_and_not_that_it_was_unreadable(
    failure: Exception, phrase: str
) -> None:
    def route(request: httpx.Request) -> httpx.Response:
        raise failure

    answers = {f"{API}/history": history(play_of(SU)), f"{API}/users": route}
    output, _ = await call(TRACEARR, "tracearr_history", answers)
    assert isinstance(output, tr.History)
    assert output.person_note is not None
    assert output.person_note.endswith(phrase)
    assert "not in a form" not in output.person_note
    with pytest.raises(ToolError, match=re.escape(f"could not be read: {phrase}")):
        await call(TRACEARR, "tracearr_history", answers, {"person": "pn-k3m9x2pq7"})
