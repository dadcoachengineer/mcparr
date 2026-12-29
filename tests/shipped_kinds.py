"""The real kinds that the shipped actions belong to.

Every server that may make changes checks the shipped list against its kinds, so a test that
makes a server of its own kinds adds these: the app's real schema and request list, which the
action is checked against, without its read tools, so the tools a test lists are its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from mcparr.kinds import KINDS
from mcparr.kinds.base import ServiceKind

SHIPPED_KINDS: Final[Mapping[str, ServiceKind]] = {
    name: ServiceKind(schema=KINDS[name].schema, request_list=KINDS[name].request_list, probe=None)
    for name in ("sonarr", "radarr", "lidarr", "qbittorrent", "docker", "seerr")
}
