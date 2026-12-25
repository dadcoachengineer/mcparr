"""A short code for a download, the same in every app that knows it (#498).

A download has one id wherever it is listed: a torrent's hash in Sonarr's queue and in qBittorrent,
Transmission or Deluge, an NZB's id in SABnzbd. Showing it would show a hash, which names the
torrent to anyone who can search for it, so a call shows a code made from it instead: ``dl-`` and
nine letters and digits, such as ``dl-k3m9x2pq7``. The same id gives the same code in every answer
of one installation, so an assistant that sees a stuck episode in ``sonarr_queue`` finds the same
download in ``qbittorrent_torrents`` by an equal field. It is not a key and no setting hides it.

The code is an HMAC-SHA256 of the id under a key derived from the installation's secret. Someone
who knows a torrent's hash cannot check it against a code, or make the code, without the secret,
and the same id gives another code on another installation. The key is derived with a label of
its own, so nothing else MCParr does with the secret (the fingerprint of a credential, for one) can
produce a code, and a code can't be turned into anything else. An id is compared without regard to
case and without the white space around it: Sonarr and Radarr give a torrent's hash in capitals
(``DownloadId = torrent.Hash.ToUpper()``, in each torrent client's source), qBittorrent in
lower case.

A kind never holds the secret. :func:`code` reads the key from the call it runs in, which the
service sets (:func:`deriving`) as it does a call's masking setting (``safety/shown.py``), and it
is the only way to a code. A kind that lists downloads gives its own id to :func:`code`:

- ``downloadId`` in Sonarr's and Radarr's queue and history (a torrent's hash, or a Usenet
  client's own id for the job);
- a torrent's hash in qBittorrent, Transmission and Deluge;
- SABnzbd's ``nzo_id`` (the same string as the ``downloadId`` of an arr that uses it);
- NZBGet's post-processing parameter ``drone``, which an arr sets and reads back as the id of the
  job, and not its ``NZBID``;
- Lidarr's ``downloadId``, as the other arrs'.

NZBGet's kind reads ``drone`` (:func:`mcparr.kinds.nzbget._drone`), and only that one name of a
job's ``Parameters``, which may also hold an archive's password. In a test installation the arrs'
``downloadId`` was NZBGet's ``drone`` value for 35 of 35 jobs. Made of the ``NZBID`` (a small
number such as ``412``) a code would never equal the one an arr shows, and would be the same in
every NZBGet. So a job with no ``drone`` has no code.

One limit holds for every kind: an id under :data:`MIN_ID` characters gets no code (null) and is
not hidden in a title, where ``12`` would turn ``S02E12`` into nonsense. Sonarr's source shows
two clients whose ``downloadId`` can be that short: NZBGet, for a job with no ``drone`` (its NZB
id, ``item.NzbId.ToString()``), and NzbVortex, which uses its ``AddUUID`` and only else its
numeric id (``vortexQueueItem.Id.ToString()``). Read at ``develop``, 2026-12-24. The others give
a hash, a GUID or a job id of 16 characters or more (qBittorrent, Deluge, Transmission, Aria2,
Hadouken and uTorrent a hash; SABnzbd its ``nzo_id``); Flood's key, Pneumatic's and Download
Station's ids were not checked for their length.

A code names an id, not an app. The same torrent in two clients has the same code, which is right.
Two installations of one app could in principle hold the same id (an NZBGet's ``drone`` is a GUID
and a torrent's hash is 160 bits, so only a deliberate copy; SABnzbd's ``nzo_id`` is six random
characters, so a chance match is possible but very unlikely). An answer that matters should be
checked against the client's name, which the arrs' queue rows give as ``download_client``.

A torrent's hash is never returned, logged or recorded: a kind passes it to :func:`code` and keeps
nothing of it. SABnzbd's job id (``nzo_id``) is not returned either (#516): ``sabnzbd_queue`` and
``sabnzbd_history`` have no ``id``, and the id, in a job's name or a message, reads as its code.
A job with no code (an id under :data:`MIN_ID`) can be told from another of its name only by its
place in the list.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import re
from collections.abc import Iterator
from typing import Final

PREFIX: Final = "dl-"
# No i, l or o, and no 0 or 1: nothing in a code is mistaken for something else.
ALPHABET: Final = "abcdefghjkmnpqrstuvwxyz23456789"
LENGTH: Final = 9
# An id shorter than this gets no code and is not hidden in a title. A short id (an NZB id such as
# ``12``) is the same in every app of its kind, could match another download, and replaced in a
# title (``S02E12``) would garble it. Every torrent hash (40 or 64 characters), SABnzbd's job id
# (``SABnzbd_nzo_`` and more) and an arr's GUID are longer.
MIN_ID: Final = 16
DESCRIPTION: Final = (
    "A code for this download, the same in every app that has it: the same code in a queue, "
    "history or list of Sonarr, Radarr, Lidarr or a download client means the same download. "
    "It is not the download's id. Null where the app gives no id, or one shorter than "
    f"{MIN_ID} characters, which is too short to tell one download from another."
)
PATTERN: Final = re.compile(rf"{PREFIX}[{ALPHABET}]{{{LENGTH}}}")
# A label no credential or id has: it starts with a NUL byte.
_LABEL: Final = b"\x00mcparr download code v1"

_KEY: contextvars.ContextVar[bytes | None] = contextvars.ContextVar("download_key", default=None)


def derive_key(secret: bytes, label: bytes) -> bytes:
    """The key for one kind of code, derived from the installation's ``secret`` under ``label``.
    A code kind with a label of its own cannot be made from another's key (``person_code`` uses
    this too)."""
    return hmac.new(secret, label, hashlib.sha256).digest()


def letters(key: bytes, message: bytes) -> str:
    """:data:`LENGTH` letters and digits of :data:`ALPHABET` from an HMAC-SHA256 of ``message``
    under ``key``: the core of every code."""
    digest = hmac.new(key, message, hashlib.sha256).digest()
    number = int.from_bytes(digest[:16], "big")
    out: list[str] = []
    for _ in range(LENGTH):
        number, index = divmod(number, len(ALPHABET))
        out.append(ALPHABET[index])
    return "".join(out)


@contextlib.contextmanager
def deriving(secret: bytes) -> Iterator[None]:
    """Within this block :func:`code` derives codes from ``secret``. Only a key made of it is kept,
    and only until the block ends."""
    token = _KEY.set(derive_key(secret, _LABEL))
    try:
        yield
    finally:
        _KEY.reset(token)


def code(identifier: object) -> str | None:
    """The code for a download's id, or None for an id that is not a string of at least
    :data:`MIN_ID` characters. It is an
    error to call it outside a tool call, which has the installation's key."""
    key = _KEY.get()
    if key is None:
        raise RuntimeError("a download code is derived inside a tool call")
    if not isinstance(identifier, str):
        return None
    normal = identifier.strip().casefold()
    if len(normal) < MIN_ID:
        return None
    return PREFIX + letters(key, normal.encode("utf-8"))


def hide(text: object, identifier: object) -> object:
    """``text`` with the id, wherever it stands in it in any case, replaced by its code. A client
    names a torrent by its hash until it has the torrent's metadata, and a name is text the id
    could be part of. Anything but a string is returned as it is."""
    found = code(identifier)
    if found is None or not isinstance(text, str) or not isinstance(identifier, str):
        return text
    return re.sub(re.escape(identifier.strip()), found, text, flags=re.IGNORECASE)


def is_code(value: object) -> bool:
    """Whether ``value`` has the form of a code (it need not be one of this installation's)."""
    return isinstance(value, str) and PATTERN.fullmatch(value) is not None


def is_for(wanted: str, identifier: object) -> bool:
    """Whether ``identifier`` is the id that ``wanted`` is the code of."""
    return code(identifier) == wanted
