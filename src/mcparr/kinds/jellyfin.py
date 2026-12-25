"""Jellyfin (issue #395): libraries, recently added, one item, collections, sessions, play
history and scheduled tasks, all read-only, through the module it shares with Emby
(``mediabrowser.py``, which holds what each read returns and never returns).

Read from Jellyfin's own source (GPL-2.0, facts only: paths, parameters and fields, nothing copied)
at v10.8.13, v10.10.7, v10.11.11 and v12.4, the versions people run, and from arr-mcp (MIT) for
what its authors report from live servers. The key goes in ``Authorization: MediaBrowser
Token="<key>"``, which every one of those four reads (``AuthorizationContext.cs``): the legacy
``X-Emby-Token`` header and the ``api_key`` query name are read only while
``EnableLegacyAuthorization`` is on, which Jellyfin 10.11 turns off, and a key in a URL is never
sent. A Jellyfin API key has no scope: it is an administrator for every call
(``CustomAuthenticationHandler.cs``), and MCParr's read-only rests on its request list, not on the
key.

Where the versions differ, what MCParr does:

- The activity log takes a ``type`` filter only from 12.0 (``ActivityLogController.cs``: 10.8.13,
  10.10.7 and 10.11.11 take ``startIndex``, ``limit``, ``minDate`` and ``hasUserId`` only, and
  Jellyfin ignores a query name it does not know). MCParr sends none and reads the entries'
  ``Type`` itself.
- A playback-stop entry carries the item's id from 10.9 (``PlaybackStopLogger.cs``), not in 10.8.13:
  there ``jellyfin_history`` names who and when, and no item.
- 12.x searches through any search plugin the operator installed (``SearchManager.cs``), and
  otherwise its own database, for ``searchTerm``; the older versions use the database.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from pydantic import BaseModel, ConfigDict

from mcparr.config import KindSchema
from mcparr.kinds import mediabrowser as mb
from mcparr.kinds.base import ServiceKind
from mcparr.masking_policy import ValueKind
from mcparr.outbound.rules import RequestList
from mcparr.tools.registry import ToolContext

KIND: Final = "jellyfin"


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {
        "Authorization": f'MediaBrowser Token="{credentials["api_key"]}"',
        "Accept": "application/json",
    }


DIALECT: Final = mb.Dialect(
    kind=KIND,
    label="Jellyfin",
    prefix="",
    pascal=False,
    libraries_path="/Library/VirtualFolders",
    users_path="/Users",
    players_path="/Users",
    item_id=re.compile(r"[0-9a-fA-F]{32}"),
    item_id_text="32 hexadecimal characters, as the other Jellyfin tools give an id",
    guid_ids=True,
    item_fields="ProviderIds,MediaSources,DateCreated",
    activity_fixed={"hasUserId": "true"},
    stop_types={"VideoPlaybackStopped": "video", "AudioPlaybackStopped": "audio"},
    headers=headers,
    log_days=30,
    keep_collection_members=True,
)

REQUESTS: Final = RequestList(kind=KIND, rules=mb.request_rules(DIALECT))


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"api_key"}),
    required_parts=frozenset({"api_key"}),
    options=NoOptions,
)

probe = mb.probe_for(DIALECT)
TOOLS: Final = mb.tools(
    DIALECT,
    extra={
        "history": "Jellyfin 10.8 does not write the item into the log, so there a play has "
        "no item.",
    },
)


async def find_titles(
    context: ToolContext, instance: str, wanted: str, limit: int
) -> tuple[list[mb.FoundItem], bool]:
    """Movies, shows and albums whose title holds ``wanted``, for ``stack_find``."""
    return await mb.find_titles(DIALECT, context, instance, wanted, limit)


JELLYFIN: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.DISPLAY_NAME,
            ValueKind.DEVICE_NAME,
        }
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("public", "info"),
    headers=headers,
    tools=TOOLS,
)
