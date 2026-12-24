"""Docker's size rules, each held by a test of its own before the kind moves to the shared masker
(#333): the cut of an image, a name, a compose label, a network and a mount, how many networks and
mounts an answer lists, and a line split in frames that the cut at 8 KiB splits again.

A test here fails when its rule is taken out, which the tests that existed did not (the move must
keep each rule, and a rule nothing held could be lost without a failure)."""

from __future__ import annotations

import re
import struct
from typing import Any

from mcparr.kinds import docker as dk
from mcparr.safety.redact import HeldSecrets, holding

FENCED = re.compile(r"\A<<untrusted:[a-z0-9_.]+>>(.*)<</>>\Z", re.DOTALL)
CUT = "…[truncated]"


def shown(fenced: str | None) -> str:
    """The text of a fenced field, without its fence."""
    assert fenced is not None
    found = FENCED.match(fenced)
    assert found is not None, fenced
    return found.group(1)


def cut_to(fenced: str | None, length: int) -> bool:
    """Whether a field of ``"x"`` characters was cut to ``length`` of them, and said so."""
    return shown(fenced) == "x" * length + CUT


def frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


def test_an_image_is_cut_at_two_hundred_characters_in_a_list_and_in_detail() -> None:
    long = "x" * 500
    assert cut_to(dk._image(long)[0], 200)
    assert cut_to(dk._image(f"{long}@sha256:{'0' * 64}")[0], 200)
    assert cut_to(dk._summary({"Image": long}).image, 200)
    assert cut_to(dk._detail("main", {"Config": {"Image": long}}).image, 200)


def test_an_image_of_two_hundred_characters_is_not_cut() -> None:
    assert shown(dk._image("x" * 200)[0]) == "x" * 200


def test_a_name_and_a_compose_label_are_cut_at_one_hundred_and_twenty_eight_characters() -> None:
    long = "x" * 300
    assert cut_to(dk._name(f"/{long}"), 128)
    project, service = dk._compose({dk.COMPOSE_PROJECT: long, dk.COMPOSE_SERVICE: long})
    assert cut_to(project, 128)
    assert cut_to(service, 128)
    assert cut_to(dk._summary({"Names": [f"/{long}"]}).name, 128)
    assert cut_to(dk._detail("main", {"Name": f"/{long}"}).name, 128)


def test_a_name_of_one_hundred_and_twenty_eight_characters_is_not_cut() -> None:
    assert shown(dk._name("/" + "x" * 128)) == "x" * 128


def test_a_network_name_is_cut_at_one_hundred_and_twenty_eight_characters() -> None:
    found: dict[str, Any] = {"NetworkSettings": {"Networks": {"x" * 300: {}}}}
    [network] = dk._detail("main", found).networks
    assert cut_to(network, 128)


def test_a_detail_lists_twenty_networks_in_name_order() -> None:
    names = [f"net{n:03d}" for n in range(60)]
    found: dict[str, Any] = {"NetworkSettings": {"Networks": {n: {} for n in reversed(names)}}}
    listed = dk._detail("main", found).networks
    assert [shown(n) for n in listed] == names[:20]


def test_a_mount_destination_is_cut_at_two_hundred_characters() -> None:
    [mount] = dk._detail("main", {"Mounts": [{"Destination": "/" + "x" * 400}]}).mounts
    assert shown(mount.destination) == "/" + "x" * 199 + CUT


def test_a_detail_lists_fifty_mounts_in_the_order_docker_gave() -> None:
    found = {"Mounts": [{"Destination": f"/mnt/{n:03d}"} for n in range(80)]}
    listed = dk._detail("main", found).mounts
    assert [shown(m.destination) for m in listed] == [f"/mnt/{n:03d}" for n in range(50)]


# A line Docker split into two frames: the first is as long as the kept part of a line, and ends in
# the start of a held value, which the second frame finishes. A long hex run before it shrinks to
# one marker once redacted, which brings the cut, 8 KiB in, inside what is shown.
VALUE = "Zq7-fake-password-0000"
STAMP = b"2026-12-16T10:00:00Z "
# A line before, so that the line under test is not the first of its stream.
OLDER = b"2026-12-16T09:59:59Z an older line\n"


SAID = b' login failed for user "'


def split_in_the_value(room: int) -> bytes:
    run = b"0123456789abcdef" * room
    first = STAMP + run[: room - len(STAMP) - len(SAID) - 5] + SAID + VALUE.encode()[:5]
    assert len(first) == room
    return frame(1, OLDER + first) + frame(1, VALUE.encode()[5:] + b" and the rest\n")


def test_a_held_value_that_starts_in_the_last_bytes_of_a_split_line_is_not_shown() -> None:
    content = split_in_the_value(dk.MAX_LINE_BYTES)
    with holding(HeldSecrets([VALUE])):
        line = dk.parse_logs(content, False, 10)[-1]
    assert str(line.text).endswith("failed for user <</>>")
    assert VALUE[:5] not in str(line.text)


def test_a_longer_held_value_split_by_the_cut_leaves_no_part_of_it() -> None:
    # A value of any length, split by the cut at 8 KiB, leaves no part of it.
    longer = "Zq7-fake-password-0000-and-a-much-longer-held-secret-value"
    run = b"0123456789abcdef" * dk.MAX_LINE_BYTES
    room = dk.MAX_LINE_BYTES - len(STAMP) - len(SAID) - 12
    first = STAMP + run[:room] + SAID + longer.encode()[:12]
    content = frame(1, OLDER + first) + frame(1, longer.encode()[12:] + b"\n")
    with holding(HeldSecrets([VALUE, longer])):
        line = dk.parse_logs(content, False, 10)[-1]
    assert str(line.text).endswith("failed for user <</>>")
    assert longer[:12] not in str(line.text)
