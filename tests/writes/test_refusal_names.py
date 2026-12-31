"""A refusal that lists allowed names leaves out, and only counts, each name it cannot show whole:
one that holds a value MCParr stores, or that the masker would hide some of (#689)."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from mcparr.safety.redact import HeldSecrets, holding
from mcparr.writes.actions.docker import RESTART_CONTAINER
from mcparr.writes.preview import refusal_words
from mcparr.writes.spec import PlanRefused
from writes import preview_rig
from writes.preview_rig import Rig, said
from writes.test_action_docker import INSTANCE, FakeDocker
from writes.test_action_qbittorrent import (
    CREDENTIALS,
    SET_NAME,
    TAGS_NAME,
    FakeQbit,
    QbitRig,
    category,
    category_call,
    tags_call,
)
from writes.test_docker_restart_server import ARGUMENTS, DOCKER, TOOL, writes
from writes.test_docker_restart_server import fake as fake  # the made-up Docker

pytestmark = pytest.mark.anyio

USER = "quietfox"
HELD = HeldSecrets([USER, "fake-password-0000"], user_names=[USER])
ADDRESS = "192.0.2.77"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def words(*names: str) -> str:
    with holding(HELD):
        return refusal_words("sonarr", PlanRefused("code", "No.", names=names))


def fenced(name: str) -> str:
    return f"<<untrusted:sonarr.name>>{name}<</>>"


MANY = tuple(f"t{n:02}" for n in range(30))
FIRST = ", ".join(fenced(name) for name in MANY[:20])


@pytest.mark.parametrize(
    ("names", "said_"),
    [
        ((), "No."),
        (("kids", "keep"), f"No. Names: {fenced('kids')}, {fenced('keep')}."),
        (
            (f"{USER}-test", "kids"),
            f"No. Names: {fenced('kids')}, and 1 more that MCParr can't show.",
        ),
        (
            (f"{USER}-test", "kids", USER),
            f"No. Names: {fenced('kids')}, and 2 more that MCParr can't show.",
        ),
        ((f"{USER}-test",), "No. There is 1 name, and MCParr can't show it."),
        (
            (f"{USER}-test", f"{USER}-other"),
            "No. There are 2 names, and MCParr can't show any of them.",
        ),
        (MANY, f"No. Names: {FIRST}, and 10 more."),
        ((USER, *MANY), f"No. Names: {FIRST}, and 10 more, and 1 that MCParr can't show."),
        ((USER, *MANY[:20]), f"No. Names: {FIRST}, and 1 more that MCParr can't show."),
    ],
    ids=[
        "none",
        "all shown",
        "one out",
        "two out",
        "only one",
        "only two",
        "many",
        "many and out",
        "twenty and out",
    ],
)
def test_the_words(names: tuple[str, ...], said_: str) -> None:
    assert words(*names) == said_


@pytest.mark.parametrize(
    "name",
    [
        USER.upper(),
        f"a-{USER}",
        # Read as the guard reads an argument, so also encoded.
        base64.b64encode(f"{USER}".encode()).decode(),
        "-".join(f"%{ord(c):02x}" for c in USER).replace("-", ""),
        # Held by nobody, and the masker hides part of it.
        f"nas {ADDRESS}",
        ADDRESS,
        "films for user@example.com",
    ],
    ids=["upper case", "inside", "base64", "percent", "part an address", "an address", "email"],
)
def test_a_name_that_cannot_be_shown_is_only_counted(name: str) -> None:
    found = words("kids", name)
    assert found == f"No. Names: {fenced('kids')}, and 1 more that MCParr can't show."


def test_a_name_that_is_written_like_a_marker_is_shown() -> None:
    assert words("[REDACTED] cut") == f"No. Names: {fenced('[REDACTED] cut')}."


HIDDEN = "and 1 more that MCParr can't show."
USER_NAME = CREDENTIALS["username"]


async def test_qbittorrent_tags_and_categories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FakeQbit()
    app.categories[f"{USER_NAME}-films"] = category(app.version, f"{USER_NAME}-films")
    rig = QbitRig(tmp_path, monkeypatch, app, allowed=[f"{USER_NAME}-test", "example-tag"])
    async with rig.running() as c:
        tag = said(await c.call(tags_call(rig, "unlisted"), name=TAGS_NAME))
        missing = said(await c.call(category_call(rig, category="nothing"), name=SET_NAME))
    assert f"example-tag<</>>, {HIDDEN}" in tag
    assert "movies<</>>" in missing
    assert HIDDEN in missing
    for text in (tag, missing):
        # Neither the value nor a marker that says which name holds it, and what stands by it.
        for hidden in (USER_NAME, "[REDACTED", "-test", "-films"):
            assert hidden not in text
    assert app.writes == []
    # The Journal's rows never named them.
    for listed in ("example-tag", "can't show"):
        assert listed not in rig.recorded()


async def test_containers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeDocker
) -> None:
    client = {
        "kind": "qbittorrent",
        "name": "main",
        "url": "http://192.0.2.21:8080",
        "credential": {"username": {"env": "OTHER_KEY"}, "password": {"env": "SONARR_KEY"}},
    }
    lists: dict[str, Any] = {"restartable": ["radarr", f"{USER}-box"]}
    config = preview_rig.document(writes(**lists), [DOCKER, client])
    assert INSTANCE in config["writes"]["instances"]
    rig = Rig(tmp_path, monkeypatch, config=config, action=RESTART_CONTAINER, other_key=USER)
    async with rig.running() as c:
        text = said(await c.call(ARGUMENTS, name=TOOL))
    assert f"radarr<</>>, {HIDDEN}" in text
    for hidden in (USER, "-box", "[REDACTED"):
        assert hidden not in text
    assert fake.log == []
