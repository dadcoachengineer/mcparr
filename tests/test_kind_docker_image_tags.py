"""An image's tag of four numbers is a version, not an address (#410).

The tag is what stands after the last ``:`` of the image field's reference and after its last
``/``. Everything else in the field, and every other field, is masked as before.
"""

from __future__ import annotations

from typing import Any

import pytest
from kind_harness import call
from test_kind_docker import DIGEST, LIST, inspection, summary

from mcparr.kinds import common
from mcparr.kinds import docker as dk
from mcparr.kinds.docker import DOCKER
from mcparr.masking_policy import MaskPolicy, ValueKind
from mcparr.safety import markers
from mcparr.safety import shown as shown_module
from mcparr.safety.redact import HeldSecrets, holding

pytestmark = pytest.mark.anyio

FENCE = "<<untrusted:docker.container.image>>"
CLOSE = "<</>>"


async def listed(image: str) -> str | None:
    output, _ = await call(
        DOCKER, "docker_containers", {LIST: [summary("web", "running", Image=image)]}
    )
    assert isinstance(output, dk.Containers)
    return output.containers[0].image


async def detailed(image: str) -> str | None:
    found = inspection()
    found["Config"]["Image"] = image
    output, _ = await call(
        DOCKER, "docker_container", {"/containers/web/json": found}, {"container": "web"}
    )
    assert isinstance(output, dk.Detail)
    return output.image


SHOWN = [
    "emby/embyserver:4.10.3.0",
    "emby/embyserver:v4.10.3.0",
    "lscr.io/linuxserver/emby:4.10.3.0-ls12",
    "registry.example.org:5000/team/app:4.10.3.0",
    "app:4.0.9.2244",
    "app:1.2.3.4",
    "app:latest",
    "app:lts-alpine",
    "app:1.2.3",
    "app:1.2.3.4.5",
    "app:v7.11.2.1-r0",
    "app",
]


@pytest.mark.parametrize("image", SHOWN)
async def test_the_tag_of_an_image_is_shown_in_both_tools(image: str) -> None:
    assert await listed(image) == f"{FENCE}{image}{CLOSE}"
    assert await detailed(image) == f"{FENCE}{image}{CLOSE}"


HIDDEN = [
    # A registry named by its address stays hidden, also with a four-part tag behind it.
    ("192.0.2.10:5000/app:1.2", "[REDACTED-IP]:5000/app:1.2"),
    ("192.0.2.10:5000/app:4.10.3.0", "[REDACTED-IP]:5000/app:4.10.3.0"),
    ("192.0.2.10/team/app:4.10.3.0", "[REDACTED-IP]/team/app:4.10.3.0"),
    ("[2001:db8::1]:5000/app:1.2", "[[REDACTED-IP]]:5000/app:1.2"),
    ("[2001:db8::1]:5000/app:4.10.3.0", "[[REDACTED-IP]]:5000/app:4.10.3.0"),
    # An image named only by an address, with or without a port: the port reads as a tag.
    ("192.0.2.10", "[REDACTED-IP]"),
    ("192.0.2.10:5000", "[REDACTED-IP]:5000"),
    ("[2001:db8::1]", "[[REDACTED-IP]]"),
    ("2001:db8::1", "[REDACTED-IP]"),
    # Not a reference with a tag at its end: nothing is kept.
    ("[2001:db8::1]:4.10.3.0", "[[REDACTED-IP]]:[REDACTED-IP]"),
    ("app:4.10.3.0:5.6.7.8", "app:[REDACTED-IP]:[REDACTED-IP]"),
    ("app:4.10.3.0 192.0.2.10", "app:[REDACTED-IP] [REDACTED-IP]"),
    ("app:4~10~3~0", "app:4~10~3~0"),
    ("x/:192.0.2.10", "x/:[REDACTED-IP]"),
    ("a/1:2:3:4:5:6:192.0.2.10", "a/[REDACTED-IP]"),
    # An address in the name part, beside a tag that is a version.
    ("192.0.2.10/app:4.10.3.0", "[REDACTED-IP]/app:4.10.3.0"),
    ("host-198.51.100.7/app:4.10.3.0", "host-[REDACTED-IP]/app:4.10.3.0"),
]


@pytest.mark.parametrize(("image", "expected"), HIDDEN)
async def test_an_address_in_the_name_stays_hidden(image: str, expected: str) -> None:
    assert await listed(image) == f"{FENCE}{expected}{CLOSE}"
    assert await detailed(image) == f"{FENCE}{expected}{CLOSE}"


async def test_an_address_passed_off_as_a_tag_is_a_tag() -> None:
    # Docker's tag grammar allows ``192.0.2.10``, and four numbers are the shape of a version too:
    # nothing in the text tells one from the other, and MCParr holds no address. It is shown.
    assert await listed("x:192.0.2.10") == f"{FENCE}x:192.0.2.10{CLOSE}"


async def test_a_digest_leaves_the_tag_and_the_digest_both_whole() -> None:
    output, _ = await call(
        DOCKER,
        "docker_containers",
        {LIST: [summary("web", "running", Image=f"emby/embyserver:4.10.3.0@{DIGEST}")]},
    )
    assert isinstance(output, dk.Containers)
    assert output.containers[0].image == f"{FENCE}emby/embyserver:4.10.3.0{CLOSE}"
    assert output.containers[0].image_digest == DIGEST


@pytest.mark.parametrize(
    "held",
    ["4.10.3.0", "10.3", "3.0", "emby/embyserver:4.10", "Zq7-fake-password-0000"],
)
async def test_a_held_value_in_a_tag_stays_hidden(held: str) -> None:
    image = "emby/embyserver:4.10.3.0" if "Zq7" not in held else f"emby/embyserver:{held}"
    with holding(HeldSecrets([held])):
        shown = await listed(image)
        in_detail = await detailed(image)
    for answer in (shown, in_detail):
        assert answer is not None
        assert held not in answer
        assert "[REDACTED" in answer


async def test_a_held_value_beside_a_version_is_hidden_and_the_version_stays() -> None:
    with holding(HeldSecrets(["fakeuser-0000"])):
        shown = await listed("fakeuser-0000/app:4.10.3.0")
    assert shown == f"{FENCE}[REDACTED]/app:4.10.3.0{CLOSE}"


async def test_an_address_in_another_field_stays_hidden() -> None:
    output, _ = await call(
        DOCKER,
        "docker_containers",
        {LIST: [summary("web", "running", Image="app:4.10.3.0", Status="Up 4.10.3.0 192.0.2.50")]},
    )
    assert isinstance(output, dk.Containers)
    [web] = output.containers
    assert web.image == f"{FENCE}app:4.10.3.0{CLOSE}"
    assert web.status is not None
    assert "4.10.3.0" not in web.status
    assert "192.0.2.50" not in web.status


@pytest.mark.parametrize(
    ("reference", "kept"),
    [
        ("app:4.10.3.0", [(4, 12)]),
        ("app:v4.10.3.0-ls1", [(5, 13)]),
        ("app:latest", []),
        ("app:1.2.3", []),
        ("a/b:1.2.3.4:5", []),
        ("2001:db8::1", []),
        ("[2001:db8::1]:5000/app", []),
        ("host:5000/app", []),
        ("host:5000/app:1.2.3.4", [(14, 21)]),
        ("app:" + "1" * 200, []),
        ("app:1.2.3.4.5", []),
        ("app:1.2.3.4_1.2.3.4", [(4, 11), (12, 19)]),
        # Not references: no name before the tag, or another ":" in the path part (#456 review).
        ("x/:192.0.2.10", []),
        ("a/1:2:3:4:5:6:192.0.2.10", []),
        ("a::1.2.3.4", []),
        (":1.2.3.4", []),
        ("reg:5000/a/b:1.2.3.4", [(13, 20)]),
    ],
)
def test_where_a_tag_holds_four_numbers(reference: str, kept: list[tuple[int, int]]) -> None:
    assert dk._tag_versions(reference) == kept


def test_text_keeping_falls_back_to_text_where_a_run_is_not_digits_and_dots() -> None:
    value = "app:4.10.3.x"
    assert common.text_keeping("docker", "container.image", value, [(4, 12)]) == common.text(
        "docker", "container.image", value
    )


def test_text_keeping_does_not_keep_a_run_a_found_value_touches() -> None:
    value = "app:4.10.3.0"
    with holding(HeldSecrets(["10.3"])):
        kept: Any = common.text_keeping("docker", "container.image", value, [(4, 12)])
        assert kept == common.text("docker", "container.image", value)
    assert "10.3" not in kept


def test_text_keeping_keeps_nothing_where_the_value_holds_its_own_stand_in() -> None:
    value = "app~4.10.3.0:4.10.3.0"
    kept = common.text_keeping("docker", "container.image", value, [(4, 12)])
    assert kept == common.text("docker", "container.image", value)
    assert "4.10.3.0" not in str(kept).replace("[REDACTED-IP]", "")


@pytest.mark.parametrize("held", ["10.3", "app:4", "0"])
def test_text_keeping_gives_a_value_found_across_a_kept_run_no_chance_to_show(held: str) -> None:
    value = "app:4.10.3.0"
    with holding(HeldSecrets([held])):
        kept = str(common.text_keeping("docker", "container.image", value, [(4, 12)]))
        plain = common.text("docker", "container.image", value)
    assert kept == plain
    assert "[REDACTED]" in kept


def test_text_keeping_keeps_nothing_where_a_run_holds_more_than_digits_and_dots() -> None:
    value = "app:4.10.3.0"
    kept = common.text_keeping("docker", "container.image", value, [(0, 12)])
    assert kept == common.text("docker", "container.image", value)


def test_text_keeping_keeps_nothing_in_a_text_with_a_character_a_fence_changes() -> None:
    value = "app:4.10.3.0-\u00e9"
    kept = common.text_keeping("docker", "container.image", value, [(4, 12)])
    assert kept == common.text("docker", "container.image", value)
    assert "4.10.3.0" not in str(kept)


def test_text_keeping_gives_a_declared_value_in_a_kept_run_no_chance_to_show() -> None:
    policy = MaskPolicy({"docker": frozenset()}, {"docker": frozenset(ValueKind)})
    value = "app:4.10.3.0"
    with shown_module.calling(policy, "docker"):
        shown_module.declare(ValueKind.DISPLAY_NAME, ["10.3"])
        kept = common.text_keeping("docker", "container.image", value, [(4, 12)])
        plain = common.text("docker", "container.image", value)
    assert kept == plain
    assert "10.3" not in str(kept)
    assert "[REDACTED" in str(kept)


def test_text_keeping_keeps_nothing_where_runs_overlap() -> None:
    value = "app:4.10.3.0"
    kept = common.text_keeping("docker", "container.image", value, [(4, 8), (6, 12)])
    assert kept == common.text("docker", "container.image", value)


def test_text_keeping_keeps_nothing_where_the_cut_takes_a_kept_run() -> None:
    value = "registry.example.org/team/app:4.10.3.0"
    for limit in range(1, len(value)):
        kept = common.text_keeping("docker", "container.image", value, [(30, 38)], max_length=limit)
        assert kept == common.text("docker", "container.image", value, max_length=limit), limit
        assert "~" not in str(kept)


def test_text_keeping_keeps_nothing_where_a_value_is_found_only_over_the_stand_in() -> None:
    value = "app:4.10.3.0"
    with holding(HeldSecrets(["4~10~3~0"])):
        kept = common.text_keeping("docker", "container.image", value, [(4, 12)])
        plain = common.text("docker", "container.image", value)
    assert kept == plain
    assert "~" not in str(kept)


ADDRESSES = [
    ("192.0.2.10:5000/app:4.10.3.0", "192.0.2.10:5000/app:4.10.3.0"),
    ("[2001:db8::1]:5000/app:4.10.3.0", "[2001:db8::1]:5000/app:4.10.3.0"),
    ("192.0.2.10/app:1.2", "192.0.2.10/app:1.2"),
    ("emby/embyserver:4.10.3.0", "emby/embyserver:4.10.3.0"),
    ("x:192.0.2.10", "x:192.0.2.10"),
]


@pytest.mark.parametrize(("image", "expected"), ADDRESSES)
async def test_addresses_shown_by_the_setting_are_shown_beside_the_tag(
    image: str, expected: str
) -> None:
    policy = MaskPolicy({"docker": frozenset({ValueKind.ADDRESS})}, {"docker": DOCKER.values})
    with shown_module.calling(policy, "docker"):
        assert await listed(image) == f"{FENCE}{expected}{CLOSE}"
        assert await detailed(image) == f"{FENCE}{expected}{CLOSE}"


NUMBERED = [
    ("192.0.2.10:5000/app:4.10.3.0", "[REDACTED-IP-1]:5000/app:4.10.3.0"),
    ("[2001:db8::1]:5000/app:4.10.3.0", "[[REDACTED-IP-1]]:5000/app:4.10.3.0"),
    (
        "192.0.2.10/198.51.100.7/192.0.2.10:1.2.3.4",
        "[REDACTED-IP-1]/[REDACTED-IP-2]/[REDACTED-IP-1]:1.2.3.4",
    ),
    ("host-192.0.2.10/app:4.10.3.0", "host-[REDACTED-IP-1]/app:4.10.3.0"),
    ("emby/embyserver:4.10.3.0", "emby/embyserver:4.10.3.0"),
]


@pytest.mark.parametrize(("image", "expected"), NUMBERED)
def test_a_numbered_marker_beside_the_tag_is_numbered_and_the_tag_is_not(
    image: str, expected: str
) -> None:
    with markers.numbering(markers.Table()) as call:
        made = dk._reference(image)
        assert made is not None
        done = markers.Finisher(call).rewrite(made)
    assert done == f"{FENCE}{expected}{CLOSE}"
