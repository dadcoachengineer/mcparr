"""The actions MCParr ships: everything it can change in an app.

The one list the service builds its registry of actions from, and the list PRD rule R2 names: an
action that is not here cannot be offered or run. A test pins it by name. Nothing in the package
adds to it, and no setting or environment variable reaches it. Being listed switches nothing on:
the owner does that, and gives a token the level for it.
"""

from __future__ import annotations

from typing import Final

from mcparr.writes.actions.docker import RESTART_CONTAINER
from mcparr.writes.actions.qbittorrent import CHANGE_TAGS, SET_CATEGORY
from mcparr.writes.actions.seerr import DECLINE_REQUEST
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.spec import ActionSpec

ACTIONS: Final[tuple[ActionSpec, ...]] = (
    SET_MONITORED,
    SET_CATEGORY,
    CHANGE_TAGS,
    RESTART_CONTAINER,
    DECLINE_REQUEST,
)
