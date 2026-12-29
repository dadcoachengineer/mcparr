"""``mcparr token`` and its actions (#464): what scripts get, exit codes, and that nothing secret
is in an error."""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest

from mcparr.cli import main
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.token_cli import EXIT_REFUSED, run
from mcparr.tokens import TokenError, current_tokens, make_token, parse_expires

NOW = 1_800_000_000.0
HEX64 = re.compile(r"[0-9a-f]{64}")


def cli(tmp_path: Path, *args: str) -> int:
    return main([*args[:1], "--data-dir", str(tmp_path), *args[1:]], env={})


def values(capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    seen = capsys.readouterr()
    return seen.out, seen.err


def names(tmp_path: Path) -> list[str]:
    return [t.name for t in current_tokens(tmp_path).tokens]


# --- plain `mcparr token`, as scripts use it -----------------------------------------------------


def test_plain_token_prints_the_token_alone_and_says_the_rest_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(tmp_path, "token") == 0
    out, err = values(capsys)
    assert re.fullmatch(r"mcp_default_[A-Za-z0-9_-]{43}\n", out)
    assert out.strip() not in err
    assert "named default" in err
    assert "No other token is changed" in err
    assert names(tmp_path) == ["default"]


def test_plain_token_replaces_default_only_and_says_how_many_others_stay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli(tmp_path, "token")
    first = values(capsys)[0].strip()
    cli(tmp_path, "token", "make", "laptop")
    laptop = values(capsys)[0].strip()
    cli(tmp_path, "token", "make", "phone")
    values(capsys)
    assert cli(tmp_path, "token") == 0
    out, err = values(capsys)
    tokens = current_tokens(tmp_path)
    assert tokens.match(first, NOW).token is None
    assert tokens.match(out.strip(), NOW).token is not None
    assert tokens.match(laptop, NOW).token is not None
    assert "The 2 other tokens are not changed" in err
    cli(tmp_path, "token", "revoke", "phone")
    values(capsys)
    cli(tmp_path, "token")
    assert "The 1 other token is not changed" in values(capsys)[1]


def test_plain_token_takes_no_name_and_no_expiry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(tmp_path, "token", "laptop") == 2
    assert cli(tmp_path, "token", "--expires", "30d") == 2
    assert values(capsys)[0] == ""
    assert not (tmp_path / "credentials.json").exists() or names(tmp_path) == []


# --- make ----------------------------------------------------------------------------------------


def test_make_prints_the_token_alone_on_stdout_and_never_in_a_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(tmp_path, "token", "make", "laptop") == 0
    out, err = values(capsys)
    assert re.fullmatch(r"mcp_[a-z0-9]{8}_[A-Za-z0-9_-]{43}\n", out)
    assert out.strip() not in err
    assert "laptop" in err
    assert current_tokens(tmp_path).match(out.strip(), NOW).token is not None


def test_make_refuses_a_name_in_use_and_replaces_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli(tmp_path, "token", "make", "laptop")
    first = values(capsys)[0].strip()
    assert cli(tmp_path, "token", "make", "laptop") == EXIT_REFUSED
    out, err = values(capsys)
    assert out == ""
    assert "that name already" in err
    assert current_tokens(tmp_path).match(first, NOW).token is not None


@pytest.mark.parametrize("name", ["Laptop", "lap top", "default", "x" * 25, "192.0.2.1"])
def test_make_refuses_an_unsafe_name_with_nothing_on_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert cli(tmp_path, "token", "make", name) == EXIT_REFUSED
    out, err = values(capsys)
    assert out == ""
    assert err.startswith("mcparr: ")


def test_a_name_that_begins_with_a_dash_is_a_usage_error_or_follows_two_dashes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli(tmp_path, "token", "make", "-laptop")
    assert exit_.value.code == 2
    # After `--` it is the name, and the name's own rule refuses it, not the parser.
    assert main(["token", "make", "--data-dir", str(tmp_path), "--", "-laptop"], env={}) == 1
    out, err = values(capsys)
    assert out == ""
    assert "lower-case letters and digits" in err


@pytest.mark.parametrize("expires", ["", "soon", "0d", "30", "2026-02-30", "1w", "-5d"])
def test_make_refuses_an_expiry_it_cannot_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], expires: str
) -> None:
    try:
        code = cli(tmp_path, "token", "make", "laptop", "--expires", expires)
    except SystemExit as exit_:
        code = int(str(exit_.code))
    assert code in (1, 2)
    assert values(capsys)[0] == ""
    assert not (tmp_path / "tokens.json").exists()


def test_the_expiry_forms() -> None:
    assert parse_expires("never", NOW) is None
    assert parse_expires("30d", NOW) == NOW + 30 * 86_400
    assert parse_expires("1y", NOW) == NOW + 365 * 86_400
    # The end of the day named, in UTC.
    assert parse_expires("2027-01-31", NOW) == 1_801_440_000.0

    with pytest.raises(TokenError):
        parse_expires("tomorrow", NOW)


def test_an_expiry_in_the_past_or_ten_years_off_is_refused(tmp_path: Path) -> None:
    out, err = io.StringIO(), io.StringIO()
    assert run(tmp_path, "make", ["laptop"], "2000-01-01", out=out, err=err, now=NOW) == 1
    assert run(tmp_path, "make", ["laptop"], "3650d", out=out, err=err, now=NOW) == 0
    assert run(tmp_path, "make", ["phone"], "9999d", out=out, err=err, now=NOW) == 1
    assert out.getvalue().count("\n") == 1


def test_make_with_an_expiry_keeps_it(tmp_path: Path) -> None:
    out, err = io.StringIO(), io.StringIO()
    assert run(tmp_path, "make", ["laptop"], "90d", out=out, err=err, now=NOW) == 0
    (token,) = current_tokens(tmp_path).tokens
    assert token.expires == NOW + 90 * 86_400


# --- list ----------------------------------------------------------------------------------------


def listing(tmp_path: Path, *, tty: bool) -> str:
    out = io.StringIO()
    assert run(tmp_path, "list", [], "never", out=out, err=io.StringIO(), tty=tty, now=NOW) == 0
    return out.getvalue()


def test_list_for_a_pipe_is_one_tab_separated_line_for_each_token_with_no_header(
    tmp_path: Path,
) -> None:
    run(tmp_path, "make", ["laptop"], "30d", out=io.StringIO(), err=io.StringIO(), now=NOW)
    run(tmp_path, "make", ["phone"], "never", out=io.StringIO(), err=io.StringIO(), now=NOW)
    lines = listing(tmp_path, tty=False).splitlines()
    assert [line.split("\t")[0] for line in lines] == ["laptop", "phone"]
    assert lines[0].split("\t")[1:] == [
        "2027-01-15T08:00:00Z",
        "2027-02-14T08:00:00Z",
        "not known",
        "active",
    ]
    assert lines[1].split("\t")[2:] == ["-", "not known", "active"]


def test_list_for_a_terminal_is_a_table_and_says_when_there_is_none(tmp_path: Path) -> None:
    assert listing(tmp_path, tty=True) == "no tokens\n"
    assert listing(tmp_path, tty=False) == ""
    run(tmp_path, "make", ["work-desktop"], "never", out=io.StringIO(), err=io.StringIO(), now=NOW)
    text = listing(tmp_path, tty=True)
    header, row = text.splitlines()
    assert header.split() == ["name", "made", "expires", "last", "used", "state"]
    assert row.startswith("work-desktop")
    assert header.index("made") == row.index("20")
    assert "not known" in row


def test_list_shows_the_last_use_and_the_state_and_never_a_hash_or_a_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    open_credential_file(tmp_path, create=True)
    value = make_token(tmp_path, "laptop", NOW + 3 * 86_400, now=NOW)
    make_token(tmp_path, "old", NOW + 10, now=NOW)
    ids = {t.name: t.id for t in current_tokens(tmp_path).tokens}
    Database(tmp_path / "mcparr.db").touch_token(ids["laptop"], NOW + 5)
    out = io.StringIO()
    run(tmp_path, "list", [], "never", out=out, err=io.StringIO(), now=NOW + 20)
    rows = {line.split("\t")[0]: line.split("\t") for line in out.getvalue().splitlines()}
    assert rows["laptop"][3] == "2027-01-15T08:00:05Z" or rows["laptop"][3].endswith("Z")
    assert rows["laptop"][4] == "expiring"
    assert rows["old"][4] == "expired"
    # The database is there and holds no use of it: never used, which is not "not known".
    assert rows["old"][3] == "never"
    assert value not in out.getvalue()
    assert not HEX64.search(out.getvalue())
    assert ids["laptop"] not in out.getvalue()


def test_list_makes_no_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli(tmp_path, "token")
    values(capsys)
    assert not (tmp_path / "mcparr.db").exists()
    assert cli(tmp_path, "token", "list") == 0
    assert not (tmp_path / "mcparr.db").exists()


def test_a_list_writes_nothing_where_there_is_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Listing a new folder made credentials.json: a list is a read.
    assert cli(tmp_path, "token", "list") == 0
    assert list(tmp_path.iterdir()) == []
    assert cli(tmp_path, "token", "revoke", "laptop") == EXIT_REFUSED
    assert cli(tmp_path, "token", "rename", "laptop", "phone") == EXIT_REFUSED
    assert list(tmp_path.iterdir()) == []


def test_a_last_use_that_cannot_be_read_is_not_known_and_never_never(tmp_path: Path) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop", None, now=NOW)
    (tmp_path / "mcparr.db").write_bytes(b"this is not a database" * 50)
    out = io.StringIO()
    run(tmp_path, "list", [], "never", out=out, err=io.StringIO(), now=NOW + 20)
    assert out.getvalue().split("\t")[3] == "not known"


# --- revoke and rename ---------------------------------------------------------------------------


def test_revoke_takes_a_token_off_the_list_and_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli(tmp_path, "token", "make", "laptop")
    cli(tmp_path, "token", "make", "phone")
    values(capsys)
    assert cli(tmp_path, "token", "revoke", "laptop") == 0
    out, err = values(capsys)
    assert out == ""
    assert "revoked" in err
    assert names(tmp_path) == ["phone"]


def test_revoke_default(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli(tmp_path, "token")
    values(capsys)
    assert cli(tmp_path, "token", "revoke", "default") == 0
    assert names(tmp_path) == []
    # It is the one token 0.6.1 knows: going back leaves it with none, and the owner is told.
    assert "0.6.1" in values(capsys)[1]


def test_revoking_another_token_does_not_talk_of_0_6_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli(tmp_path, "token", "make", "laptop")
    values(capsys)
    assert cli(tmp_path, "token", "revoke", "laptop") == 0
    assert "0.6.1" not in values(capsys)[1]


def test_an_unknown_name_is_refused_for_revoke_and_rename(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli(tmp_path, "token", "make", "laptop")
    values(capsys)
    assert cli(tmp_path, "token", "revoke", "nobody") == EXIT_REFUSED
    assert cli(tmp_path, "token", "rename", "nobody", "x") == EXIT_REFUSED
    out, err = values(capsys)
    assert out == ""
    assert err.count("no such token") == 2
    assert names(tmp_path) == ["laptop"]


def test_rename_changes_the_name_and_keeps_the_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli(tmp_path, "token", "make", "laptop")
    value = values(capsys)[0].strip()
    assert cli(tmp_path, "token", "rename", "laptop", "work-laptop") == 0
    assert names(tmp_path) == ["work-laptop"]
    assert current_tokens(tmp_path).match(value, NOW).token is not None
    cli(tmp_path, "token", "make", "phone")
    values(capsys)
    assert cli(tmp_path, "token", "rename", "phone", "work-laptop") == EXIT_REFUSED
    assert cli(tmp_path, "token", "rename", "phone", "default") == EXIT_REFUSED


# --- use -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["token", "frobnicate"],
        ["token", "make"],
        ["token", "make", "a", "b"],
        ["token", "list", "a"],
        ["token", "revoke"],
        ["token", "rename", "a"],
        ["token", "revoke", "a", "--expires", "30d"],
        ["check", "extra"],
        ["admin", "create", "extra"],
    ],
)
def test_a_wrong_use_is_exit_2_with_the_usage_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    assert cli(tmp_path, *args) == 2
    out, err = values(capsys)
    assert out == ""
    assert "usage" in err
    assert not (tmp_path / "tokens.json").exists()


def test_a_broken_token_file_is_refused_with_a_message_and_no_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli(tmp_path, "token", "make", "laptop")
    out = values(capsys)[0].strip()
    (tmp_path / "tokens.json").write_text("not json")
    (tmp_path / "tokens.json").chmod(0o600)
    for action in (["list"], ["make", "phone"], ["revoke", "laptop"], []):
        assert cli(tmp_path, "token", *action) == EXIT_REFUSED
        seen_out, err = values(capsys)
        assert seen_out == ""
        assert "token file" in err
        assert out not in err


@pytest.mark.parametrize(
    "text", ["9999-12-31", "9999-12-30", "9999-01-01", "2100-01-01", "2037-01-01"]
)
def test_an_expiry_date_far_away_or_at_the_edge_is_refused_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    assert cli(tmp_path, "token", "make", "laptop", "--expires", text) == EXIT_REFUSED
    assert "ten years" in values(capsys)[1]
    assert not (tmp_path / "tokens.json").exists()


def test_the_words_for_a_bad_expiry_suit_where_it_is_asked() -> None:
    with pytest.raises(TokenError, match="--expires is never"):
        parse_expires("tomorrow", NOW)
    with pytest.raises(TokenError) as page:
        parse_expires("tomorrow", NOW, for_page=True)
    assert "--" not in str(page.value)
    assert "30d" not in str(page.value)
