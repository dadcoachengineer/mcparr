import logging
from collections.abc import Iterator, Mapping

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


@pytest.fixture(autouse=True)
def _logging_restored() -> Iterator[None]:
    """Each test ends with the ``mcparr`` logger as it found it, and with no MCParr handler left on
    the root logger: ``configure_logging`` replaces both, and a handler left behind writes to
    another test's stream (#25)."""
    from mcparr.applog import LOGGER_NAME

    logger = logging.getLogger(LOGGER_NAME)
    level, handlers, propagate = logger.level, list(logger.handlers), logger.propagate
    last_resort = logging.lastResort
    yield
    logging.lastResort = last_resort
    for handler in [h for h in logger.handlers if h not in handlers]:
        logger.removeHandler(handler)
        handler.close()
    for handler in [h for h in handlers if h not in logger.handlers]:
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = propagate
    root = logging.getLogger()
    for handler in [h for h in root.handlers if type(h).__module__.startswith("mcparr.")]:
        root.removeHandler(handler)
        handler.close()
