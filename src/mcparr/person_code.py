"""A short code for a person, the same in every app that knows their media server account (#534).

"Who asked for this, and did they watch it?" needs one answer to "is this the same person?" in
Seerr, Tracearr, Tautulli, Plex, Jellyfin and Emby. A person is shown as ``pn-`` and nine letters
and digits, such as ``pn-k3m9x2pq7``, made from the id of their account on the media server. The
same account gives the same code in every answer of one installation. It is not a name, an email or
an id, and no setting hides it: where a name is hidden (Masking, display names), the code still
shows, which is the owner's decision (docs/web-interface.md).

The code is made the way a download's is (:mod:`mcparr.download_code`): an HMAC-SHA256 under a key
derived from the installation's secret, with a label of its own, so nothing else MCParr derives
from the secret can produce a person's code, and the form (``pn-``) cannot be taken for a
download's (``dl-``). Someone who knows an account id cannot check it against a code, or make the
code, without the secret, and a code cannot be turned back into an id. No tool takes an id to
compare with a code: the only input is a code an answer gave (:class:`PersonInput`), so a code
cannot be tested against guessed ids through an argument.

**Which id.** Only an id that is the same account in each app goes in, in the form each app gives
it, and the kind of server is part of what is hashed, so one number or GUID of two kinds of server
never gives one code:

- ``plex``: the plex.tv account id, a number. Seerr's ``plexId`` (``account.id`` from plex.tv,
  ``server/routes/auth.ts``), Tautulli's ``user_id`` (it looks a shared user up by the id of
  Plex's session user, and the server's owner by name, ``pmsconnect.py``), and the ``User`` id of
  Plex's sessions are this id for every user but the server's owner. **The owner is ``1`` in
  Plex's own sessions** (``plex_sessions``), a local id that every Plex server gives its own owner
  and that is not a person: 1 gets no code (null), never a wrong match. Seerr, Tautulli (by its
  users table: the session's user is found by name for the owner) and Tracearr give the owner the
  plex.tv number, so they give a code: the owner's requests match Tautulli's and Tracearr's plays
  and not ``plex_sessions``.
- ``jellyfin`` and ``emby``: the user's ``Id``, a GUID, compared as 32 lower case hex digits
  without dashes (Seerr's ``jellyfinUserId`` is ``account.User.Id`` as the server returned it, for
  both servers; Jellyfin writes it without dashes). The all-zero GUID, which a server uses for "no
  user", gets no code.

A Plex account id is one plex.tv knows, so one person has one on every Plex server. A Jellyfin or
Emby GUID is random, so two servers of one kind do not share one unless one was restored from the
other's data (the same people then have the same codes, rightly), and a Jellyfin and an Emby never
share one, since the kind of server is part of the code. The name of the server is not in the
input, and neither is its address: MCParr's answers do not always know them, and a name or
address in the input would give one person two codes where one server is reached two ways.
The same name on two servers stays two people, unless the same id says it is one.

An id that is not in its form gets no code (null): rather nothing than a guess, since a wrong match
would say that somebody watched what they didn't.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
from collections.abc import Iterator
from typing import Final

from mcparr import download_code

PREFIX: Final = "pn-"
LENGTH: Final = download_code.LENGTH
PATTERN: Final = re.compile(rf"{PREFIX}[{download_code.ALPHABET}]{{{LENGTH}}}")
DESCRIPTION: Final = (
    "A code for this person, the same in every app that knows their media server account: the "
    "same code in Seerr, Tracearr, Tautulli, Plex, Jellyfin and Emby means the same person. It is "
    "not their name, email or id. Null where the app gives no account id for them: plex_sessions "
    "gives the server's owner none (Plex calls the owner 1), so the owner's code is in Seerr, "
    "Tautulli and Tracearr and not there."
)
SENTENCE: Final = (
    "The person field is a code for the user, the same in every app, to tell who asked in Seerr "
    "from who watched in Tracearr, Tautulli or a media server: it is not an id and says nothing "
    "of the user's name. If a text also shows a numbered marker for a name that is hidden, the "
    "same marker means the same name, and the same code means the same account on a media "
    "server: two accounts of one name (two servers) have one marker and two codes."
)
# A label no credential, id or download code has: it starts with a NUL byte.
_LABEL: Final = b"\x00mcparr person code v1"
_PLEX_ID: Final = re.compile(r"[1-9][0-9]{0,11}")
_GUID: Final = re.compile(r"[0-9a-f]{32}")
# Plex's own answers give the server's owner this local id, whoever the owner is.
_PLEX_OWNER: Final = "1"
KINDS: Final = frozenset({"plex", "jellyfin", "emby"})

_KEY: contextvars.ContextVar[bytes | None] = contextvars.ContextVar("person_key", default=None)


@contextlib.contextmanager
def deriving(secret: bytes) -> Iterator[None]:
    """Within this block :func:`code` derives codes from ``secret``. Only a key made of it is
    kept, and only until the block ends."""
    token = _KEY.set(download_code.derive_key(secret, _LABEL))
    try:
        yield
    finally:
        _KEY.reset(token)


def _normal(server: str, identifier: object) -> str | None:
    if server == "plex":
        if isinstance(identifier, bool):
            return None
        text = str(identifier) if isinstance(identifier, int) else identifier
        if not isinstance(text, str):
            return None
        text = text.strip()
        if _PLEX_ID.fullmatch(text) is None or text == _PLEX_OWNER:
            return None
        return text
    if not isinstance(identifier, str):
        return None
    guid = identifier.strip().replace("-", "").casefold()
    if _GUID.fullmatch(guid) is None or guid == "0" * 32:
        return None
    return guid


def code(server: str, identifier: object) -> str | None:
    """The code for a person's account id on a ``server`` of kind ``plex``, ``jellyfin`` or
    ``emby``, or None for a kind or an id that is not in the form of that kind, and for Plex's
    owner. It is an error to call it outside a tool call, which has the installation's key."""
    key = _KEY.get()
    if key is None:
        raise RuntimeError("a person code is derived inside a tool call")
    if server not in KINDS:
        return None
    normal = _normal(server, identifier)
    if normal is None:
        return None
    return PREFIX + download_code.letters(key, f"{server}\x00{normal}".encode())


def is_code(value: object) -> bool:
    """Whether ``value`` has the form of a code (it need not be one of this installation's)."""
    return isinstance(value, str) and PATTERN.fullmatch(value) is not None
