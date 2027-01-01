"""The level of a token in the interface: what may be raised, by whom, and what is recorded."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mcparr import tokens
from mcparr.credentials import new_mcp_token, open_credential_file, save_credential_file
from mcparr.db import DatabaseError
from mcparr.writes import shipped
from mcparr.writes.classes import ActionClass, Tier
from mcparr.writes.journal import HEAD_FILE, KEY_FILE
from writes.action_fixtures import action, register
from writes.web_rig import Site

pytestmark = pytest.mark.anyio

URL = "/api/v1/settings/tokens"


@pytest.fixture
def one_action(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, action())


def tier_of(site: Site, name: str) -> Tier:
    return next(t.tier for t in tokens.current_tokens(site.data_dir).tokens if t.name == name)


async def listed(site: Site) -> dict[str, Any]:
    async with site.client() as c:
        found: dict[str, Any] = (await c.get(URL)).json()
        return found


async def put(site: Site, name: str, tier: object, revision: str | None = None) -> Any:
    async with site.client() as c:
        seen = revision or (await c.get(URL)).json()["revision"]
        return await c.put(f"{URL}/{name}/tier", json={"tier": tier, "revision": seen})


def plans(site: Site) -> list[str]:
    return [str(row["plan"]) for row in site.rows()]


async def test_a_new_token_is_read_only_and_makes_no_journal(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    async with site.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        made = (await c.post(URL, json={"name": "laptop", "revision": revision})).json()
        assert made["tokens"][0]["tier"] == "read"
        renamed = await c.put(f"{URL}/laptop", json={"name": "desk", "revision": made["revision"]})
        gone = await c.request(
            "DELETE", f"{URL}/desk", json={"revision": renamed.json()["revision"]}
        )
        assert gone.status_code == 200
    assert not {KEY_FILE, HEAD_FILE} & site.files()
    assert site.rows() == []


async def test_the_levels_offered_are_those_the_actions_need(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(
        monkeypatch,
        action(),
        action(name="fakearr_drop_item", title="Drop", cls=ActionClass.DESTRUCTIVE),
    )
    levels = (await listed(Site(tmp_path)))["levels"]
    assert [level["tier"] for level in levels] == [t.value for t in Tier]
    assert levels[0]["actions"] == []
    assert levels[1]["actions"] == ["Set a flag"]
    assert levels[-1]["actions"] == ["Set a flag", "Drop"]


async def test_with_no_action_no_token_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch)
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    assert (await listed(site))["levels"] == [{"tier": "read", "actions": []}]
    answer = await put(site, "laptop", "local")
    assert answer.status_code == 400
    assert tier_of(site, "laptop") is Tier.READ
    assert site.rows() == []


async def test_what_ships_offers_the_levels_for_changes_and_searches(tmp_path: Path) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    levels = {level["tier"]: level["actions"] for level in (await listed(site))["levels"]}
    # External adds nothing to local's; whether it is listed is not this test's to say.
    levels.pop("external", None)
    assert levels == {
        "read": [],
        "local": [a.title for a in shipped.ACTIONS if a.cls is ActionClass.LOCAL],
        "indexer": [a.title for a in shipped.ACTIONS],
    }
    assert tier_of(site, "laptop") is Tier.READ
    assert (await put(site, "laptop", "destructive")).status_code == 400
    assert tier_of(site, "laptop") is Tier.READ
    assert site.rows() == []


async def test_a_raise_is_in_force_and_recorded_without_the_secret(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    value = tokens.make_token(tmp_path, "laptop")
    answer = await put(site, "laptop", "local")
    assert answer.status_code == 200, answer.text
    assert answer.json()["tokens"][0]["tier"] == "local"
    assert site.watch.current.tokens[0].tier is Tier.LOCAL
    (row,) = site.rows()
    assert (row["event"], row["tier"], row["client"]) == ("config", "local", "admin")
    assert row["plan"] == "level read -> local (token laptop)"
    assert value not in f"{site.rows()}{answer.text}"
    # The same level again changes nothing.
    assert (await put(site, "laptop", "local")).status_code == 200
    assert len(site.rows()) == 1


@pytest.mark.parametrize("tier", ["external", "destructive"])
async def test_no_level_above_what_an_action_needs(
    tmp_path: Path, one_action: None, tier: str
) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    answer = await put(site, "laptop", tier)
    assert answer.status_code == 400
    assert "no change in this version" in answer.json()["error"]
    assert tier_of(site, "laptop") is Tier.READ


@pytest.mark.parametrize("tier", ["admin", "", 1, None])
async def test_what_is_no_level_is_refused(tmp_path: Path, one_action: None, tier: object) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    assert (await put(site, "laptop", tier)).status_code == 400
    assert site.rows() == []


async def test_default_is_not_raised_and_can_be_lowered(tmp_path: Path, one_action: None) -> None:
    _, credentials = new_mcp_token(open_credential_file(tmp_path, create=True))
    save_credential_file(tmp_path, credentials)
    site = Site(tmp_path)
    answer = await put(site, "default", "local")
    assert answer.status_code == 400
    assert "stays read-only" in answer.json()["error"]
    assert tier_of(site, "default") is Tier.READ
    assert site.rows() == []
    tokens.set_token_tier(tmp_path, "default", Tier.LOCAL)
    assert (await put(site, "default", "read")).status_code == 200
    assert tier_of(site, "default") is Tier.READ


async def test_a_lowering_is_recorded(tmp_path: Path, one_action: None) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    assert (await put(site, "laptop", "local")).status_code == 200
    assert (await put(site, "laptop", "read")).status_code == 200
    assert plans(site)[1:] == ["level local -> read (token laptop)"]


async def test_a_level_that_cannot_be_read_is_written_again(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    assert (await put(site, "laptop", "local")).status_code == 200
    path = tmp_path / tokens.TOKENS_FILE
    path.write_text(path.read_text().replace('"local"', '"everything"'))
    assert (await listed(site))["tokens"][0]["tier_fault"] is True
    assert (await put(site, "laptop", "read")).status_code == 200
    token = (await listed(site))["tokens"][0]
    assert (token["tier"], token["tier_fault"]) == ("read", False)
    assert plans(site)[-1] == "level not readable -> read (token laptop)"


async def test_a_revoke_and_a_rename_record_the_level_read_under_the_lock(
    tmp_path: Path, one_action: None
) -> None:
    """The level comes from the change itself, so one set by another writer is not missed."""
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    tokens.set_token_tier(tmp_path, "laptop", Tier.LOCAL)
    async with site.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        await c.request("DELETE", f"{URL}/laptop", json={"revision": revision})
    assert plans(site) == ["revoked, level local -> read (token laptop)"]


async def test_a_revoke_is_answered_where_the_journal_entry_cannot_be_made(
    tmp_path: Path, one_action: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    tokens.set_token_tier(tmp_path, "laptop", Tier.LOCAL)
    admin = site.db.admin
    revoke = tokens.revoke_token

    def then_broken(*args: Any, **kwargs: Any) -> tokens.Lost:
        lost = revoke(*args, **kwargs)

        def broken() -> None:
            monkeypatch.setattr(site.db, "admin", admin)
            raise DatabaseError("busy")

        monkeypatch.setattr(site.db, "admin", broken)
        return lost

    async with site.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        monkeypatch.setattr(tokens, "revoke_token", then_broken)
        answer = await c.request("DELETE", f"{URL}/laptop", json={"revision": revision})
    assert answer.status_code == 200, answer.text
    assert not tokens.current_tokens(tmp_path).tokens


async def test_a_stale_list_is_409_and_nothing_changes(tmp_path: Path, one_action: None) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    old = (await listed(site))["revision"]
    tokens.make_token(tmp_path, "desk")
    for name, revision in (("laptop", old), ("gone", None)):
        answer = await put(site, name, "local", revision)
        assert (answer.status_code, answer.json()["code"]) == (409, "stale")
    assert tier_of(site, "laptop") is Tier.READ
    assert site.rows() == []


async def test_no_raise_where_the_journal_cannot_record_it_and_lowering_still_works(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    tokens.make_token(tmp_path, "desk")
    assert (await put(site, "desk", "local")).status_code == 200
    (tmp_path / HEAD_FILE).unlink()
    answer = await put(site, "laptop", "local")
    assert answer.status_code == 409
    assert "journal cannot record it" in answer.json()["error"]
    assert tier_of(site, "laptop") is Tier.READ
    assert (await put(site, "desk", "read")).status_code == 200
    assert tier_of(site, "desk") is Tier.READ


async def test_a_raise_that_is_not_made_is_said_in_the_journal(
    tmp_path: Path, one_action: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")

    def full(*args: object, **kwargs: object) -> None:
        raise OSError("full")

    monkeypatch.setattr(tokens, "set_token_tier", full)
    assert (await put(site, "laptop", "local")).status_code == 500
    assert plans(site) == [
        "level read -> local (token laptop)",
        "level read -> local was not made (token laptop)",
    ]


async def test_a_rename_or_a_revoke_of_a_raised_token_is_recorded(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "laptop")
    async with site.client() as c:
        for new_name in ("desk", None):
            revision = (await c.get(URL)).json()["revision"]
            name = "laptop" if new_name else "desk"
            await put(site, name, "local", revision)
            revision = (await c.get(URL)).json()["revision"]
            if new_name:
                await c.put(f"{URL}/{name}", json={"name": new_name, "revision": revision})
                assert tier_of(site, new_name) is Tier.READ
            else:
                await c.request("DELETE", f"{URL}/{name}", json={"revision": revision})
    assert plans(site)[1] == "renamed to desk, level local -> read (token laptop)"
    assert plans(site)[3] == "revoked, level local -> read (token desk)"


async def test_the_record_names_a_token_called_password_and_its_level(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "password")
    assert (await put(site, "password", "local")).status_code == 200
    async with site.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        await c.request("DELETE", f"{URL}/password", json={"revision": revision})
    assert plans(site) == [
        "level read -> local (token password)",
        "revoked, level local -> read (token password)",
    ]
