"""Making a token with a level: the rules of a raise hold at the making too."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mcparr import tokens
from mcparr.credentials import CREDENTIAL_FILE, CredentialError, open_credential_file
from mcparr.writes.classes import Tier
from mcparr.writes.journal import HEAD_FILE, KEY_FILE
from writes.action_fixtures import action, register
from writes.web_rig import Site

pytestmark = pytest.mark.anyio

URL = "/api/v1/settings/tokens"


@pytest.fixture
def one_action(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, action())


async def make(site: Site, name: str = "laptop", **fields: Any) -> Any:
    async with site.client() as c:
        revision = (await c.get(URL)).json()["revision"]
        return await c.post(URL, json={"name": name, "revision": revision, **fields})


def held(site: Site) -> dict[str, Tier]:
    return {t.name: t.tier for t in tokens.current_tokens(site.data_dir).tokens}


def plans(site: Site) -> list[str]:
    return [str(row["plan"]) for row in site.rows()]


@pytest.mark.parametrize("fields", [{}, {"tier": "read"}])
async def test_read_is_the_default_and_writes_no_journal(
    tmp_path: Path, one_action: None, fields: dict[str, str]
) -> None:
    site = Site(tmp_path)
    answer = await make(site, **fields)
    assert answer.status_code == 200, answer.text
    assert answer.json()["tokens"][0]["tier"] == "read"
    assert held(site) == {"laptop": Tier.READ}
    assert site.rows() == []
    assert not {KEY_FILE, HEAD_FILE} & site.files()


async def test_a_token_made_with_a_level_is_in_force_and_recorded(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    answer = await make(site, tier="local", expires="30d")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["tokens"][0]["tier"] == "local"
    assert body["applied"] is True
    assert answer.headers["cache-control"] == "no-store"
    (token,) = site.watch.current.tokens
    assert token.tier is Tier.LOCAL
    assert site.watch.current.match(body["token"], 0).token == token
    assert body["token"].startswith(f"mcp_{token.id}_")
    (row,) = site.rows()
    assert (row["event"], row["tier"], row["client"]) == ("config", "local", "admin")
    assert row["token_id"] == token.id
    assert row["plan"] == "made, level read -> local (token laptop)"
    assert body["token"] not in str(site.rows())


async def test_the_row_is_written_before_the_token(
    tmp_path: Path, one_action: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path)
    write = tokens.make_token
    before: list[tuple[list[str], dict[str, Tier]]] = []

    def watched(*args: Any, **kwargs: Any) -> str:
        before.append((plans(site), held(site)))
        return write(*args, **kwargs)

    monkeypatch.setattr(tokens, "make_token", watched)
    assert (await make(site, tier="local")).status_code == 200
    assert before == [(["made, level read -> local (token laptop)"], {})]


@pytest.mark.parametrize("tier", ["admin", "", 1, None, "Local"])
async def test_what_is_no_level_makes_nothing(
    tmp_path: Path, one_action: None, tier: object
) -> None:
    site = Site(tmp_path)
    answer = await make(site, tier=tier)
    assert answer.status_code == 400
    assert answer.json()["error"] == "that is not a level"
    assert held(site) == {}
    assert site.rows() == []


@pytest.mark.parametrize("tier", ["external", "destructive"])
async def test_no_token_is_made_above_what_an_action_needs(
    tmp_path: Path, one_action: None, tier: str
) -> None:
    site = Site(tmp_path)
    answer = await make(site, tier=tier)
    assert answer.status_code == 400
    assert "no change in this version" in answer.json()["error"]
    assert held(site) == {}
    assert site.rows() == []


async def test_the_default_name_is_never_given_a_level(tmp_path: Path, one_action: None) -> None:
    site = Site(tmp_path)
    answer = await make(site, "default", tier="local")
    assert answer.status_code == 400
    assert "stays read-only" in answer.json()["error"]
    assert held(site) == {}
    assert site.rows() == []


@pytest.mark.parametrize(
    ("name", "fields", "status"),
    [
        ("taken", {}, 409),
        ("No Good", {}, 400),
        ("laptop", {"expires": "2000-01-01"}, 400),
        ("laptop", {"revision": "0" * 16}, 409),
    ],
)
async def test_what_would_be_refused_anyway_leaves_no_row(
    tmp_path: Path, one_action: None, name: str, fields: dict[str, str], status: int
) -> None:
    site = Site(tmp_path)
    tokens.make_token(tmp_path, "taken")
    answer = await make(site, name, tier="local", **fields)
    assert answer.status_code == status, answer.text
    assert held(site) == {"taken": Tier.READ}
    assert site.rows() == []


async def test_no_token_where_the_journal_cannot_record_and_read_only_still_works(
    tmp_path: Path, one_action: None
) -> None:
    site = Site(tmp_path)
    assert (await make(site, "desk", tier="local")).status_code == 200
    (tmp_path / HEAD_FILE).unlink()
    answer = await make(site, tier="local")
    assert answer.status_code == 409
    assert "token" not in answer.json()
    assert "code" not in answer.json()
    assert answer.json()["error"] == (
        "the token was not made: the journal cannot record its level, see Journal. "
        "A read-only token can still be made"
    )
    assert held(site) == {"desk": Tier.LOCAL}
    assert (await make(site)).status_code == 200
    assert held(site) == {"desk": Tier.LOCAL, "laptop": Tier.READ}


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (OSError("full"), 500),
        (CredentialError("full"), 409),
        (tokens.TokenError("tokens.json cannot be replaced"), 409),
    ],
)
async def test_a_token_that_could_not_be_written_is_said_in_the_journal(
    tmp_path: Path,
    one_action: None,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status: int,
) -> None:
    site = Site(tmp_path)

    def full(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(tokens, "_write_entries", full)
    answer = await make(site, tier="local")
    assert answer.status_code == status, answer.text
    assert "token" not in answer.json()
    assert held(site) == {}
    assert plans(site) == [
        "made, level read -> local (token laptop)",
        "made, level read -> local was not made (token laptop)",
    ]
    first, second = site.rows()
    assert (first["tier"], second["tier"]) == ("local", "read")
    assert first["token_id"] == second["token_id"]


async def test_a_list_changed_after_the_row_makes_no_token(
    tmp_path: Path, one_action: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path)
    write = tokens.make_token

    def raced(*args: Any, **kwargs: Any) -> str:
        write(tmp_path, "other")
        return write(*args, **kwargs)

    monkeypatch.setattr(tokens, "make_token", raced)
    answer = await make(site, tier="local")
    assert (answer.status_code, answer.json()["code"]) == (409, "stale")
    assert held(site) == {"other": Tier.READ}
    assert plans(site)[-1] == "made, level read -> local was not made (token laptop)"


async def test_the_value_is_shown_where_the_tokens_cannot_be_read_again(
    tmp_path: Path,
    one_action: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The token is on the list by then, and this answer is the only place its value is."""
    site = Site(tmp_path)

    def broken() -> None:
        raise OSError("gone")

    monkeypatch.setattr(site.watch, "refresh", broken)
    answer = await make(site, tier="local")
    assert answer.status_code == 200, answer.text
    assert answer.json()["applied"] is False
    assert answer.json()["token"].startswith("mcp_")
    assert held(site) == {"laptop": Tier.LOCAL}
    assert "could not be read after one was made: OSError" in caplog.text


def test_an_expiry_ten_years_away_is_taken(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    last = 1000.0 + tokens.MAX_EXPIRY_SECONDS
    assert tokens.new_token_id(tmp_path, "laptop", last, now=1000.0)
    with pytest.raises(tokens.TokenInvalid, match="ten years"):
        tokens.new_token_id(tmp_path, "laptop", last + 1, now=1000.0)


def test_an_id_already_on_the_list_is_not_used_again(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    value = tokens.make_token(tmp_path, "laptop")
    used = value.split("_")[1]
    with pytest.raises(tokens.TokenConflict, match="that id"):
        tokens.make_token(tmp_path, "desk", tier=Tier.LOCAL, token_id=used)
    assert [t.name for t in tokens.current_tokens(tmp_path).tokens] == ["laptop"]


def test_an_id_is_given_without_writing_and_is_the_tokens(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    token_id = tokens.new_token_id(tmp_path, "laptop", now=1000.0)
    assert not (tmp_path / tokens.TOKENS_FILE).exists()
    value = tokens.make_token(tmp_path, "laptop", now=1000.0, tier=Tier.LOCAL, token_id=token_id)
    (token,) = tokens.current_tokens(tmp_path).tokens
    assert (token.id, token.tier) == (token_id, Tier.LOCAL)
    assert value.startswith(f"mcp_{token_id}_")


@pytest.mark.parametrize(
    ("name", "expires"),
    [("default", None), ("No Good", None), ("laptop", 999.0), ("laptop", 1000.0), ("desk", None)],
)
def test_no_id_for_a_token_that_would_be_refused(
    tmp_path: Path, name: str, expires: float | None
) -> None:
    open_credential_file(tmp_path, create=True)
    tokens.make_token(tmp_path, "desk")
    with pytest.raises(tokens.TokenError):
        tokens.new_token_id(tmp_path, name, expires, now=1000.0)


def test_an_id_makes_no_credential_file(tmp_path: Path) -> None:
    with pytest.raises(tokens.TokenError):
        tokens.new_token_id(tmp_path, "laptop", now=1000.0)
    assert not (tmp_path / CREDENTIAL_FILE).exists()
