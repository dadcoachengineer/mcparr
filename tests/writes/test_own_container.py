"""Which container MCParr runs in, from hand-made file contents."""

from __future__ import annotations

from pathlib import Path

import pytest

from mcparr.writes import own_container as module
from mcparr.writes.own_container import OwnContainer, own_container

ME = "a1" * 32
OTHER = "b2" * 32


def mounts(ident: str, root: str = "/var/lib/docker") -> str:
    """The lines a Docker container has for the three files Docker mounts into it."""
    return "".join(
        f"61{n} 600 8:1 {root}/containers/{ident}/{name} /etc/{name} rw,relatime - ext4 "
        "/dev/sda1 rw\n"
        for n, name in enumerate(("resolv.conf", "hostname", "hosts"))
    )


HOST_MOUNTS = "22 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n30 22 0:5 / /dev rw - devtmpfs d rw\n"


def read(
    mountinfo: str = "", cgroup: str = "", hostname: str = "box", marked: bool = False
) -> OwnContainer:
    return own_container(mountinfo=mountinfo, cgroup=cgroup, hostname=hostname, marked=marked)


def test_a_machine_that_is_no_container() -> None:
    own = read(HOST_MOUNTS, "0::/init.scope\n")
    assert (own.inside, own.unknown, own.ids) == (False, False, frozenset())
    assert not own.may_be(ME)


def test_a_host_name_of_hex_digits_alone_refuses_nothing_outside_a_container() -> None:
    assert not read(hostname=ME[:12]).may_be(ME)


@pytest.mark.parametrize(
    "root", ["/var/lib/docker", "", "/mnt/data/docker", "/home/u/.local/share/docker"]
)
def test_the_id_from_the_mounted_files(root: str) -> None:
    own = read(mounts(ME, root), marked=True)
    assert own.inside
    assert own.ids == {ME}
    assert own.may_be(ME)
    assert not own.may_be(OTHER)


def test_the_mounted_files_alone_say_it_is_a_container() -> None:
    assert read(mounts(ME)).inside


def test_podmans_mounted_files() -> None:
    line = (
        f"1 2 0:1 /containers/storage/overlay-containers/{ME}/userdata/hosts /etc/hosts rw - "
        "tmpfs tmpfs rw\n"
    )
    assert read(line, marked=True).ids == {ME}


def test_an_id_elsewhere_in_the_mounts_is_not_the_own_one() -> None:
    """A folder of another container mounted somewhere, and an overlay's own directory."""
    line = f"1 2 8:1 /var/lib/docker/containers/{OTHER}/x /logs/x rw - ext4 /dev/sda1 rw\n"
    own = read(line, marked=True)
    assert own.ids == frozenset()
    assert own.unknown


@pytest.mark.parametrize(
    "cgroup",
    [
        f"12:pids:/docker/{ME}\n",
        f"0::/system.slice/docker-{ME}.scope\n",
        f"0::/user.slice:docker:{ME}\n",
    ],
)
def test_the_id_from_the_cgroup(cgroup: str) -> None:
    own = read(cgroup=cgroup)
    assert own.inside
    assert own.ids == {ME}


@pytest.mark.parametrize(
    ("cgroup", "marked"),
    [
        ("0::/\n", True),
        ("", True),
        ("0::/kubepods/burstable/pod1/x\n", False),
        ("11:memory:/docker/\n", False),
    ],
)
def test_a_container_whose_id_cannot_be_told_is_unknown(cgroup: str, marked: bool) -> None:
    """A private cgroup namespace shows no id, and the hostname alone is not enough."""
    own = read(HOST_MOUNTS, cgroup, hostname=ME[:12], marked=marked)
    assert own.unknown


def test_the_host_name_only_adds_a_refusal() -> None:
    own = read(mounts(OTHER), hostname=ME[:12], marked=True)
    assert own.may_be(OTHER)
    assert own.may_be(ME)
    assert not read(mounts(OTHER), hostname="mcparr", marked=True).may_be(ME)


def test_reading_the_files_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Where /proc cannot be read, the marker still says it is a container."""
    monkeypatch.setattr(module, "_text", lambda path: "")
    monkeypatch.setattr(module, "_MARKERS", (Path(__file__),))
    assert module.read_own_container().unknown
    monkeypatch.setattr(module, "_MARKERS", ())
    assert not module.read_own_container().inside


@pytest.mark.parametrize("marker", ["/.dockerenv", "/run/.containerenv"])
def test_each_engines_marker_says_it_is_a_container(
    monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    monkeypatch.setattr(module, "_text", lambda path: "")
    monkeypatch.setattr(Path, "exists", lambda path: path.as_posix() == marker)
    assert module.read_own_container().unknown


def test_a_file_that_is_not_there_reads_as_empty(tmp_path: object) -> None:
    assert module._text("/no/such/file/at/all") == ""
