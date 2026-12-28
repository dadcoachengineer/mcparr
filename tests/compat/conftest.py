"""What the compat tests share: the older releases, the made-up app and this checkout."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from compat.releases import Release, Sonarr, fake_sonarr, older_release


@pytest.fixture(scope="session")
def older(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], Release]:
    """An older release by its version, unpacked from its tag once."""
    made: dict[str, Release] = {}

    def of(version: str) -> Release:
        if version not in made:
            made[version] = older_release(version, tmp_path_factory.mktemp(f"mcparr-{version}"))
        return made[version]

    return of


@pytest.fixture
def sonarr() -> Iterator[Sonarr]:
    """Every test ends with the app as no one has changed it."""
    with fake_sonarr() as app:
        yield app
        assert app.writes == []
