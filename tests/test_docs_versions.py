"""The image tags the documentation tells people to run follow the released version (#239)."""

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Every document but the changelog, whose released sections name the versions of their day.
DOCS = sorted(
    {
        *(p for p in ROOT.glob("*.md") if p.name != "CHANGELOG.md"),
        ROOT / "site" / "index.html",
        *(ROOT / "site").glob("*.md"),
        *(ROOT / "docs").glob("*.md"),
        *(ROOT / ".github").rglob("*.md"),
        *(ROOT / ".github").rglob("*.yml"),
    }
)
IMAGE = re.compile(r"ghcr\.io/dadcoachengineer/mcparr:v?(\d+\.\d+(?:\.\d+)?)\b")


def _version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as f:
        version = tomllib.load(f)["project"]["version"]
    assert isinstance(version, str)
    return version


def test_the_documents_name_some_image_tag() -> None:
    assert any(IMAGE.search(doc.read_text(encoding="utf-8")) for doc in DOCS)


@pytest.mark.parametrize("doc", DOCS, ids=lambda d: str(d.relative_to(ROOT)))
def test_every_image_tag_is_the_released_version_or_its_minor(doc: Path) -> None:
    version = _version()
    minor = ".".join(version.split(".")[:2])
    stale = [
        (doc.read_text(encoding="utf-8").count("\n", 0, m.start()) + 1, m.group(1))
        for m in IMAGE.finditer(doc.read_text(encoding="utf-8"))
        if m.group(1) not in (version, minor)
    ]
    assert stale == [], f"image tags other than {version} or {minor} (line, tag): {stale}"
