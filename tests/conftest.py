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
    yield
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


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Under ``--dist loadgroup``, the tests marked ``timing`` (they assert how long a call takes)
    all run on one worker, one after another, and start first so that they do not end the run. No
    two of them share a core, and the other workers, one core each on a four-core runner, run the
    rest. Without that option the order is left as it is."""
    if not config.getoption("loadgroup", False):
        return
    timing = [item for item in items if item.get_closest_marker("timing")]
    for item in timing:
        item.add_marker(pytest.mark.xdist_group("timing"))
    first = set(timing)
    items[:] = [*timing, *(item for item in items if item not in first)]
