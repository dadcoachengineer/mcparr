"""``mcparr token``: make, list, revoke and rename the HTTP transport's bearer tokens (#464).

Plain ``mcparr token`` is what scripts have always called: it prints one new token on standard
output, and nothing else there, and it replaces the token named ``default`` only. Everything
else goes to standard error. An error never holds a token or a hash.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, TextIO

from mcparr.credentials import CredentialError, open_credential_file
from mcparr.db import Database, DatabaseError
from mcparr.runtime import is_new_data_dir
from mcparr.tokens import (
    DEFAULT_NAME,
    Token,
    TokenConflict,
    TokenError,
    current_tokens,
    keep_renamed_name,
    make_token,
    parse_expires,
    rename_token,
    replace_default,
    revoke_token,
)
from mcparr.writes.classes import Tier

DATABASE_FILE: Final = "mcparr.db"
EXIT_OK: Final = 0
EXIT_REFUSED: Final = 1
EXIT_USAGE: Final = 2

ACTIONS: Final = {"make": 1, "list": 0, "revoke": 1, "rename": 2}


def _when(moment: float | None) -> str:
    if moment is None:
        return "-"
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _last_used(data_dir: Path) -> dict[str, float] | None:
    """When each token was last used, or None where that is not known: the database is opened
    only where it exists, so listing never makes one, and one that cannot be read says nothing."""
    if not (data_dir / DATABASE_FILE).exists():
        return None
    try:
        return Database(data_dir / DATABASE_FILE).token_last_used()
    except DatabaseError:
        return None


def _used(used: dict[str, float] | None, token: Token) -> str:
    # "never" is said only where the use is known: not known is not never.
    if used is None:
        return "not known"
    last = used.get(token.id)
    return "never" if last is None else _when(last)


def _row(token: Token, used: dict[str, float] | None, now: float) -> list[str]:
    return [
        token.name,
        _when(token.made),
        _when(token.expires),
        _used(used, token),
        token.state(now),
    ]


def _level(token: Token) -> str:
    return f"{token.tier.value} (level not readable)" if token.tier_fault else token.tier.value


def _list(data_dir: Path, out: TextIO, tty: bool, now: float) -> None:
    used = _last_used(data_dir)
    tokens = current_tokens(data_dir).tokens
    rows = [_row(t, used, now) for t in tokens]
    header = ["name", "made", "expires", "last used", "state"]
    # The tier has a column only where some token is above read, or has a level that is not
    # taken: until then the list is as it was.
    if any(t.tier is not Tier.READ or t.tier_fault for t in tokens):
        header.append("tier")
        rows = [[*row, _level(t)] for row, t in zip(rows, tokens, strict=True)]
    if not tty:
        # For a pipe: one tab-separated line for each token, times in UTC, "-" for none, and
        # "never" or "not known" for the last use.
        for row in rows:
            out.write("\t".join(row) + "\n")
        return
    if not rows:
        out.write("no tokens\n")
        return
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    for row in [header, *rows]:
        out.write(
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
            + "\n"
        )


def _had_tier(data_dir: Path, name: str) -> bool:
    """Whether the token ``name`` has a tier above ``read``, which the change about to be made
    takes from it. It only words a message, so a file that cannot be listed says no: whether the
    change itself can be made is for the change to say."""
    try:
        tokens = current_tokens(data_dir).tokens
    except CredentialError:
        return False
    return any(t.name == name and t.tier is not Tier.READ for t in tokens)


def run(
    data_dir: Path,
    action: str | None,
    names: Sequence[str],
    expires: str,
    *,
    out: TextIO,
    err: TextIO,
    tty: bool = False,
    now: float | None = None,
) -> int:
    """Run ``mcparr token`` (``action`` None) or one of its actions; returns the exit code: 0, 1
    for a change that is refused (the message says why, and holds no secret), 2 for a use that is
    wrong (the caller prints the usage)."""
    when = time.time() if now is None else now
    try:
        if action in ("list", "revoke", "rename") and is_new_data_dir(data_dir):
            # Nothing has been made here, and these write nothing to start an install.
            if action == "list":
                if tty:
                    out.write("no tokens\n")
                return EXIT_OK
            raise TokenConflict("there is no such token")
        if action in (None, "make"):
            # Only a command that makes a token may start a new install's credential file: a list,
            # a revoke and a rename write nothing where there is none.
            open_credential_file(data_dir, create=is_new_data_dir(data_dir))
        if action is None:
            raised = _had_tier(data_dir, DEFAULT_NAME)
            value = replace_default(data_dir, now=when)
            others = len([t for t in current_tokens(data_dir).tokens if t.name != DEFAULT_NAME])
            out.write(f"{value}\n")
            err.write(
                "mcparr: this is the new bearer token named default. It is shown once and stored "
                "only as a hash; the earlier default token no longer works. "
                + (
                    "No other token is changed."
                    if others == 0
                    else f"The {others} other tokens are not changed."
                    if others > 1
                    else "The 1 other token is not changed."
                )
                + "\n"
            )
            if raised:
                err.write("mcparr: the new token is at tier read.\n")
        elif action == "make":
            value = make_token(data_dir, names[0], parse_expires(expires, when), now=when)
            out.write(f"{value}\n")
            err.write(
                f"mcparr: token {names[0]} made. It is shown once and stored only as a hash.\n"
            )
        elif action == "list":
            _list(data_dir, out, tty, when)
        elif action == "revoke":
            revoke_token(data_dir, names[0])
            err.write(
                f"mcparr: token {names[0]} revoked. A running server stops accepting it within "
                "a few seconds, and ends its open sessions.\n"
            )
            if names[0] == DEFAULT_NAME:
                err.write(
                    "mcparr: default is the one token that release 0.6.1 knows. Going back to "
                    "0.6.1 now leaves it with no token until you run mcparr token.\n"
                )
        else:
            raised = _had_tier(data_dir, names[0])
            keep_renamed_name(data_dir, rename_token(data_dir, names[0], names[1]))
            err.write(f"mcparr: token {names[0]} is now named {names[1]}.\n")
            if raised:
                err.write(f"mcparr: token {names[1]} is at tier read.\n")
    except TokenError as error:
        err.write(f"mcparr: {error}\n")
        return EXIT_REFUSED
    return EXIT_OK
