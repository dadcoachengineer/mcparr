"""Emby (issue #395): the same eight read-only tools as Jellyfin, through the module they share
(``mediabrowser.py``).

Emby's source is closed, so this was written from what Emby publishes: the REST reference
(dev.emby.media) and its OpenAPI description, whose version is 4.1.1.0, and from what arr-mcp (MIT)
reports of Emby 4.8 to 4.10 on running servers. Where those leave a question open it is listed in
``docs/services.md`` and nothing is claimed for it.

How Emby differs, as published: its paths are under ``/emby`` (the reference's examples all use
it), its query names start with a capital (``StartIndex``, ``IncludeItemTypes``), the key goes in
``X-Emby-Token``, an item's id is a whole number, and the activity log names a user with Emby's
internal number, not with the user's id, so a user is read by that number (``GET /Users/{n}``).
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

KIND: Final = "emby"

# What the instance form shows under the URL: MCParr adds the /emby path Emby documents itself.
URL_NOTE: Final = (
    "Give Emby's address and port, such as http://emby.example:8096, without /emby: MCParr adds "
    "that path to each request"
)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-Emby-Token": credentials["api_key"], "Accept": "application/json"}


DIALECT: Final = mb.Dialect(
    kind=KIND,
    label="Emby",
    prefix="/emby",
    pascal=True,
    libraries_path="/Library/VirtualFolders/Query",
    users_path=None,
    user_path="/Users/{user:int}",
    players_path="/Users/Query",
    played_path="/Users/{user}/Items",
    item_id=re.compile(r"[0-9]{1,12}"),
    item_id_text="digits, as the other Emby tools give an id",
    guid_ids=False,
    item_fields="ProviderIds,MediaSources,DateCreated,ProductionYear",
    item_extras="ProductionYear",
    activity_fixed={},
    stop_types={
        "playback.stop": None,
        "VideoPlaybackStopped": "video",
        "AudioPlaybackStopped": "audio",
    },
    headers=headers,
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
        "history": "Emby's log names a user by an internal number: MCParr reads each one by "
        "that number, and a user Emby no longer has shows no name.",
    },
)


async def find_titles(
    context: ToolContext, instance: str, wanted: str, limit: int
) -> tuple[list[mb.FoundItem], bool]:
    """Movies, shows and albums whose title holds ``wanted``, for ``stack_find``."""
    return await mb.find_titles(DIALECT, context, instance, wanted, limit)


EMBY: Final = ServiceKind(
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
