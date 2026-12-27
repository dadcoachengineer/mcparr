import logging
from collections.abc import Iterator, Mapping

import pytest
from fake_kinds import FAKE_KINDS, FAKE_TOOLS

from mcparr.config import KindSchema

# What one tool call gives MCParr's database for its looks, in every test of this process that
# sets no limit of its own. The real second also counts the wait for the database's turn, and a
# busy machine or a disk that pauses uses it up with the database idle. This stays below the
# database's own wait for a lock (``db.BUSY_TIMEOUT_MS``), so a call held up by a lock for that
# long still loses its look. ``test_snapshots_looks.py`` checks the real value.
LOOKS_SECONDS = 3.0


@pytest.fixture(scope="session", autouse=True)
def shipped_looks_seconds() -> Iterator[float]:
    """The real limit, as MCParr ships it."""
    from mcparr import snapshots

    shipped = snapshots.DB_SECONDS
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(snapshots, "DB_SECONDS", LOOKS_SECONDS)
        yield shipped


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
def _download_key() -> Iterator[None]:
    """A test that runs a kind's code without the service (a projection called on its own) has the
    installation key a call has, so it derives download codes as a call does."""
    from kind_harness import TEST_SECRET

    from mcparr import download_code, person_code

    with download_code.deriving(TEST_SECRET), person_code.deriving(TEST_SECRET):
        yield


@pytest.fixture(autouse=True)
def _no_kept_album_lists() -> Iterator[None]:
    """Lidarr's album list is kept for a minute in the process: no test sees another's."""
    from mcparr.kinds import lidarr, mediabrowser

    lidarr.forget_albums()
    mediabrowser.forget_scans()
    yield
    lidarr.forget_albums()
    mediabrowser.forget_scans()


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


@pytest.fixture
def still_clocks() -> Iterator[float]:
    """Every kind's clock stands still: for a test that asks twice and compares the answers."""
    from still_clocks import still

    with still() as stamp:
        yield stamp
