"""Service kinds. Each build step from 5 on adds its kinds to :data:`KINDS`."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from mcparr.kinds.autobrr import AUTOBRR
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.bazarr import BAZARR
from mcparr.kinds.calibreweb import CALIBREWEB
from mcparr.kinds.deluge import DELUGE
from mcparr.kinds.docker import DOCKER
from mcparr.kinds.emby import EMBY
from mcparr.kinds.flaresolverr import FLARESOLVERR
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.kometa import KOMETA
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.maintainerr import MAINTAINERR
from mcparr.kinds.mousehole import MOUSEHOLE
from mcparr.kinds.npm import NPM
from mcparr.kinds.nzbget import NZBGET
from mcparr.kinds.openaudible import OPENAUDIBLE
from mcparr.kinds.plex import PLEX
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.qbitmanage import QBITMANAGE
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.readmeabook import READMEABOOK
from mcparr.kinds.recyclarr import RECYCLARR
from mcparr.kinds.sabnzbd import SABNZBD
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.shelfmark import SHELFMARK
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.tautulli import TAUTULLI
from mcparr.kinds.tdarr import TDARR
from mcparr.kinds.threadfin import THREADFIN
from mcparr.kinds.tracearr import TRACEARR
from mcparr.kinds.transmission import TRANSMISSION

KINDS: Final[Mapping[str, ServiceKind]] = MappingProxyType(
    {
        kind.name: kind
        for kind in (
            SONARR,
            RADARR,
            LIDARR,
            BAZARR,
            PROWLARR,
            AUTOBRR,
            FLARESOLVERR,
            MOUSEHOLE,
            QBITTORRENT,
            DELUGE,
            QBITMANAGE,
            KOMETA,
            RECYCLARR,
            PLEX,
            JELLYFIN,
            EMBY,
            TAUTULLI,
            MAINTAINERR,
            SEERR,
            TDARR,
            READMEABOOK,
            SHELFMARK,
            CALIBREWEB,
            OPENAUDIBLE,
            DOCKER,
            KUMA,
            THREADFIN,
            NPM,
            NZBGET,
            TRANSMISSION,
            TRACEARR,
            SABNZBD,
        )
    }
)

__all__ = ["KINDS", "Probe", "ServiceKind", "clean_version"]
