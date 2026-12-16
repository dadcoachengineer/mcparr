"""Service kinds. Each build step from 5 on adds its kinds to :data:`KINDS`."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.bazarr import BAZARR
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.sonarr import SONARR

KINDS: Final[Mapping[str, ServiceKind]] = MappingProxyType(
    {kind.name: kind for kind in (SONARR, RADARR, BAZARR, PROWLARR)}
)

__all__ = ["KINDS", "Probe", "ServiceKind", "clean_version"]
