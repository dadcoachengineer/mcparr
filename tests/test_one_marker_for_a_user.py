"""One held user name has one marker over HTTP, in every app (#514): the number depends on the
value, not on whether a kind passes ``declared=`` to ``text()``."""

from __future__ import annotations

import importlib
import json
import pkgutil
from collections.abc import Iterator
from types import ModuleType

import pytest
import test_kind_emby as emby_tests
import test_kind_jellyfin as jellyfin_tests
import test_kind_tracearr as tracearr_tests
from kind_harness import call

import mcparr.kinds as kinds_package
from mcparr.kinds import common
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.tracearr import TRACEARR
from mcparr.safety import markers
from mcparr.safety.masker import Category, Declared, Literal
from mcparr.safety.redact import HeldSecrets, holding

pytestmark = pytest.mark.anyio

USER = "Example Viewer"
NUMBERED = "[REDACTED-USER-1]"
PLAIN = "[REDACTED]"


def kind_modules() -> Iterator[ModuleType]:
    """Every module of the kinds that reads an app's text with the shared ``text``: found, not
    listed."""
    for info in pkgutil.iter_modules(kinds_package.__path__):
        module = importlib.import_module(f"mcparr.kinds.{info.name}")
        if getattr(module, "text", None) is common.text:
            yield module


MODULES = sorted(kind_modules(), key=lambda m: m.__name__)
UNRELATED = Declared((Literal("unrelated-value", Category.TRACKER_NAME),))


def numbered(held: HeldSecrets, produce: str) -> str:
    """What a call that holds ``held`` gives for ``produce``, as the client reads it over HTTP."""
    with holding(held), markers.numbering(markers.Table()) as numbering:
        return markers.Finisher(numbering).rewrite(produce)


def user_held() -> HeldSecrets:
    return HeldSecrets([USER], user_names=[USER])


def test_the_modules_that_read_text_are_found() -> None:
    names = {m.__name__.rsplit(".", 1)[1] for m in MODULES}
    assert {"tracearr", "mediabrowser", "plex", "tautulli", "seerr", "sonarr"} <= names


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[1])
@pytest.mark.parametrize("declared", [None, UNRELATED], ids=["declares nothing", "declares"])
def test_every_kind_gives_a_held_user_name_the_same_marker(
    module: ModuleType, declared: Declared | None
) -> None:
    with holding(user_held()), markers.numbering(markers.Table()) as numbering:
        service = module.__name__.rsplit(".", 1)[1]
        shown = module.text(service, "user", f"Name {USER} here", declared=declared)
        assert shown is not None
        assert markers.Finisher(numbering).rewrite(shown).count(NUMBERED) == 1, shown


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[1])
def test_a_value_held_as_a_user_name_and_as_a_password_keeps_the_plain_marker(
    module: ModuleType,
) -> None:
    both = HeldSecrets([USER], user_names=[])
    with holding(both), markers.numbering(markers.Table()) as numbering:
        service = module.__name__.rsplit(".", 1)[1]
        shown = module.text(service, "user", f"Name {USER} here")
        assert shown is not None
        read = markers.Finisher(numbering).rewrite(shown)
        assert PLAIN in read
        assert "REDACTED-USER" not in read


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[1])
def test_over_stdio_a_held_user_name_reads_plain(module: ModuleType) -> None:
    with holding(user_held()):
        service = module.__name__.rsplit(".", 1)[1]
        shown = module.text(service, "user", f"Name {USER} here")
    assert shown is not None
    assert PLAIN in shown
    assert "REDACTED-USER" not in shown


async def _user_of(kind: object, name: str, answers: object, held: HeldSecrets) -> str:
    with holding(held), markers.numbering(markers.Table()) as numbering:
        output, _ = await call(kind, name, answers)  # type: ignore[arg-type]
        dumped = json.dumps(output.model_dump(mode="json"))
        return markers.Finisher(numbering).rewrite(dumped)


async def test_tracearr_jellyfin_and_emby_number_the_same_user_name_alike() -> None:
    reads = {
        "tracearr": await _user_of(
            TRACEARR, "tracearr_streams", tracearr_tests.ALL_ANSWERS, user_held()
        ),
        "jellyfin": await _user_of(
            JELLYFIN, "jellyfin_sessions", jellyfin_tests.answers(), user_held()
        ),
        "emby": await _user_of(EMBY, "emby_sessions", emby_tests.answers(), user_held()),
    }
    for service, read in reads.items():
        assert NUMBERED in read, service
        assert USER not in read, service


async def test_a_password_held_with_the_same_value_keeps_the_plain_marker_in_those_apps() -> None:
    held = HeldSecrets([USER], user_names=[])
    for kind, name, answers in (
        (TRACEARR, "tracearr_streams", tracearr_tests.ALL_ANSWERS),
        (JELLYFIN, "jellyfin_sessions", jellyfin_tests.answers()),
        (EMBY, "emby_sessions", emby_tests.answers()),
    ):
        read = await _user_of(kind, name, answers, held)
        assert USER not in read
        assert "REDACTED-USER" not in read
