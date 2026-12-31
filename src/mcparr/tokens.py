"""The HTTP transport's bearer tokens (#464): several, each with a name and perhaps an expiry.

Where each fact lives, so that going back to 0.6.1 is safe:

- The hash of the token named ``default`` stays in the credential file as ``mcp_token_sha256``,
  exactly as 0.6.1 keeps it. 0.6.1 rewrites that file with only the keys it knows, so nothing new
  goes into it.
- Every other token, and ``default``'s own ``made`` time, are in ``tokens.json``, which 0.6.1 never
  reads or writes. Without it, ``default`` is built in memory from the credential file, so an
  upgrade writes nothing and a data directory with no token behaves as it did.
- When each token was last used is in the database (:mod:`mcparr.db`, ``token_use``).

Writes that touch both files go in an order that fails closed (see :func:`revoke_token`): a crash
between them never leaves a revoked token that works, and a token is shown to its owner only after
every write succeeded. Only the server's interface and the command line write; a ``--stdio``
process loads the file, if at all, and never writes it.

A token may have a **tier** (:class:`~mcparr.writes.classes.Tier`), how far it may go. It is an
optional field of the token's entry in ``tokens.json``; ``default``'s entry counts only while its
tag is that of the hash in force. Whatever cannot be read as one of the tiers is ``read``. A new
token is ``read`` unless the signed-in web interface made it with another tier; a replaced
``default`` and a renamed token are ``read``. Release 0.6.3 ignores the field and
drops it when it writes the file. Release 0.5.0 never writes the file. So after a way back and
forward again a token has its level again, unless an older release wrote the file in between.

A token's value is ``mcp_<id>_<random>`` for a named one and ``mcp_default_<random>`` for
``default``, or the random string alone for a ``default`` made by an older release. The id is not
secret. It lets the log say that a presented value names a token that is
no longer on the list, which a hash that was deleted cannot tell.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import stat
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, NamedTuple

from mcparr.credentials import (
    CredentialError,
    credential_lock,
    new_default_value,
    open_credential_file,
    replace_private_file,
    save_credential_file,
)
from mcparr.db import Database, DatabaseError
from mcparr.files import FileTooLargeError, read_regular
from mcparr.writes.classes import Tier

_log = logging.getLogger(__name__)
DATABASE_FILE: Final = "mcparr.db"

TOKENS_FILE: Final = "tokens.json"
DEFAULT_NAME: Final = "default"
MAX_TOKENS: Final = 32
MAX_FILE_BYTES: Final = 64 * 1024
# Warned about this long before an expiry.
WARN_SECONDS: Final = 14 * 86_400
USE_WRITE_SECONDS: Final = 60.0

_FORMAT_VERSION: Final = 1
_NAME: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,23}")
_ID: Final = re.compile(r"[a-z0-9]{8}")
_TAG: Final = re.compile(r"[0-9a-f]{8}")
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")
_VALUE_ID: Final = re.compile(r"mcp_([a-z0-9]{8})_")
_ID_ALPHABET: Final = "abcdefghijklmnopqrstuvwxyz0123456789"
_TIERS: Final = {tier.value: tier for tier in Tier}
# The longest value of a tier that is not taken that is written back as it was.
_MAX_KEPT: Final = 32


class TokenError(CredentialError):
    """A token file or a change to the tokens is refused. The message never holds a value."""


_DAYS: Final = re.compile(r"([1-9][0-9]{0,3})([dy])")
_DATE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
EXPIRES_HELP: Final = "never, 30d, 90d, 1y or a date as YYYY-MM-DD (the end of that day, UTC)"


def _expires_help(for_page: bool) -> str:
    return (
        "never, 30 days, 90 days, 1 year or a date" if for_page else f"--expires is {EXPIRES_HELP}"
    )


def parse_expires(text: str, now: float, *, for_page: bool = False) -> float | None:
    """The time an expiry value says, or None for ``never``. Raises TokenInvalid, with words for
    the command line, or for the page where ``for_page`` is set. A date at the edge of what a
    time can hold is refused as too far away, never a traceback."""
    if text == "never":
        return None
    days = _DAYS.fullmatch(text)
    if days is not None:
        count = int(days.group(1)) * (365 if days.group(2) == "y" else 1)
        return now + count * 86_400
    if _DATE.fullmatch(text):
        try:
            day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
            return (day + timedelta(days=1)).timestamp()
        except OverflowError:
            # 9999-12-31 and the days beside it: the end of that day is past what a date holds.
            raise TokenInvalid("the expiry is more than ten years away") from None
        except ValueError:
            pass
    raise TokenInvalid(
        f"choose an expiry: {_expires_help(True)}" if for_page else _expires_help(False)
    )


class TokenInvalid(TokenError):
    """What was asked for is not allowed whatever the list holds: a name or an expiry that breaks
    a rule. Not a fault of the files."""


class StaleTokens(TokenError):
    """The list changed since the caller read it: nothing was written."""


class TokenConflict(TokenError):
    """A change that the list as it stands does not allow: a name in use, the most tokens, or a
    token that is not there."""


# The furthest an expiry may be: it is a date a person chose, and a typo must not make a token last
# for good.
MAX_EXPIRY_SECONDS: Final = 10 * 365 * 86_400


@dataclass(frozen=True)
class Token:
    id: str
    name: str
    sha256: str = dataclasses.field(repr=False)
    made: float | None = None
    expires: float | None = None
    tier: Tier = Tier.READ
    # The file holds a tier for this token that is not taken, so it is ``read``.
    tier_fault: bool = False

    @property
    def principal(self) -> str:
        """The name of this token and its secret for a session: a replaced secret is another."""
        return f"{self.id}:{self.sha256[:16]}"

    def expired(self, now: float) -> bool:
        return self.expires is not None and now >= self.expires

    def state(self, now: float) -> str:
        """``expired``, ``expiring`` (within the warning time) or ``active``."""
        if self.expired(now):
            return "expired"
        if self.expires is not None and self.expires - now <= WARN_SECONDS:
            return "expiring"
        return "active"


@dataclass(frozen=True)
class Match:
    """How a presented value compares with the list. ``token`` is set when its hash is on the list,
    also when it has expired. ``unlisted`` says only that the value names a token id that is not on
    the list (a value made by MCParr, for a token since revoked); it proves nothing, since anyone
    can write an id."""

    token: Token | None = None
    expired: bool = False
    unlisted: bool = False


@dataclass(frozen=True)
class TokenSet:
    """The tokens in force, with each hash."""

    tokens: tuple[Token, ...] = ()

    def match(self, presented: str, now: float) -> Match:
        """Compare ``presented`` with every hash, in constant time for the list's length: the same
        number of comparisons wherever, or whether, one matches."""
        digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
        found: Token | None = None
        for token in self.tokens:
            hit = hmac.compare_digest(digest, token.sha256)
            found = token if hit else found
        if found is not None:
            return Match(found, found.expired(now))
        named = _VALUE_ID.match(presented)
        unlisted = named is not None and all(t.id != named.group(1) for t in self.tokens)
        return Match(unlisted=unlisted)

    @property
    def revision(self) -> str:
        """Names the list as it stands: the same for the same ids, names, hashes, expiries and
        tiers, and another after any change to them, a replaced ``default`` included. A page
        sends the one it read, and a change drawn from an older list is refused. It holds no
        secret: a hash is cut to its first characters, as a token's tag was."""
        # A ``read`` token adds nothing, so a list without tiers has the revision it had.
        parts = [
            [t.id, t.name, t.sha256[:16], t.expires]
            + ([] if t.tier is Tier.READ else [t.tier.value])
            for t in self.tokens
        ]
        raw = json.dumps(parts, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def usable(self, now: float) -> int:
        return sum(1 for t in self.tokens if not t.expired(now))

    def expiring(self, now: float) -> int:
        """Tokens not yet expired that expire within the warning time."""
        return sum(
            1
            for t in self.tokens
            if t.expires is not None and not t.expired(now) and t.expires - now <= WARN_SECONDS
        )

    def expired_count(self, now: float) -> int:
        return sum(1 for t in self.tokens if t.expired(now))

    def tier_faults(self) -> int:
        """Tokens whose tier in the file is not taken."""
        return sum(1 for t in self.tokens if t.tier_fault)

    def current(self, admitted: Token, now: float) -> str | None:
        """Why ``admitted``, a token a request was let in with, no longer holds: ``revoked``,
        ``replaced`` (its id is there with another hash), ``expired`` or ``tier changed``; None
        while it does."""
        same = next((t for t in self.tokens if t.id == admitted.id), None)
        if same is None:
            return "revoked"
        if same.sha256 != admitted.sha256:
            return "replaced"
        if same.expired(now):
            return "expired"
        return "tier changed" if same.tier is not admitted.tier else None


# --- names -------------------------------------------------------------------------------------


def check_name(name: str) -> str:
    """``name`` if it is safe to show and to log: 1 to 24 ASCII characters, lower-case letters and
    digits, then also dots, dashes and underscores. ASCII only, so no look-alike letter, no
    zero-width or direction character and no case twin; and one the log's masker leaves alone, so
    it is never shown as a redaction."""
    from mcparr.safety.masker import mask_for_log

    if not name.isascii() or _NAME.fullmatch(name) is None:
        raise TokenInvalid(
            "a token's name is 1 to 24 characters: lower-case letters and digits, then also "
            "dots, dashes and underscores"
        )
    if mask_for_log(name) != name:
        raise TokenInvalid(
            "that name looks like a secret and would be hidden in the log: change it"
        )
    return name


# --- reading -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    """One token as ``tokens.json`` holds it. ``default`` has no hash here."""

    id: str
    name: str
    sha256: str | None
    made: float | None
    expires: float | None
    tag: str | None
    tier: Tier = Tier.READ
    tier_fault: bool = False
    # What the file holds where the tier is not taken, to be written back: see :func:`_kept`.
    tier_raw: str | float | None = None


def _kept(value: object) -> str | float | None:
    """``value``, a tier that is not taken, as a write puts it back, so that the fault is still
    there to be seen: a short text or a number as it was, and ``null``, which is no tier either,
    for anything else. A large or nested value must not make the file too large to write."""
    if isinstance(value, str | int | float) and len(repr(value)) <= _MAX_KEPT:
        return value
    return None


def _tier(raw: dict[str, object]) -> tuple[Tier, bool]:
    """The entry's tier, and whether it holds one that is not taken. Anything but the exact word
    of a tier is ``read``: it never widens what a token may do."""
    if "tier" not in raw:
        return Tier.READ, False
    value = raw["tier"]
    found = _TIERS.get(value) if isinstance(value, str) else None
    return (found, False) if found is not None else (Tier.READ, True)


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """A JSON object of the token file. One that names ``tier`` twice says no one tier."""
    found = dict(pairs)
    if sum(1 for key, _ in pairs if key == "tier") > 1:
        found["tier"] = None
    return found


def _number(value: object, what: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TokenError(f"the token file has an invalid {what}")
    try:
        number = float(value)
    except OverflowError:
        raise TokenError(f"the token file has an invalid {what}") from None
    # NaN compares as neither past nor future, so a token that has it would never expire.
    if not math.isfinite(number):
        raise TokenError(f"the token file has an invalid {what}")
    return number


def _entry(raw: object) -> _Entry:
    if not isinstance(raw, dict):
        raise TokenError("the token file has an invalid entry")
    token_id, name = raw.get("id"), raw.get("name")
    if not isinstance(token_id, str) or not isinstance(name, str):
        raise TokenError("the token file has an invalid entry")
    sha, tag = raw.get("sha256"), raw.get("tag")
    made, expires = _number(raw.get("made"), "time"), _number(raw.get("expires"), "time")
    tier, fault = _tier(raw)
    held = _kept(raw.get("tier")) if fault else None
    if token_id == DEFAULT_NAME:
        if (
            name != DEFAULT_NAME
            or sha is not None
            or expires is not None
            or not (tag is None or (isinstance(tag, str) and _TAG.fullmatch(tag)))
        ):
            raise TokenError("the token file has an invalid entry for the default token")
        return _Entry(token_id, name, None, made, None, tag, tier, fault, held)
    if _ID.fullmatch(token_id) is None or not (isinstance(sha, str) and _SHA256_HEX.fullmatch(sha)):
        raise TokenError("the token file has an invalid entry")
    try:
        check_name(name)
    except TokenError:
        raise TokenError("the token file has an invalid name") from None
    if name == DEFAULT_NAME:
        raise TokenError("the token file has an invalid name")
    return _Entry(token_id, name, sha, made, expires, None, tier, fault, held)


def _parse(raw: bytes) -> list[_Entry]:
    try:
        data = json.loads(raw, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise TokenError("the token file is not valid JSON") from None
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(data, dict) or type(version) is not int or version != _FORMAT_VERSION:
        raise TokenError("the token file has an unknown format")
    listed = data.get("tokens")
    if not isinstance(listed, list) or len(listed) > MAX_TOKENS + 1:
        raise TokenError("the token file has an invalid list")
    entries = [_entry(item) for item in listed]
    if len({e.id for e in entries}) != len(entries) or len({e.name for e in entries}) != len(
        entries
    ):
        raise TokenError("the token file names a token twice")
    hashes = [e.sha256 for e in entries if e.sha256 is not None]
    if len(set(hashes)) != len(hashes):
        raise TokenError("the token file holds one token under two names")
    return entries


def _read_entries(data_dir: Path) -> list[_Entry]:
    path = data_dir / TOKENS_FILE
    try:
        info = path.lstat()
    except FileNotFoundError:
        return []
    except OSError as error:
        raise TokenError(f"the token file cannot be read: {type(error).__name__}") from None
    try:
        if not stat.S_ISREG(info.st_mode):
            raise TokenError("the token file is not a regular file")
        if info.st_mode & 0o077:
            raise TokenError("the token file is readable by others: set its mode to 0600")
        return _parse(read_regular(path, MAX_FILE_BYTES))
    except TokenError:
        raise
    except FileTooLargeError:
        raise TokenError("the token file is too large") from None
    except OSError as error:
        raise TokenError(f"the token file cannot be read: {type(error).__name__}") from None


def _build(default_hash: str | None, entries: Sequence[_Entry]) -> TokenSet:
    tokens: list[Token] = []
    if default_hash is not None:
        mine = next((e for e in entries if e.id == DEFAULT_NAME), None)
        # Metadata whose tag is not this hash's was written for another token (0.6.1 replaced it
        # meanwhile, or a write between the two files did not finish): its made time is dropped.
        known = mine is not None and mine.tag == default_hash[:8]
        # A tier written for another hash is not this token's.
        stale = mine is not None and not known and (mine.tier is not Tier.READ or mine.tier_fault)
        tokens.append(
            Token(
                DEFAULT_NAME,
                DEFAULT_NAME,
                default_hash,
                mine.made if known and mine else None,
                tier=mine.tier if known and mine else Tier.READ,
                tier_fault=stale or bool(known and mine and mine.tier_fault),
            )
        )
    for e in entries:
        if e.sha256 is not None:
            tokens.append(Token(e.id, e.name, e.sha256, e.made, e.expires, e.tier, e.tier_fault))
    return TokenSet(tuple(tokens))


def current_tokens(data_dir: Path) -> TokenSet:
    """The tokens in force on disk now, read fresh from both files."""
    credentials = open_credential_file(data_dir, create=False)
    return load_tokens(data_dir, credentials.mcp_token_sha256)


def load_tokens(data_dir: Path, default_hash: str | None) -> TokenSet:
    """The tokens in force: ``default`` from the credential file's hash, the rest from
    ``tokens.json``. Reads only, never writes."""
    built = _build(default_hash, _read_entries(data_dir))
    hashes = [t.sha256 for t in built.tokens]
    if len(set(hashes)) != len(hashes):
        raise TokenError("the token file holds one token under two names")
    return built


def default_only(default_hash: str | None) -> TokenSet:
    """What is in force when ``tokens.json`` cannot be used: ``default`` alone, whose hash is in
    the credential file. Every named token is refused, so none stays that was revoked."""
    return _build(default_hash, [])


# --- writing -----------------------------------------------------------------------------------


@contextlib.contextmanager
def _locked(data_dir: Path) -> Iterator[None]:
    """The one lock of every writer of the credential file and ``tokens.json``."""
    try:
        with credential_lock(data_dir):
            yield
    except CredentialError as error:
        if isinstance(error, TokenError):
            raise
        raise TokenError(str(error)) from None


def _serialize(entries: Sequence[_Entry]) -> bytes:
    listed: list[dict[str, object]] = []
    for e in entries:
        item: dict[str, object] = {"id": e.id, "name": e.name}
        if e.sha256 is not None:
            item["sha256"] = e.sha256
        if e.tag is not None:
            item["tag"] = e.tag
        if e.made is not None:
            item["made"] = e.made
        if e.expires is not None:
            item["expires"] = e.expires
        # ``read`` is what no field means. A tier that is not taken is written back as it was.
        if e.tier_fault:
            item["tier"] = e.tier_raw
        elif e.tier is not Tier.READ:
            item["tier"] = e.tier.value
        listed.append(item)
    return json.dumps(
        {"version": _FORMAT_VERSION, "tokens": listed}, indent=2, sort_keys=True
    ).encode("utf-8")


def _write_entries(data_dir: Path, entries: Sequence[_Entry]) -> None:
    try:
        replace_private_file(data_dir, TOKENS_FILE, _serialize(entries), max_bytes=MAX_FILE_BYTES)
    except TokenError:
        raise
    except CredentialError as error:
        raise TokenError(str(error)) from None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _unused_id(taken: set[str]) -> str:
    while True:
        candidate = "".join(secrets.choice(_ID_ALPHABET) for _ in range(8))
        if candidate not in taken and candidate != DEFAULT_NAME:
            return candidate


def _check_expected(
    credentials_hash: str | None, entries: Sequence[_Entry], expected: str | None
) -> None:
    if expected is not None and _build(credentials_hash, entries).revision != expected:
        raise StaleTokens("the tokens changed since this was read: nothing was changed")


def _check_new(name: str, expires: float | None, now: float) -> None:
    check_name(name)
    if name == DEFAULT_NAME:
        raise TokenInvalid("the name default is kept for the token made before tokens had names")
    if expires is not None and expires <= now:
        raise TokenInvalid("the expiry is already past")
    if expires is not None and expires > now + MAX_EXPIRY_SECONDS:
        raise TokenInvalid("the expiry is more than ten years away")


def _check_room(
    credentials_hash: str | None, entries: Sequence[_Entry], name: str, expected: str | None
) -> None:
    """Refuse where the list as it stands takes no token of this name."""
    _check_expected(credentials_hash, entries, expected)
    count = len([e for e in entries if e.sha256 is not None])
    count += credentials_hash is not None
    if count >= MAX_TOKENS:
        raise TokenConflict(f"there are {MAX_TOKENS} tokens already: revoke one first")
    if any(e.name == name for e in entries):
        raise TokenConflict("a token has that name already")


def new_token_id(
    data_dir: Path,
    name: str,
    expires: float | None = None,
    *,
    now: float,
    expected: str | None = None,
) -> str:
    """The id for a token :func:`make_token` is about to make, for a record that has to be written
    before the token is. Refuses what ``make_token`` would refuse, and writes nothing."""
    _check_new(name, expires, now)
    with _locked(data_dir):
        credentials = open_credential_file(data_dir, create=False)
        entries = _read_entries(data_dir)
        _check_room(credentials.mcp_token_sha256, entries, name, expected)
        return _unused_id({e.id for e in entries})


def make_token(
    data_dir: Path,
    name: str,
    expires: float | None = None,
    *,
    now: float | None = None,
    expected: str | None = None,
    tier: Tier = Tier.READ,
    token_id: str | None = None,
) -> str:
    """Make a named token and return its value, to be shown once. One file changes, so it either
    is on the list or is not. It never replaces anything: a name in use is refused.

    ``token_id`` is one that :func:`new_token_id` gave. Only the signed-in web interface may come
    to pass a ``tier`` other than ``read`` (R7), as with :func:`set_token_tier`."""
    when = time.time() if now is None else now
    _check_new(name, expires, when)
    with _locked(data_dir):
        credentials = open_credential_file(data_dir, create=False)
        entries = _read_entries(data_dir)
        _check_room(credentials.mcp_token_sha256, entries, name, expected)
        taken = {e.id for e in entries}
        if token_id is None:
            token_id = _unused_id(taken)
        elif token_id in taken:
            raise TokenConflict("a token has that id already")
        value = f"mcp_{token_id}_{secrets.token_urlsafe(32)}"
        entry = _Entry(token_id, name, _digest(value), when, expires, None, tier)
        _write_entries(data_dir, [*entries, entry])
    return value


def _named(credentials_hash: str | None, entries: Sequence[_Entry], ref: str, by_id: bool) -> str:
    """The name of the token ``ref`` says (by its id, or by its name), or a TokenConflict."""
    if ref == DEFAULT_NAME and credentials_hash is not None:
        return DEFAULT_NAME
    for e in entries:
        if e.sha256 is not None and (e.id if by_id else e.name) == ref:
            return e.name
    raise TokenConflict("there is no such token")


class Lost(NamedTuple):
    """The token a change took a tier from: its id and the tier it had, read under the lock."""

    token_id: str
    tier: Tier


def revoke_token(
    data_dir: Path, ref: str, *, expected: str | None = None, by_id: bool = False
) -> Lost:
    """Take a token off the list. A named token is in one file. ``default`` is in two: the
    credential file's hash goes first, so a crash between the two leaves ``default`` revoked and
    only its metadata behind, which is ignored; the other order would leave a revoked token that
    works."""
    with _locked(data_dir):
        credentials = open_credential_file(data_dir, create=False)
        entries = _read_entries(data_dir)
        _check_expected(credentials.mcp_token_sha256, entries, expected)
        name = _named(credentials.mcp_token_sha256, entries, ref, by_id)
        lost = next((Lost(e.id, e.tier) for e in entries if e.name == name), Lost(name, Tier.READ))
        if name == DEFAULT_NAME:
            save_credential_file(data_dir, dataclasses.replace(credentials, mcp_token_sha256=None))
            _write_entries(data_dir, [e for e in entries if e.id != DEFAULT_NAME])
            return lost
        _write_entries(data_dir, [e for e in entries if e.name != name])
    return lost


class Renamed(NamedTuple):
    """A token's new name, by its id, and when it got it."""

    token_id: str
    name: str
    at: float
    # The tier the token had before the rename, which sets it back to ``read``.
    had: Tier = Tier.READ


def keep_renamed_name(data_dir: Path, renamed: Renamed) -> None:
    """Keep the new name of a renamed token where Activity can find it after a revoke (#607),
    for a token renamed and revoked with no call between. Called after the tokens' lock is let
    go, since a locked database makes it wait; and off the event loop in the server. Only where a
    database exists: with none there is no call to label. A database that cannot be written never
    fails the rename, nor the revoke after it: Activity then shows the name of the token's last
    call."""
    path = data_dir / DATABASE_FILE
    if not path.exists():
        return
    try:
        Database(path).note_token_names({renamed.token_id: renamed.name}, renamed.at)
    except (DatabaseError, OSError):
        _log.warning("a renamed bearer token's name was not kept for Activity")


def rename_token(
    data_dir: Path, ref: str, new: str, *, expected: str | None = None, by_id: bool = False
) -> Renamed:
    """Give a token a new name, and the tier ``read``: a tier is given to a token under the name
    its owner saw. Returns the new name for :func:`keep_renamed_name`, which the caller runs
    once this has returned and the lock is gone. The time is taken here, under the lock, so that of
    two renames whose names are kept late the last one wins."""
    check_name(new)
    with _locked(data_dir):
        credentials = open_credential_file(data_dir, create=False)
        entries = _read_entries(data_dir)
        _check_expected(credentials.mcp_token_sha256, entries, expected)
        old = _named(credentials.mcp_token_sha256, entries, ref, by_id)
        if DEFAULT_NAME in (old, new):
            raise TokenInvalid(
                "the name default is kept for the token made before tokens had names"
            )
        if any(e.name == new for e in entries):
            raise TokenConflict("a token has that name already")
        _write_entries(
            data_dir,
            [
                dataclasses.replace(e, name=new, tier=Tier.READ, tier_fault=False)
                if e.name == old
                else e
                for e in entries
            ],
        )
        entry = next(e for e in entries if e.name == old)
        return Renamed(entry.id, new, time.time(), entry.tier)


def replace_default(data_dir: Path, *, now: float | None = None) -> str:
    """A new token for ``default`` (made again if it was revoked), as ``mcparr token`` always
    did: the old value stops working, and no other token is touched. The credential file is
    written first, the metadata after. A crash between leaves the new hash in force and
    ``default``'s made time unknown (its tag is not this hash's); the owner was shown nothing yet,
    so no shown token fails, and no old one works."""
    when = time.time() if now is None else now
    with _locked(data_dir):
        credentials = open_credential_file(data_dir, create=False)
        entries = _read_entries(data_dir)
        value = new_default_value()
        digest = _digest(value)
        save_credential_file(data_dir, dataclasses.replace(credentials, mcp_token_sha256=digest))
        mine = _Entry(DEFAULT_NAME, DEFAULT_NAME, None, when, None, digest[:8])
        _write_entries(data_dir, [mine, *(e for e in entries if e.id != DEFAULT_NAME)])
    return value


def set_token_tier(
    data_dir: Path, ref: str, tier: Tier, *, expected: str | None = None, by_id: bool = False
) -> Tier:
    """Give a token a tier; returns the one it had. Only the signed-in web interface may come to
    call this (R7): no bearer token, tool or command reaches it."""
    if not isinstance(tier, Tier):
        raise TokenInvalid("that is not a tier")
    with _locked(data_dir):
        credentials = open_credential_file(data_dir, create=False)
        default_hash = credentials.mcp_token_sha256
        entries = _read_entries(data_dir)
        _check_expected(default_hash, entries, expected)
        name = _named(default_hash, entries, ref, by_id)
        had = next(t.tier for t in _build(default_hash, entries).tokens if t.name == name)
        if name == DEFAULT_NAME and default_hash is not None:
            mine = next((e for e in entries if e.id == DEFAULT_NAME), None)
            made = mine.made if mine is not None and mine.tag == default_hash[:8] else None
            entry = _Entry(
                DEFAULT_NAME, DEFAULT_NAME, None, made, None, default_hash[:8], tier=tier
            )
            _write_entries(data_dir, [entry, *(e for e in entries if e.id != DEFAULT_NAME)])
        else:
            _write_entries(
                data_dir,
                [
                    dataclasses.replace(e, tier=tier, tier_fault=False) if e.name == name else e
                    for e in entries
                ],
            )
    return had


# --- last use ----------------------------------------------------------------------------------


class UseClock:
    """Decides when a token's last use is written: at most once in :data:`USE_WRITE_SECONDS` for
    each token, whatever the rate of calls. A write that fails is not tried again before then."""

    def __init__(self, seconds: float = USE_WRITE_SECONDS) -> None:
        self._seconds = seconds
        self._last: dict[str, float] = {}

    def due(self, token_id: str, now: float) -> bool:
        last = self._last.get(token_id)
        # A clock set back is not waited out: the time it shows is earlier than the last write.
        if last is not None and 0 <= now - last < self._seconds:
            return False
        self._last[token_id] = now
        return True

    def forget_except(self, ids: Sequence[str]) -> None:
        keep = set(ids)
        for gone in [i for i in self._last if i not in keep]:
            del self._last[gone]
