"""One list of words for where a download stands and why a queue does not move, shared by every
download client (SABnzbd, NZBGet, qBittorrent, Transmission and Deluge), so that an assistant reads
the same word for the same thing whatever the client calls it (#531).

Two lists, both closed:

- :data:`Standing` is where one download stands (``standing`` of a job or a torrent). It comes
  from the state the client itself reports for the download, by :func:`from_state` with the
  client's own table, and is null where the client's state is not in that table.
- :data:`Why` is why a client's whole queue does not move (``not_moving_because`` of a queue). Each
  reason is a fact the client states (a flag, a number, a server it lists), never a guess from a
  speed of zero, and is added only where the client says it.

The client's own word stays beside ``standing`` (``state``): the shared word is for reading across
clients, the client's own for reading one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Literal

type Standing = Literal[
    "downloading",
    "seeding",
    "queued",
    "waiting",
    "stalled",
    "paused",
    "checking",
    "repairing",
    "unpacking",
    "moving",
    "failed",
]

# What each word says, for a field's description and a tool's.
STANDING_MEANS: Final[Mapping[str, str]] = {
    "downloading": "the client is downloading it, and its speed says whether data is coming in",
    "seeding": "downloaded, and being shared (a torrent) or ready to share",
    "queued": "waiting its turn behind the client's own limit or another download",
    "waiting": "not started: fetching a file, waiting for a delay, or making room",
    "stalled": "wanted, and no data is coming in, by the client's own flag or state "
    "(a client that gives none for a download never says it)",
    "paused": "stopped on purpose, and not moving until it is resumed",
    "checking": "its files are being checked",
    "repairing": "damaged parts are being repaired",
    "unpacking": "its archives are being unpacked",
    "moving": "its files are being moved to their folder",
    "failed": "the client reports an error for it",
}

type Why = Literal[
    "paused",
    "paused_for_a_time",
    "quota_used_up",
    "no_news_server_on",
    "news_servers_blocked",
    "no_space_left",
    "speed_limit_near_zero",
]

WHY_MEANS: Final[Mapping[str, str]] = {
    "paused": "the client is paused (by a person, or the client does not say by what)",
    "paused_for_a_time": "paused with a timer: it resumes by itself (see the resume field)",
    "quota_used_up": "the client's download quota is used up",
    "no_news_server_on": "no news server is switched on, so there is nowhere to download from",
    "news_servers_blocked": "news servers are switched on, and the client has blocked every one "
    "of them after failures, until a timer ends: check the account and the login at the news "
    "provider",
    "no_space_left": "the download folder's disk has no free space",
    "speed_limit_near_zero": "a speed limit under 10 KiB/s is set",
}

# A limit under this many bytes per second is a limit that holds a download to a trickle.
NEAR_ZERO: Final = 10 * 1024


def means(words: Mapping[str, str]) -> str:
    """A description of a closed list: each word and what it says."""
    return "; ".join(f"{word} ({meaning})" for word, meaning in words.items())


STANDING_DESCRIPTION: Final = (
    "Where this download stands, in words shared by every download client: " + means(STANDING_MEANS)
)
WHY_DESCRIPTION: Final = (
    "Why the whole queue does not move, in words shared by every download client, each a fact "
    "the client states; empty where it states none (it does not mean the queue moves), and "
    "always empty for a queue with no job in it: " + means(WHY_MEANS)
)
UNCHECKED_DESCRIPTION: Final = (
    "Reasons that could not be checked because a further read of the client failed: they are not "
    "known, which is not the same as not being so. Empty when every read answered. Words as in "
    "not_moving_because"
)


def from_state(state: object, table: Mapping[str, Standing]) -> Standing | None:
    """The shared word for a client's own state word (any case), or None where the table does not
    have it."""
    if not isinstance(state, str):
        return None
    return table.get(state.strip().casefold())


def sentence(reasons: list[Why], unchecked: list[Why] | None = None) -> str | None:
    """The reasons as one line for a tool's text, and the ones not known, or None for neither."""
    lines = []
    if reasons:
        lines.append("Not moving: " + "; ".join(WHY_MEANS[r] for r in reasons))
    if unchecked:
        lines.append("Not known (a read failed): " + "; ".join(WHY_MEANS[r] for r in unchecked))
    return "\n".join(lines) or None
