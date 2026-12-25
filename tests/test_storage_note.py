"""The storage tools' ``note`` (#575): set only for a root folder on no listed disk whose size is
not known, and the same in the structured result and in the text."""

from __future__ import annotations

from typing import Any

import pytest
from kind_harness import call

from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.sonarr import SONARR

pytestmark = pytest.mark.anyio

TB = 10**12
APPS = [
    pytest.param(SONARR, "sonarr_storage", "v3", id="sonarr"),
    pytest.param(RADARR, "radarr_storage", "v3", id="radarr"),
    pytest.param(LIDARR, "lidarr_storage", "v1", id="lidarr"),
]
DISK = {"path": "/media", "label": "", "freeSpace": 2 * TB, "totalSpace": 10 * TB}
ON_DISK = {"id": 1, "path": "/media/one", "accessible": True, "freeSpace": 2 * TB}
OFF_DISK = {"id": 2, "path": "/elsewhere", "accessible": True, "freeSpace": 5}


async def storage(kind: Any, name: str, version: str, folders: list[dict[str, Any]]) -> Any:
    answers = {f"/api/{version}/diskspace": [DISK], f"/api/{version}/rootfolder": folders}
    output, _ = await call(kind, name, answers)
    return output


def says_note(output: Any) -> bool:
    """Whether the note is in the structured result, and the text agrees with it."""
    note = output.model_dump()["note"]
    if note is None:
        assert "none of the disks" not in output.text()
        assert "fixed drives only" not in output.text()
        return False
    assert note in output.text()
    return True


@pytest.mark.parametrize(("kind", "name", "version"), APPS)
async def test_every_folder_on_a_listed_disk_has_no_note(
    kind: Any, name: str, version: str
) -> None:
    output = await storage(kind, name, version, [ON_DISK])
    assert output.model_dump()["note"] is None
    assert not says_note(output)


@pytest.mark.parametrize(("kind", "name", "version"), APPS)
async def test_a_folder_on_no_listed_disk_has_the_note_in_both(
    kind: Any, name: str, version: str
) -> None:
    output = await storage(kind, name, version, [OFF_DISK])
    assert says_note(output)
    assert "none of the disks" in output.text() or "fixed drives only" in output.text()


@pytest.mark.parametrize(("kind", "name", "version"), APPS)
async def test_one_folder_on_a_disk_and_one_on_none_has_the_note(
    kind: Any, name: str, version: str
) -> None:
    output = await storage(kind, name, version, [ON_DISK, OFF_DISK])
    assert says_note(output)


async def test_a_folder_that_brings_its_own_size_is_not_unlisted() -> None:
    sized = {**OFF_DISK, "freeSpace": 2 * TB, "totalSpace": 10 * TB}
    output = await storage(LIDARR, "lidarr_storage", "v1", [sized])
    assert output.model_dump()["root_folders"][0]["size_bytes"] == 10 * TB
    assert not says_note(output)
    assert "not known" not in output.text()


async def test_a_sized_folder_beside_one_with_no_size_still_has_the_note() -> None:
    sized = {**OFF_DISK, "id": 3, "freeSpace": 2 * TB, "totalSpace": 10 * TB}
    output = await storage(LIDARR, "lidarr_storage", "v1", [sized, OFF_DISK])
    assert says_note(output)


@pytest.mark.parametrize(("kind", "name", "version"), APPS)
async def test_a_folder_that_did_not_answer_does_not_get_the_note(
    kind: Any, name: str, version: str
) -> None:
    gone = {"id": 4, "path": "/gone", "accessible": False, "freeSpace": 7}
    silent = {"id": 5, "path": "/silent", "accessible": True, "freeSpace": None}
    output = await storage(kind, name, version, [gone, silent])
    assert not says_note(output)


@pytest.mark.parametrize(("kind", "name", "version"), APPS)
async def test_a_folder_on_a_disk_beyond_the_limit_does_not_get_the_note(
    kind: Any, name: str, version: str
) -> None:
    disks = [
        {"path": f"/d{n}", "label": "", "freeSpace": 1000 + n, "totalSpace": 10**6}
        for n in range(65)
    ]
    folder = {"id": 1, "path": "/d64/media", "accessible": True, "freeSpace": 1064}
    answers = {f"/api/{version}/diskspace": disks, f"/api/{version}/rootfolder": [folder]}
    output, _ = await call(kind, name, answers)
    [shown] = output.model_dump()["root_folders"]
    assert shown["disk"] is None
    assert not says_note(output)


@pytest.mark.parametrize(("kind", "name", "version"), APPS)
async def test_a_loose_folder_that_is_cut_from_the_list_does_not_get_the_note(
    kind: Any, name: str, version: str
) -> None:
    folders = [
        {"id": n, "path": f"/media/f{n}", "accessible": True, "freeSpace": 2 * TB}
        for n in range(1, 65)
    ]
    loose = {"id": 99, "path": "/elsewhere", "accessible": True, "freeSpace": 20 * TB}
    output = await storage(kind, name, version, [*folders, loose])
    data = output.model_dump()
    assert data["root_folders_total"] == 65
    assert 99 not in [r["id"] for r in data["root_folders"]]
    assert not says_note(output)


async def test_the_note_says_a_root_folder_not_the_folder() -> None:
    output = await storage(RADARR, "radarr_storage", "v3", [ON_DISK, OFF_DISK])
    assert output.model_dump()["note"].startswith("A root folder is on none of the disks")
    output = await storage(LIDARR, "lidarr_storage", "v1", [ON_DISK, OFF_DISK])
    assert output.model_dump()["note"].startswith("A root folder is on none of the disks")
