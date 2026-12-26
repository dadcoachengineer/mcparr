"""One Save or Test marks every wrong field, those too that were once checked only after others
passed (#619). The check routes say the same and write nothing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from test_web_instances import SECRET, URL, Site, arr, create, revision
from test_web_settings import general, save

from mcparr.config import ENV_ALLOWED_HOSTS, ENV_ALLOWED_ORIGINS, NAME_RULE
from mcparr.kinds import KINDS
from mcparr.web import api, settings
from mcparr.web import instances as inst

pytestmark = pytest.mark.anyio

BAD_URL = "ftp://192.0.2.9"
HOSTS_WORDS = "must include localhost, which you are using now"
ORIGINS_WORDS = "must include http://localhost:9797, this page's origin"
ELSEWHERE = {
    "allowed_hosts": ["mcparr.example.com"],
    "allowed_origins": ["https://mcparr.example.com"],
}


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path, kinds={**FAKE_SERVICE_KINDS, "qbittorrent": KINDS["qbittorrent"]})


def files(site: Site) -> dict[str, bytes]:
    return {
        p.name: p.read_bytes()
        for p in site.data_dir.iterdir()
        if p.name in ("config.yaml", "credentials.json")
    }


def places(response: httpx.Response) -> list[tuple[str, str | None]]:
    assert response.status_code == 400, response.text
    return [(p["field"], p["key"]) for p in response.json()["problems"]]


async def check_general(c: httpx.AsyncClient, changes: dict[str, Any]) -> httpx.Response:
    server = {**(await general(c))["server"], **changes}
    return await c.post("/api/v1/settings/general/check", json={"server": server})


# --- Settings, General ----------------------------------------------------------------------------


@pytest.mark.parametrize("ask", [save, check_general])
async def test_a_wrong_port_does_not_hide_the_allowlists(site: Site, ask: Any) -> None:
    async with site.client() as c:
        before = files(site)
        answer = await ask(c, {"port": 70000, **ELSEWHERE})
    assert answer.status_code == 400
    assert answer.json()["problems"] == [
        {"field": "server", "key": "port", "message": "must be at most 65535"},
        {"field": "server", "key": "allowed_hosts", "message": HOSTS_WORDS},
        {"field": "server", "key": "allowed_origins", "message": ORIGINS_WORDS},
    ]
    assert answer.json()["error"] == "Port must be at most 65535"
    assert files(site) == before


async def test_the_problems_stand_in_the_order_of_the_section(site: Site) -> None:
    async with site.client() as c:
        answer = await check_general(c, {"log_retention_days": 0, **ELSEWHERE})
    assert [key for _, key in places(answer)] == [
        "allowed_hosts",
        "allowed_origins",
        "log_retention_days",
    ]


async def test_a_wrong_allowlist_has_one_sentence_of_its_own(site: Site) -> None:
    async with site.client() as c:
        answer = await check_general(c, {"allowed_hosts": ["http://x"], "port": 0})
    assert places(answer) == [("server", "port"), ("server", "allowed_hosts")]
    assert "no scheme" in answer.json()["problems"][1]["message"]


async def test_the_default_origins_are_not_judged_with_a_wrong_port(site: Site) -> None:
    # They are made from the port, so there is nothing to hold the page's origin against.
    async with site.client() as c:
        answer = await check_general(c, {"port": 0, "allowed_hosts": ["mcparr.example.com"]})
    assert places(answer) == [("server", "port"), ("server", "allowed_hosts")]


async def test_no_false_mark_where_the_default_origins_would_follow_the_port(site: Site) -> None:
    # A page on another port than the default: whether it will be allowed depends on the port.
    async with site.client() as c:
        server = {**(await general(c))["server"], "port": 0}
    ws = api._workspace(site.state)
    with pytest.raises(inst.InstanceError) as refused:
        settings.check_general(ws, server, site.env, "localhost", "http://localhost:1234")
    assert [p.key for p in refused.value.problems] == ["port"]


@pytest.mark.parametrize("name", [ENV_ALLOWED_HOSTS, ENV_ALLOWED_ORIGINS])
async def test_an_environment_list_is_judged_beside_a_wrong_port(tmp_path: Path, name: str) -> None:
    site = Site(tmp_path)
    async with site.client() as c:
        value = "elsewhere.example.com" if name == ENV_ALLOWED_HOSTS else "https://e.example.com"
        site.env[name] = value
        answer = await check_general(c, {"port": 0})
    key = "allowed_hosts" if name == ENV_ALLOWED_HOSTS else "allowed_origins"
    assert places(answer) == [("server", "port"), ("server", key)]


@pytest.mark.parametrize(
    "field",
    ["port", "activity_retention_days", "log_retention_days", "changed_credentials_held_days"],
)
async def test_the_null_the_page_sends_for_a_number_is_never_saved(site: Site, field: str) -> None:
    async with site.client() as c:
        before = files(site)
        answer = await save(c, {field: None})
        assert places(answer) == [("server", field)]
    assert files(site) == before


async def test_a_right_change_passes_the_check_and_is_not_written(site: Site) -> None:
    async with site.client() as c:
        before = files(site)
        answer = await check_general(c, {"log_level": "debug"})
    assert (answer.status_code, answer.json()) == (200, {})
    assert files(site) == before


def test_the_checks_are_no_saves() -> None:
    assert ("POST", "/settings/general/check") in api.NOT_SAVES
    assert ("POST", "/instances/check") in api.NOT_SAVES


# --- the instance form ----------------------------------------------------------------------------


async def check(
    c: httpx.AsyncClient, instance: dict[str, Any], saving: bool = True, **more: Any
) -> httpx.Response:
    return await c.post(
        "/api/v1/instances/check", json={"instance": instance, "saving": saving, **more}
    )


async def save_and_test(site: Site, instance: dict[str, Any]) -> list[httpx.Response]:
    async with site.client() as c:
        before = files(site)
        answers = [
            await create(c, instance),
            await c.post("/api/v1/instances/test", json={"instance": instance}),
            await check(c, instance),
        ]
    assert files(site) == before
    assert site.net.requests == []
    return answers


@pytest.mark.parametrize("value", [None, "   "])
async def test_a_wrong_address_and_a_blank_key_are_both_marked(
    site: Site, value: str | None
) -> None:
    for answer in await save_and_test(site, arr(url=BAD_URL, value=value)):
        assert sorted(places(answer)) == [("credential", "api_key"), ("url", None)]
        messages = [p["message"] for p in answer.json()["problems"]]
        assert "Enter a value for api key." in messages


async def test_every_blank_part_is_marked(site: Site) -> None:
    instance = {
        "kind": "qbittorrent",
        "name": "qbit",
        "url": URL,
        "credential": {"username": {"source": "stored"}, "password": {"source": "stored"}},
        "options": {},
    }
    for url in (URL, BAD_URL):
        for answer in await save_and_test(site, {**instance, "url": url}):
            assert {("credential", "username"), ("credential", "password")} <= set(places(answer))


async def test_a_part_the_app_does_not_have_is_not_repeated(site: Site) -> None:
    instance = arr(url=BAD_URL)
    instance["credential"]["typed_words"] = {"source": "stored"}
    async with site.client() as c:
        answer = await check(c, instance)
    assert "typed" not in answer.text


async def test_a_taken_id_is_marked_with_the_other_wrong_fields(site: Site) -> None:
    async with site.client() as c:
        assert (await create(c, arr("main"))).status_code == 201
        before = files(site)
        alone = await create(c, arr("main"))
        both = await create(c, arr("main", url=BAD_URL, value=None))
        tested = await c.post("/api/v1/instances/test", json={"instance": arr("main")})
    for answer in (alone, both, tested):
        assert answer.json()["field"] == "name"
        assert answer.json()["error"] == "Instance name used twice"
        assert answer.json()["problems"][0]["message"] == "Instance name used twice"
    assert places(alone) == [("name", None)]
    assert sorted(places(both)) == [("credential", "api_key"), ("name", None), ("url", None)]
    assert files(site) == before


async def test_an_id_taken_by_a_rename_is_marked(site: Site) -> None:
    async with site.client() as c:
        assert (await create(c, arr("main"))).status_code == 201
        assert (await create(c, arr("other"))).status_code == 201
        before = files(site)
        answer = await c.put(
            "/api/v1/instances/other",
            json={"revision": await revision(c), "instance": arr("main", url=BAD_URL)},
        )
    assert sorted(places(answer)) == [("name", None), ("url", None)]
    assert files(site) == before


TAKEN = "This is the name of another instance."


@pytest.mark.parametrize(
    ("draft", "field", "words"),
    [
        ({"name": "other"}, "name", "Instance name used twice"),
        ({"name": "theirs"}, "name", TAKEN),
        ({"friendly_name": "Theirs"}, "friendly_name", "Another instance has this friendly name."),
        ({"friendly_name": "Other"}, "friendly_name", TAKEN),
        ({"friendly_name": "THEIRS"}, "friendly_name", "Another instance has this friendly name."),
    ],
)
@pytest.mark.parametrize("previous", [None, "main", "last"])
async def test_what_another_instance_has_is_marked_beside_a_wrong_address(
    site: Site, previous: str | None, draft: dict[str, str], field: str, words: str
) -> None:
    # ``main`` stands before the other instance in config.yaml and ``last`` after it.
    async with site.client() as c:
        for entry in (arr("main"), arr("other", friendly_name="Theirs"), arr("last")):
            assert (await create(c, entry)).status_code == 201
        before = files(site)
        instance = {**arr("fresh", url=BAD_URL), **draft}
        if previous is None:
            answer = await create(c, instance)
        else:
            answer = await c.put(
                f"/api/v1/instances/{previous}",
                json={"revision": await revision(c), "instance": instance},
            )
    assert sorted(places(answer)) == sorted([(field, None), ("url", None)])
    assert words in [p["message"] for p in answer.json()["problems"]]
    assert files(site) == before


async def test_an_instances_own_names_are_not_taken(site: Site) -> None:
    async with site.client() as c:
        assert (await create(c, arr("main", friendly_name="Mine"))).status_code == 201
        kept = await check(c, arr("main", friendly_name="Mine"), original="main")
        renamed = await check(c, arr("mine", friendly_name="main"), original="main")
        own = await check(c, arr("fresh", friendly_name="Fresh"))
    assert [a.status_code for a in (kept, renamed, own)] == [200, 200, 200]


async def test_each_unknown_option_is_named(site: Site) -> None:
    async with site.client() as c:
        answer = await check(c, arr(options={"first": 1, "second": 2}))
    assert [p["message"] for p in answer.json()["problems"]] == [
        "This app has no option called 'first'.",
        "This app has no option called 'second'.",
    ]


@pytest.mark.parametrize("source", [{"source": "env", "env": "1bad"}, {"source": "stored"}])
async def test_an_instance_that_is_not_there_comes_first(
    site: Site, source: dict[str, str]
) -> None:
    instance = arr("Wrong Id", url=BAD_URL)
    instance["credential"] = {"api_key": source}
    async with site.client() as c:
        saved = await c.put(
            "/api/v1/instances/gone",
            json={"revision": await revision(c), "instance": instance},
        )
        tested = await c.post(
            "/api/v1/instances/test", json={"instance": instance, "original": "gone"}
        )
        checked = await check(c, instance, original="gone")
    assert [a.status_code for a in (saved, tested, checked)] == [404, 404, 404]


@pytest.mark.parametrize(
    ("source", "words"),
    [
        ({"source": "env", "env": "1bad"}, "Env: An environment variable's name"),
        ({"source": "env", "env": "x" * 200}, "must be text of at most 128 characters"),
        ({"source": "file", "file": "relative"}, "needs an absolute path"),
        ({"source": "file", "file": "/fake", "format": "dotenv"}, "needs a key"),
        ({"source": "stored", "value": "fake\tkey"}, "holds control characters"),
    ],
)
async def test_a_source_written_wrong_is_marked_beside_the_rest(
    site: Site, source: dict[str, str], words: str
) -> None:
    instance = arr("Wrong Id", url=BAD_URL)
    instance["credential"] = {"api_key": source}
    for answer in await save_and_test(site, instance):
        assert places(answer) == [("name", None), ("credential", "api_key"), ("url", None)]
        problems = answer.json()["problems"]
        assert problems[0]["message"] == NAME_RULE
        assert words in problems[1]["message"]
        for typed in ("1bad", "x" * 200, "relative", "/fake", "fake\tkey"):
            assert typed not in problems[1]["message"]


async def test_an_address_too_long_is_marked_beside_the_rest(site: Site) -> None:
    for answer in await save_and_test(site, arr(url="http://" + "a" * 3000, value=None)):
        assert sorted(places(answer)) == [("credential", "api_key"), ("url", None)]
        messages = [p["message"] for p in answer.json()["problems"]]
        assert "url must be text of at most 2048 characters" in messages


async def test_a_right_draft_passes_the_check_and_is_not_written(site: Site) -> None:
    async with site.client() as c:
        before = files(site)
        answer = await check(c, arr())
    assert (answer.status_code, answer.json()) == (200, {})
    assert files(site) == before
    assert site.net.requests == []


async def test_the_check_of_an_edit_keeps_the_stored_value(site: Site) -> None:
    async with site.client() as c:
        assert (await create(c, arr("main"))).status_code == 201
        kept = await check(c, arr("main", value=None), original="main")
        moved = await check(c, arr("main", url=BAD_URL, value=None), original="main")
    assert kept.status_code == 200
    assert places(moved) == [("url", None)]
    assert SECRET not in moved.text


async def test_the_check_refuses_a_secret_friendly_name_only_for_a_save(site: Site) -> None:
    async with site.client() as c:
        draft = arr("two", friendly_name=SECRET)
        saving = await check(c, draft)
        testing = await check(c, draft, saving=False)
    assert places(saving) == [("friendly_name", None)]
    assert saving.json()["error"] == inst.NAME_HOLDS_VALUE
    assert testing.status_code == 200


@pytest.mark.parametrize("body", [{"saving": "yes"}, {"saving": True, "original": 3}])
async def test_a_check_with_a_wrong_body_is_refused(site: Site, body: dict[str, Any]) -> None:
    async with site.client() as c:
        answer = await c.post("/api/v1/instances/check", json={"instance": arr(), **body})
    assert answer.status_code == 400
