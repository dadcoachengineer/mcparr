"""The tier of a token: what the token file may say, what it counts for, and every case in which
a caller is ``read``."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from typing import Any

import pytest
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.requests import HTTPConnection
from test_http import write_config

from mcparr.cli import HTTP_TIER_KEY, transport_health
from mcparr.credentials import (
    CREDENTIAL_FILE,
    open_credential_file,
    read_credential_file,
    save_credential_file,
)
from mcparr.health import Health, Severity
from mcparr.runtime import load_runtime
from mcparr.token_cli import run
from mcparr.token_watch import TokenWatch
from mcparr.tokens import (
    TOKENS_FILE,
    StaleTokens,
    Token,
    TokenConflict,
    TokenError,
    TokenInvalid,
    TokenSet,
    current_tokens,
    make_token,
    rename_token,
    replace_default,
    revoke_token,
    set_token_tier,
)
from mcparr.writes.classes import Tier
from mcparr.writes.tiers import LIVE_TOKENS_KEY, LiveTokens, caller_tier

NOW = 1_800_000_000.0
NOT_A_TIER: list[Any] = [
    "superuser",
    "Local",
    " local",
    "destructive\n",
    "",
    3,
    4.5,
    True,
    None,
    ["local"],
    {"tier": "local"},
]


@pytest.fixture
def data(tmp_path: Path) -> Path:
    open_credential_file(tmp_path, create=True)
    replace_default(tmp_path, now=NOW)
    make_token(tmp_path, "laptop", now=NOW)
    make_token(tmp_path, "phone", now=NOW)
    return tmp_path


def tiers(data: Path) -> dict[str, Tier]:
    return {t.name: t.tier for t in current_tokens(data).tokens}


def faults(data: Path) -> set[str]:
    return {t.name for t in current_tokens(data).tokens if t.tier_fault}


def stored(data: Path) -> dict[str, dict[str, Any]]:
    listed = json.loads((data / TOKENS_FILE).read_text("utf-8"))["tokens"]
    return {entry["name"]: entry for entry in listed}


def edit(data: Path, name: str, **fields: Any) -> None:
    held = json.loads((data / TOKENS_FILE).read_text("utf-8"))
    next(e for e in held["tokens"] if e["name"] == name).update(fields)
    (data / TOKENS_FILE).write_text(json.dumps(held), encoding="utf-8")


def default_hash(data: Path) -> str | None:
    return read_credential_file(data / CREDENTIAL_FILE).mcp_token_sha256


# --- what the file says --------------------------------------------------------------------------


def test_a_token_without_a_tier_is_read_and_nothing_is_wrong(data: Path) -> None:
    assert set(tiers(data).values()) == {Tier.READ}
    assert faults(data) == set()
    assert all("tier" not in entry for entry in stored(data).values())


@pytest.mark.parametrize("tier", list(Tier))
def test_each_word_of_a_tier_is_taken(data: Path, tier: Tier) -> None:
    edit(data, "laptop", tier=tier.value)
    assert tiers(data) == {"default": Tier.READ, "laptop": tier, "phone": Tier.READ}
    assert faults(data) == set()


@pytest.mark.parametrize("value", NOT_A_TIER)
def test_anything_else_is_read_with_a_fault_and_the_other_tokens_keep_theirs(
    data: Path, value: Any
) -> None:
    edit(data, "phone", tier="external")
    edit(data, "laptop", tier=value)
    assert tiers(data) == {"default": Tier.READ, "laptop": Tier.READ, "phone": Tier.EXTERNAL}
    assert faults(data) == {"laptop"}


@pytest.mark.parametrize(
    "both", ['"read", "tier": "destructive"', '"destructive", "tier": "destructive"']
)
def test_an_entry_that_names_the_tier_twice_is_read(data: Path, both: str) -> None:
    edit(data, "laptop", tier="local")
    path = data / TOKENS_FILE
    path.write_text(path.read_text("utf-8").replace('"local"', both), encoding="utf-8")
    assert tiers(data)["laptop"] is Tier.READ
    assert faults(data) == {"laptop"}


@pytest.mark.parametrize("broken", ["not json", '{"version": 1, "tokens": [{"id": 4}]}'])
def test_with_a_file_that_cannot_be_used_default_is_read_and_no_named_token_works(
    data: Path, broken: str
) -> None:
    set_token_tier(data, "default", Tier.DESTRUCTIVE)
    watch = TokenWatch(data)
    assert [t.tier for t in watch.current.tokens] == [Tier.DESTRUCTIVE, Tier.READ, Tier.READ]
    (data / TOKENS_FILE).write_text(broken, encoding="utf-8")
    assert [(t.name, t.tier) for t in watch.refresh().tokens] == [("default", Tier.READ)]
    assert watch.problem is not None


def test_default_is_read_while_the_credential_file_cannot_be_read(data: Path) -> None:
    set_token_tier(data, "default", Tier.LOCAL)
    set_token_tier(data, "laptop", Tier.LOCAL)
    watch = TokenWatch(data)
    held = (data / CREDENTIAL_FILE).read_bytes()
    (data / CREDENTIAL_FILE).write_text("not json", encoding="utf-8")
    found = {t.name: t.tier for t in watch.refresh().tokens}
    # default still works, as before, but whether its tier is still its own cannot be told.
    assert found == {"default": Tier.READ, "laptop": Tier.LOCAL, "phone": Tier.READ}
    assert watch.problem is not None
    assert "read-only meanwhile" in watch.problem
    (data / CREDENTIAL_FILE).write_bytes(held)
    assert watch.refresh().tokens[0].tier is Tier.LOCAL


# --- default: its tier is that of one hash -------------------------------------------------------


def test_default_is_read_until_it_is_given_a_tier_even_with_no_entry(data: Path) -> None:
    (data / TOKENS_FILE).unlink()
    assert tiers(data) == {"default": Tier.READ}
    assert set_token_tier(data, "default", Tier.LOCAL) is Tier.READ
    assert tiers(data) == {"default": Tier.LOCAL}
    digest = default_hash(data)
    assert digest is not None
    assert stored(data)["default"] == {
        "id": "default",
        "name": "default",
        "tag": digest[:8],
        "tier": "local",
    }


def test_a_default_replaced_by_an_earlier_release_is_read(data: Path) -> None:
    set_token_tier(data, "default", Tier.DESTRUCTIVE)
    # 0.6.1 writes the credential file alone.
    credentials = open_credential_file(data, create=False)
    other = hashlib.sha256(b"fake-token-0000").hexdigest()
    save_credential_file(
        data, type(credentials)(**{**vars(credentials), "mcp_token_sha256": other})
    )
    assert tiers(data)["default"] is Tier.READ
    assert faults(data) == {"default"}


def test_a_tier_on_a_default_entry_without_a_tag_counts_for_nothing(data: Path) -> None:
    held = json.loads((data / TOKENS_FILE).read_text("utf-8"))
    mine = next(e for e in held["tokens"] if e["name"] == "default")
    del mine["tag"]
    mine["tier"] = "destructive"
    (data / TOKENS_FILE).write_text(json.dumps(held), encoding="utf-8")
    assert tiers(data)["default"] is Tier.READ
    assert faults(data) == {"default"}


def test_setting_default_drops_the_time_of_another_token(data: Path) -> None:
    edit(data, "default", tag="00000000")
    set_token_tier(data, "default", Tier.LOCAL)
    assert "made" not in stored(data)["default"]


# --- what every change does with it --------------------------------------------------------------


@pytest.mark.parametrize("name", ["default", "laptop"])
def test_a_tier_is_set_and_taken_back_and_read_writes_no_field(data: Path, name: str) -> None:
    assert set_token_tier(data, name, Tier.INDEXER) is Tier.READ
    assert tiers(data)[name] is Tier.INDEXER
    assert set_token_tier(data, name, Tier.READ) is Tier.INDEXER
    assert "tier" not in stored(data)[name]


def test_a_new_token_is_read_beside_raised_ones(data: Path) -> None:
    set_token_tier(data, "laptop", Tier.DESTRUCTIVE)
    make_token(data, "tablet", now=NOW)
    assert tiers(data)["tablet"] is Tier.READ
    assert tiers(data)["laptop"] is Tier.DESTRUCTIVE


def test_a_renamed_token_is_read_and_the_others_keep_their_tier(data: Path) -> None:
    set_token_tier(data, "laptop", Tier.LOCAL)
    set_token_tier(data, "phone", Tier.EXTERNAL)
    set_token_tier(data, "default", Tier.LOCAL)
    rename_token(data, "laptop", "desk")
    assert tiers(data) == {"default": Tier.LOCAL, "desk": Tier.READ, "phone": Tier.EXTERNAL}


def test_a_replaced_default_is_read(data: Path) -> None:
    set_token_tier(data, "default", Tier.DESTRUCTIVE)
    set_token_tier(data, "phone", Tier.LOCAL)
    replace_default(data, now=NOW)
    assert tiers(data) == {"default": Tier.READ, "laptop": Tier.READ, "phone": Tier.LOCAL}
    assert faults(data) == set()


def test_a_default_made_again_after_a_revoke_is_read(data: Path) -> None:
    set_token_tier(data, "default", Tier.DESTRUCTIVE)
    revoke_token(data, "default")
    assert "default" not in stored(data)
    replace_default(data, now=NOW)
    assert tiers(data)["default"] is Tier.READ


def saved(value: Any) -> Any:
    short = isinstance(value, str | int | float) and len(repr(value)) <= 32
    return value if short else None


@pytest.mark.parametrize("name", ["default", "laptop"])
@pytest.mark.parametrize(
    "value",
    [*NOT_A_TIER, "x" * 30, "x" * 31, [[[[["deep"]]]]], 10**40],
)
def test_writing_another_token_keeps_a_tier_that_is_not_taken_and_its_fault(
    data: Path, name: str, value: Any
) -> None:
    edit(data, name, tier=value)
    make_token(data, "tablet", now=NOW)
    set_token_tier(data, "phone", Tier.LOCAL)
    assert stored(data)[name]["tier"] == saved(value)
    assert tiers(data)[name] is Tier.READ
    assert faults(data) == {name}


def test_a_large_tier_that_is_not_taken_does_not_stop_a_revoke(data: Path) -> None:
    edit(data, "laptop", tier=[0] * 20_000)
    revoke_token(data, "phone")
    assert faults(data) == {"laptop"}


@pytest.mark.parametrize("change", ["set", "rename"])
def test_a_change_of_the_token_itself_ends_its_fault(data: Path, change: str) -> None:
    edit(data, "laptop", tier="superuser")
    if change == "set":
        set_token_tier(data, "laptop", Tier.LOCAL)
    else:
        rename_token(data, "laptop", "desk")
    assert faults(data) == set()


@pytest.mark.parametrize(
    ("name", "tier", "expected", "error"),
    [
        ("nobody", Tier.LOCAL, None, TokenConflict),
        ("laptop", "destructive", None, TokenInvalid),
        ("laptop", None, None, TokenInvalid),
        ("laptop", Tier.LOCAL, "0000000000000000", StaleTokens),
    ],
)
def test_a_refused_change_writes_nothing(
    data: Path, name: str, tier: Any, expected: str | None, error: type[Exception]
) -> None:
    before = (data / TOKENS_FILE).read_bytes()
    with pytest.raises(error):
        set_token_tier(data, name, tier, expected=expected)
    assert (data / TOKENS_FILE).read_bytes() == before


def test_the_revision_changes_with_a_tier_and_is_the_old_one_without(data: Path) -> None:
    listed = current_tokens(data)
    parts = [[t.id, t.name, t.sha256[:16], t.expires] for t in listed.tokens]
    old = hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:16]
    assert listed.revision == old
    set_token_tier(data, "laptop", Tier.LOCAL, expected=old)
    local = current_tokens(data).revision
    set_token_tier(data, "laptop", Tier.EXTERNAL, expected=local)
    assert len({old, local, current_tokens(data).revision}) == 3


# What 0.6.3 wrote after a rename, from a file whose every entry had "tier": "destructive": it
# takes such a file and drops the field.
REWRITTEN_BY_0_6_3 = {
    "version": 1,
    "tokens": [
        {"id": "default", "made": 1.0, "name": "default", "tag": ""},
        {"id": "abcd1234", "made": 1.0, "name": "tablet", "sha256": "ab" * 32},
    ],
}


def test_a_file_an_earlier_release_wrote_again_gives_read(data: Path) -> None:
    set_token_tier(data, "default", Tier.DESTRUCTIVE)
    digest = default_hash(data)
    assert digest is not None
    held = json.loads(json.dumps(REWRITTEN_BY_0_6_3))
    held["tokens"][0]["tag"] = digest[:8]
    (data / TOKENS_FILE).write_text(json.dumps(held), encoding="utf-8")
    assert tiers(data) == {"default": Tier.READ, "tablet": Tier.READ}
    assert faults(data) == set()


# --- the caller's tier ---------------------------------------------------------------------------


class Caller:
    """A request as the HTTP layer leaves it, for the token ``name`` as it is now."""

    def __init__(self, data: Path, name: str) -> None:
        self.watch = TokenWatch(data)
        self.now = NOW
        self.token: Token = next(t for t in self.watch.current.tokens if t.name == name)

    def request(self, **scope: Any) -> HTTPConnection:
        user = AuthenticatedUser(
            AccessToken(token="", client_id=self.token.principal, scopes=["destructive"])
        )
        live = LiveTokens(lambda: self.watch.current, lambda: self.now)
        return HTTPConnection({"type": "http", "user": user, LIVE_TOKENS_KEY: live, **scope})


def test_the_tier_is_read_from_the_tokens_as_they_are_at_the_call(data: Path) -> None:
    set_token_tier(data, "laptop", Tier.INDEXER)
    caller = Caller(data, "laptop")
    request = caller.request()
    assert caller_tier(request) is Tier.INDEXER
    set_token_tier(data, "laptop", Tier.LOCAL)
    assert caller_tier(request) is Tier.LOCAL
    revoke_token(data, "laptop")
    assert caller_tier(request) is Tier.READ


def test_default_is_held_to_its_own_level(data: Path) -> None:
    """The token from before tokens had names is no exception (an upgraded one stays at read)."""
    set_token_tier(data, "laptop", Tier.DESTRUCTIVE)
    caller = Caller(data, "default")
    assert caller_tier(caller.request()) is Tier.READ
    set_token_tier(data, "default", Tier.LOCAL)
    assert caller_tier(caller.request()) is Tier.LOCAL


@pytest.mark.parametrize("name", ["default", "laptop"])
def test_a_request_let_in_with_a_secret_since_replaced_is_read(data: Path, name: str) -> None:
    set_token_tier(data, name, Tier.LOCAL)
    caller = Caller(data, name)
    if name == "default":
        replace_default(data, now=NOW)
        set_token_tier(data, name, Tier.DESTRUCTIVE)
    else:
        edit(data, name, sha256="cd" * 32)
    assert caller_tier(caller.request()) is Tier.READ


def test_an_expired_token_is_read(data: Path) -> None:
    make_token(data, "tablet", NOW + 10, now=NOW)
    set_token_tier(data, "tablet", Tier.LOCAL)
    caller = Caller(data, "tablet")
    assert caller_tier(caller.request()) is Tier.LOCAL
    caller.now = NOW + 10
    assert caller_tier(caller.request()) is Tier.READ


@pytest.mark.parametrize(
    "without",
    [
        {"user": None},
        {"user": "t_fake"},
        {LIVE_TOKENS_KEY: None},
        {LIVE_TOKENS_KEY: TokenSet()},
    ],
)
def test_a_request_the_http_layer_did_not_mark_is_read(data: Path, without: dict[str, Any]) -> None:
    set_token_tier(data, "laptop", Tier.DESTRUCTIVE)
    caller = Caller(data, "laptop")
    assert caller_tier(caller.request()) is Tier.DESTRUCTIVE
    assert caller_tier(caller.request(**without)) is Tier.READ


@pytest.mark.parametrize("request_", [None, object(), {"user": "x"}])
def test_a_call_with_no_http_request_is_read(request_: Any) -> None:
    assert caller_tier(request_) is Tier.READ


# --- health and the command line -----------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
def test_health_counts_the_tiers_not_taken_and_names_no_token(data: Path, enabled: bool) -> None:
    write_config(data, {"http_transport": {"enabled": enabled}})
    runtime = load_runtime(data, kinds={}, tools=frozenset({"stack_health"}), env={})
    health = Health()
    watch = TokenWatch(data)
    edit(data, "laptop", tier="superuser")
    watch.refresh()
    transport_health(runtime, health, watch, now=NOW)
    found = {m.key: m for m in health.messages()}
    if not enabled:
        assert HTTP_TIER_KEY not in found
        return
    message = found[HTTP_TIER_KEY]
    assert message.severity is Severity.ERROR
    assert message.message.startswith("1 bearer token has a tier")
    assert "laptop" not in message.message
    assert "superuser" not in message.message
    # Where the owner finds the name, which this message, read by the assistant, never holds.
    assert message.message.endswith("The Access page and `mcparr token list` show which")
    named = [row for row in listing(data, tty=True).splitlines() if "level not readable" in row]
    assert [row.split()[0] for row in named] == ["laptop"]
    edit(data, "laptop", tier="read")
    watch.refresh()
    transport_health(runtime, health, watch, now=NOW)
    assert HTTP_TIER_KEY not in {m.key for m in health.messages()}


def listing(data: Path, *, tty: bool) -> str:
    out = io.StringIO()
    assert run(data, "list", [], "never", out=out, err=io.StringIO(), tty=tty, now=NOW) == 0
    return out.getvalue()


@pytest.mark.parametrize("tty", [True, False])
def test_the_list_has_no_tier_column_until_a_token_is_above_read(data: Path, tty: bool) -> None:
    lines = listing(data, tty=tty).splitlines()
    if tty:
        assert lines[0].split() == ["name", "made", "expires", "last", "used", "state"]
    else:
        assert {len(line.split("\t")) for line in lines} == {5}
    assert not any(line.endswith("read") for line in lines)


@pytest.mark.parametrize("tty", [True, False])
def test_the_list_names_a_level_that_is_not_taken(data: Path, tty: bool) -> None:
    edit(data, "phone", tier="superuser")
    out = listing(data, tty=tty)
    assert "superuser" not in out
    rows = out.splitlines()[1:] if tty else out.splitlines()
    found = {row.split()[0]: row.endswith("read (level not readable)") for row in rows}
    assert found == {"default": False, "laptop": False, "phone": True}
    assert all(row.endswith(("read", "read (level not readable)")) for row in rows)


def test_the_list_shows_each_tier_last(data: Path) -> None:
    set_token_tier(data, "laptop", Tier.EXTERNAL)
    rows = {line.split("\t")[0]: line.split("\t") for line in listing(data, tty=False).splitlines()}
    assert {name: row[5] for name, row in rows.items()} == {
        "default": "read",
        "laptop": "external",
        "phone": "read",
    }
    header = listing(data, tty=True).splitlines()[0]
    assert header.split()[-1] == "tier"


def test_a_rename_that_the_file_allows_is_made_though_the_list_cannot_be_read(
    data: Path,
) -> None:
    # A hand edit that gives a named token the default token's hash: the list is refused, and a
    # rename, which worked in 0.6.3, still does.
    edit(data, "phone", sha256=default_hash(data))
    with pytest.raises(TokenError):
        current_tokens(data)
    err = io.StringIO()
    code = run(data, "rename", ["laptop", "desk"], "never", out=io.StringIO(), err=err, now=NOW)
    assert code == 0, err.getvalue()
    assert "desk" in stored(data)
    assert "tier" not in err.getvalue()


@pytest.mark.parametrize(
    ("action", "names", "said"),
    [
        (None, [], "the new token is at tier read"),
        ("rename", ["laptop", "desk"], "token desk is at tier read"),
    ],
)
def test_the_command_says_when_a_token_loses_its_tier(
    data: Path, action: str | None, names: list[str], said: str
) -> None:
    set_token_tier(data, "default", Tier.LOCAL)
    set_token_tier(data, "laptop", Tier.LOCAL)
    err = io.StringIO()
    run(data, action, names, "never", out=io.StringIO(), err=err, now=NOW)
    assert said in err.getvalue()
    # A token that had none to lose is told nothing about tiers.
    err = io.StringIO()
    run(data, "rename", ["phone", "tablet"], "never", out=io.StringIO(), err=err, now=NOW)
    assert "tier" not in err.getvalue()
