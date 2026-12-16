"""Service kinds. Each build step from 5 on adds its kinds to :data:`KINDS`."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from mcparr.kinds.base import Probe, ServiceKind, clean_version

KINDS: Final[Mapping[str, ServiceKind]] = MappingProxyType({})

__all__ = ["KINDS", "Probe", "ServiceKind", "clean_version"]
