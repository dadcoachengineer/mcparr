"""The actions MCParr ships: everything it can change in an app.

The one list the service builds its registry of actions from, and the list PRD rule R2 names: an
action that is not here cannot be offered or run. A test pins it by name. Nothing in the package
adds to it, and no setting or environment variable reaches it. Being listed switches nothing on:
the owner does that, and gives a token the level for it.
"""

from __future__ import annotations

from typing import Final

from mcparr.writes.actions.docker import RESTART_CONTAINER
from mcparr.writes.actions.lidarr import (
    CHANGE_ARTIST_TAGS,
    CREATE_LIDARR_TAG,
    SEARCH_ALBUM,
    SET_ALBUMS_MONITORED,
    SET_ARTIST_PROFILE,
)
from mcparr.writes.actions.qbittorrent import CHANGE_TAGS, SET_CATEGORY
from mcparr.writes.actions.radarr import (
    CHANGE_MOVIE_TAGS,
    CREATE_RADARR_TAG,
    SEARCH_MOVIE,
    SET_MOVIE_MONITORED,
    SET_MOVIE_PROFILE,
)
from mcparr.writes.actions.seerr import DECLINE_REQUEST
from mcparr.writes.actions.seerr_approve import APPROVE_REQUEST
from mcparr.writes.actions.sonarr import (
    CHANGE_SERIES_TAGS,
    CREATE_SONARR_TAG,
    SEARCH_EPISODE,
    SET_EPISODES_MONITORED,
    SET_MONITORED,
    SET_SERIES_PROFILE,
)
from mcparr.writes.spec import ActionSpec

ACTIONS: Final[tuple[ActionSpec, ...]] = (
    SET_MONITORED,
    SET_CATEGORY,
    CHANGE_TAGS,
    RESTART_CONTAINER,
    DECLINE_REQUEST,
    SET_EPISODES_MONITORED,
    SET_SERIES_PROFILE,
    CHANGE_SERIES_TAGS,
    CREATE_SONARR_TAG,
    SET_MOVIE_MONITORED,
    SET_MOVIE_PROFILE,
    CHANGE_MOVIE_TAGS,
    CREATE_RADARR_TAG,
    SET_ALBUMS_MONITORED,
    SET_ARTIST_PROFILE,
    CHANGE_ARTIST_TAGS,
    CREATE_LIDARR_TAG,
    SEARCH_EPISODE,
    SEARCH_MOVIE,
    SEARCH_ALBUM,
    APPROVE_REQUEST,
)
