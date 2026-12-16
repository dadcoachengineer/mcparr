import tomllib
from pathlib import Path

import mcparr

ROOT = Path(__file__).resolve().parent.parent


def test_version_comes_from_project_metadata() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert mcparr.__version__ == project["version"]
