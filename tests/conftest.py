from collections.abc import Mapping

import pytest
from fake_kinds import FAKE_KINDS, FAKE_TOOLS

from mcparr.config import KindSchema


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def kinds() -> Mapping[str, KindSchema]:
    return FAKE_KINDS


@pytest.fixture
def tools() -> frozenset[str]:
    return FAKE_TOOLS


@pytest.fixture(autouse=True)
def _no_process_held_values() -> None:
    """Each test starts with no values held for the process log: a service another test built
    sets them (#134)."""
    from mcparr.safety import redact

    redact.hold_for_process(redact.HeldSecrets(()))
