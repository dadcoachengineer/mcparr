"""The token level **Read, write and search** (the tier ``indexer``): offered only where an action
needs it, given to no token by an upgrade, and said in one line, by ``stack_health`` and on the
Changes page, where a search or an approval is on and the token's level is too low. No shipped
action has the class yet: the search here is made up."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from mcparr import service, tokens
from mcparr.credentials import new_mcp_token, open_credential_file, save_credential_file
from mcparr.safety.redact import HeldSecrets
from mcparr.tokens import make_token, replace_default, set_token_tier
from mcparr.writes.classes import ActionClass, Confirmer, Effect, Tier
from writes.action_fixtures import action, register
from writes.test_tier_http import CONFIG, Server, Started, ask, message
from writes.web_rig import Site

pytestmark = pytest.mark.anyio

URL = "/api/v1/settings/tokens"
SEARCH = "fakearr_search_item"
LOCAL = "fakearr_set_flag"
TOO_LOW = "Searching or approving needs a token at Read, write and search."


def search() -> Any:
    return action(
        name=SEARCH,
        title="Search for an item",
        cls=ActionClass.INDEXER,
        effects=frozenset({Effect.SEARCH}),
        confirmer=Confirmer.PERSON,
    )


def drop() -> Any:
    return action(name="fakearr_drop_item", title="Drop", cls=ActionClass.DESTRUCTIVE)


def config(*on: str) -> dict[str, Any]:
    """A configuration with the actions ``on`` switched on."""
    entry = {"local": True, "indexer": True, "actions": dict.fromkeys(on, True)}
    return {**CONFIG, "writes": {"enabled": True, "instances": {"main": entry}}}


@pytest.fixture
def actions(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, action(), search())


# --- the levels on offer ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("specs", "offered"),
    [
        ((action,), ["read", "local"]),
        ((action, search), ["read", "local", "indexer"]),
        ((search,), ["read", "indexer"]),
        ((action, drop), ["read", "local", "destructive"]),
    ],
    ids=["local", "with-a-search", "a-search-alone", "with-a-removal"],
)
async def test_a_level_is_offered_only_where_an_action_needs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, specs: Any, offered: list[str]
) -> None:
    register(monkeypatch, *(make() for make in specs))
    async with Site(tmp_path).client() as c:
        levels = (await c.get(URL)).json()["levels"]
    assert [level["tier"] for level in levels] == offered


async def test_a_token_is_raised_to_search_and_external_is_refused(
    tmp_path: Path, actions: None
) -> None:
    site = Site(tmp_path)
    make_token(tmp_path, "laptop")
    async with site.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        refused = await c.put(f"{URL}/laptop/tier", json={"tier": "external", "revision": revision})
        made = await c.post(URL, json={"name": "desk", "tier": "external", "revision": revision})
        assert (refused.status_code, made.status_code) == (400, 400)
        assert "no change in this version" in refused.json()["error"]
        assert [t.tier for t in tokens.current_tokens(tmp_path).tokens] == [Tier.READ]
        raised = await c.put(f"{URL}/laptop/tier", json={"tier": "indexer", "revision": revision})
        assert raised.status_code == 200, raised.text
    assert tokens.current_tokens(tmp_path).tokens[0].tier is Tier.INDEXER


async def test_a_level_set_by_hand_is_kept_when_something_else_is_saved(
    tmp_path: Path, actions: None
) -> None:
    site = Site(tmp_path)
    make_token(tmp_path, "laptop")
    make_token(tmp_path, "desk")
    set_token_tier(tmp_path, "laptop", Tier.EXTERNAL)
    async with site.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        same = await c.put(f"{URL}/laptop/tier", json={"tier": "external", "revision": revision})
        assert same.status_code == 200, same.text
        other = await c.put(f"{URL}/desk/tier", json={"tier": "local", "revision": revision})
        assert other.status_code == 200, other.text
    assert {t.name: t.tier for t in tokens.current_tokens(tmp_path).tokens} == {
        "laptop": Tier.EXTERNAL,
        "desk": Tier.LOCAL,
    }


async def test_default_stays_read_only(tmp_path: Path, actions: None) -> None:
    _, credentials = new_mcp_token(open_credential_file(tmp_path, create=True))
    save_credential_file(tmp_path, credentials)
    site = Site(tmp_path)
    async with site.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        answer = await c.put(f"{URL}/default/tier", json={"tier": "indexer", "revision": revision})
    assert answer.status_code == 400
    assert "stays read-only" in answer.json()["error"]
    assert tokens.current_tokens(tmp_path).tokens[0].tier is Tier.READ


# --- after an upgrade ------------------------------------------------------------------------


async def test_an_upgrade_raises_no_token_and_a_read_and_write_token_cannot_search(
    tmp_path: Path, actions: None
) -> None:
    """The tokens file of the release before, which is written as this one writes it: its
    levels are the same after a search is there to be had, and ``local`` reaches none."""
    server = Started(tmp_path, config(LOCAL, SEARCH))
    before = (tmp_path / tokens.TOKENS_FILE).read_bytes()
    async with server.app.lifespan(), server.client() as c:
        for who, names in (
            ("read", set()),
            ("local", {LOCAL}),
            ("external", {LOCAL}),
            ("indexer", {LOCAL, SEARCH}),
        ):
            headers = await server.session(c, who)
            listed = message(await ask(c, headers, "tools/list"))["result"]["tools"]
            assert {t["name"] for t in listed} & {LOCAL, SEARCH} == names, who
        headers = await server.session(c, "local")
        called = await ask(c, headers, "tools/call", name=SEARCH, arguments={"instance": "main"})
        assert message(called)["result"]["isError"] is True
    assert (tmp_path / tokens.TOKENS_FILE).read_bytes() == before


# --- stack_health ----------------------------------------------------------------------------


async def health(server: Server, who: str) -> dict[str, Any]:
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, who)
        response = await ask(c, headers, "tools/call", name="stack_health", arguments={})
    result: dict[str, Any] = message(response)["result"]
    assert result["isError"] is False
    return result


def withheld(result: dict[str, Any]) -> str | None:
    """``changes_withheld``, or "search" where it is ``token_level`` and the note is the one on
    searches and approvals."""
    why: str | None = result["structuredContent"].get("changes_withheld")
    said = TOO_LOW in result["content"][0]["text"]
    assert (TOO_LOW in result["structuredContent"].get("notes", [])) == said
    assert "searches_withheld" not in result["structuredContent"]
    if said:
        assert why == "token_level"
        return "search"
    return why


@pytest.mark.parametrize(
    ("on", "who", "why"),
    [
        ((LOCAL, SEARCH), "read", "token_level"),
        ((LOCAL, SEARCH), "local", "search"),
        ((LOCAL, SEARCH), "external", "search"),
        ((LOCAL, SEARCH), "indexer", None),
        ((LOCAL, SEARCH), "destructive", None),
        ((SEARCH,), "read", "search"),
        ((SEARCH,), "local", "search"),
        ((SEARCH,), "indexer", None),
        ((LOCAL,), "read", "token_level"),
        ((LOCAL,), "local", None),
    ],
)
async def test_stack_health_says_where_a_search_needs_a_higher_level(
    tmp_path: Path, actions: None, on: tuple[str, ...], who: str, why: str | None
) -> None:
    assert withheld(await health(Started(tmp_path, config(*on)), who)) == why


@pytest.mark.parametrize(
    ("on", "tier", "why"),
    [
        ((LOCAL, SEARCH), Tier.READ, "default_token"),
        ((SEARCH,), Tier.READ, "default_token"),
        # A level written by hand, which the interface does not give it.
        ((LOCAL, SEARCH), Tier.LOCAL, "search"),
    ],
)
async def test_the_default_token_and_a_search(
    tmp_path: Path, actions: None, on: tuple[str, ...], tier: Tier, why: str
) -> None:
    server = Started(tmp_path, config(*on))
    server.values["default"] = replace_default(tmp_path)
    set_token_tier(tmp_path, "default", tier)
    assert withheld(await health(server, "default")) == why


async def test_the_note_on_searches_stays_where_a_held_value_is_cleaned_from_the_result(
    tmp_path: Path, actions: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The result is then built again from what was dumped, which has to keep which note applies.
    cleaned: list[bool] = []
    real = service._cleaned_output

    def counted(*args: Any) -> Any:
        found = real(*args)
        cleaned.append(found.own_notes()[-1] == TOO_LOW)
        return found

    monkeypatch.setattr(service, "_cleaned_output", counted)
    monkeypatch.setattr(HeldSecrets, "appears_in", lambda *_: True)
    monkeypatch.setattr(HeldSecrets, "__bool__", lambda _: True)
    result = await health(Started(tmp_path, config(LOCAL, SEARCH)), "local")
    assert withheld(result) == "search"
    # Also a sentence built from the cleaned result, as a cut builds its own, is the same one.
    assert cleaned == [True]


async def test_a_caller_is_told_nothing_of_another_token(tmp_path: Path, actions: None) -> None:
    server = Started(tmp_path, config(LOCAL, SEARCH))
    said: list[Any] = []
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, "local")
        for _ in range(2):
            response = await ask(c, headers, "tools/call", name="stack_health", arguments={})
            result = message(response)["result"]
            said.append((withheld(result), result["structuredContent"]["notes"]))
            # Then no token at all can search.
            set_token_tier(tmp_path, "indexer", Tier.READ)
            set_token_tier(tmp_path, "destructive", Tier.READ)
    assert said[0] == said[1]
    assert said[0][0] == "search"


# --- the Changes page ------------------------------------------------------------------------


async def missing(site: Site) -> bool:
    async with site.client() as c:
        found: bool = (await c.get("/api/v1/settings/writes")).json()["search_token_missing"]
    return found


def site_of(tmp_path: Path, *on: str, **section: Any) -> Site:
    writes = {**config(*on)["writes"], **section}
    return Site(tmp_path, writes=writes)


async def test_the_page_says_when_no_token_can_search(tmp_path: Path, actions: None) -> None:
    site = site_of(tmp_path, LOCAL, SEARCH)
    assert await missing(site) is True
    make_token(tmp_path, "laptop")
    set_token_tier(tmp_path, "laptop", Tier.LOCAL)
    assert await missing(site) is True
    async with site.client() as c:
        page = (await c.get("/api/v1/settings/writes")).json()
    assert page["tokens_allowed"] == 1
    for tier in (Tier.INDEXER, Tier.DESTRUCTIVE):
        set_token_tier(tmp_path, "laptop", tier)
        assert await missing(site) is False, tier


async def test_an_expired_token_cannot_search(tmp_path: Path, actions: None) -> None:
    site = site_of(tmp_path, SEARCH)
    now = time.time()
    make_token(tmp_path, "laptop", now + 60, now=now - 3600)
    set_token_tier(tmp_path, "laptop", Tier.INDEXER)
    assert await missing(site) is False
    kept = tokens.current_tokens(tmp_path).tokens[0].expires
    assert kept is not None
    with pytest.MonkeyPatch.context() as later:
        later.setattr(time, "time", lambda: kept + 1)
        assert await missing(site) is True


@pytest.mark.parametrize(
    "section",
    [
        {"enabled": False},
        {"instances": {"main": {"indexer": False, "actions": {SEARCH: True}}}},
        {"instances": {"main": {"local": True, "indexer": True, "actions": {LOCAL: True}}}},
    ],
    ids=["main-off", "kind-off", "only-local-on"],
)
async def test_the_page_says_nothing_where_no_search_is_on(
    tmp_path: Path, actions: None, section: dict[str, Any]
) -> None:
    assert await missing(site_of(tmp_path, SEARCH, **section)) is False


async def test_the_page_does_not_guess_where_the_tokens_cannot_be_read(
    tmp_path: Path, actions: None
) -> None:
    site = site_of(tmp_path, SEARCH)
    (tmp_path / tokens.TOKENS_FILE).write_text("not json")
    async with site.client() as c:
        page = (await c.get("/api/v1/settings/writes")).json()
    assert (page["tokens_allowed"], page["search_token_missing"]) == (None, False)
