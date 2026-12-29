"""Which container MCParr itself runs in, so that a restart of it can be refused.

The answer fails closed: where MCParr runs in a container and its full id cannot be told,
:attr:`OwnContainer.unknown` is true and a restart action refuses every container.

Where the id comes from (moby ``docker-v29.10.2``, Apache-2.0):

- ``/proc/self/mountinfo``: Docker bind mounts ``/etc/hostname``, ``/etc/hosts`` and
  ``/etc/resolv.conf`` from the container's own directory, ``.../containers/<id>/``
  (``daemon/container/container_unix.go``). Under ``network_mode: container:x`` these are the
  other container's files, so the id is that of the container whose network is used; the restart
  action therefore also refuses a container that uses the network of an id found here. Host
  networking keeps the container's own id.
- ``/proc/self/cgroup``: ``/docker/<id>``, or ``docker-<id>.scope`` with systemd. With a private
  cgroup namespace, the default with cgroup v2, it holds no id.
- the hostname: the first 12 digits of the id unless it was set, and the host's name with host
  networking. It can be set to anything, so it only ever adds a refusal.

``/.dockerenv`` (``/run/.containerenv`` with Podman) and the cgroup names say that this is a
container at all.
"""

from __future__ import annotations

import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Final

_FILES: Final = frozenset({"/etc/hostname", "/etc/hosts", "/etc/resolv.conf"})
_MOUNTED_FROM: Final = re.compile(r"containers/([0-9a-f]{64})/")
_CGROUP_ID: Final = re.compile(r"(?:/docker/|docker-|:docker:|libpod-)([0-9a-f]{64})")
_CGROUP_MARK: Final = re.compile(r"/docker[/-]|:docker:|kubepods|containerd|libpod")
_HOSTNAME_ID: Final = re.compile(r"[0-9a-f]{12}|[0-9a-f]{64}")
_MARKERS: Final = (Path("/.dockerenv"), Path("/run/.containerenv"))
_MAX_READ: Final = 1024 * 1024


@dataclass(frozen=True)
class OwnContainer:
    """``ids`` are full ids that may be MCParr's own (or, under a shared network, that of the
    container whose network it uses). ``prefix`` is the hostname where it looks like an id."""

    inside: bool
    ids: frozenset[str] = frozenset()
    prefix: str | None = None

    @property
    def unknown(self) -> bool:
        return self.inside and not self.ids

    def may_be(self, container_id: str) -> bool:
        """Whether the container of this full id may be MCParr's own."""
        return container_id in self.ids or (
            self.inside and self.prefix is not None and container_id.startswith(self.prefix)
        )


def own_container(*, mountinfo: str, cgroup: str, hostname: str, marked: bool) -> OwnContainer:
    """What these say: the text of ``/proc/self/mountinfo`` and ``/proc/self/cgroup`` (empty where
    one cannot be read), the hostname, and whether a container's marker file is there."""
    ids: set[str] = set()
    mounted = False
    for line in mountinfo.splitlines():
        # id, parent, device, the path within its file system, the mount point, ...
        fields = line.split()
        if len(fields) < 5 or fields[4] not in _FILES:
            continue
        found = _MOUNTED_FROM.search(fields[3])
        if found is not None:
            ids.add(found.group(1))
            mounted = True
    ids.update(_CGROUP_ID.findall(cgroup))
    inside = marked or mounted or _CGROUP_MARK.search(cgroup) is not None
    prefix = hostname if _HOSTNAME_ID.fullmatch(hostname) else None
    return OwnContainer(inside, frozenset(ids), prefix)


def _text(path: str) -> str:
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as handle:
            return handle.read(_MAX_READ)
    except OSError:
        return ""


def read_own_container() -> OwnContainer:
    """This process's own, read from the machine's files."""
    return own_container(
        mountinfo=_text("/proc/self/mountinfo"),
        cgroup=_text("/proc/self/cgroup"),
        hostname=socket.gethostname(),
        marked=any(marker.exists() for marker in _MARKERS),
    )
