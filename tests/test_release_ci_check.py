"""Tests for scripts/release_ci_check.sh.

A fake `gh` applies the script's real `--jq` filter to a canned API payload, so the filter is
exercised too.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release_ci_check.sh"
SHA = "0123456789abcdef0123456789abcdef01234567"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")

FAKE_GH = """#!/usr/bin/env bash
echo "$@" > "$ARGS_FILE"
while [ $# -gt 0 ]; do
    [ "$1" = --jq ] && { jq -r "$2" "$PAYLOAD"; exit; }
    shift
done
exit 2
"""


def _run(
    tmp_path: Path, payload: Any, sha: str = SHA, gh: str = FAKE_GH
) -> subprocess.CompletedProcess[str]:
    fake = tmp_path / "gh"
    fake.write_text(gh)
    fake.chmod(0o755)
    body = tmp_path / "payload.json"
    body.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "GH_REPO": "alice/example",
        "GH_TOKEN": "fake",
        "PAYLOAD": str(body),
        "ARGS_FILE": str(tmp_path / "args"),
    }
    return subprocess.run([str(SCRIPT), sha], env=env, capture_output=True, text=True, check=False)


def _runs(*conclusions: str | None) -> dict[str, Any]:
    return {"workflow_runs": [{"conclusion": c} for c in conclusions]}


@pytest.mark.parametrize("conclusions", [("success",), ("failure", "success")])
def test_passes_when_a_run_succeeded(tmp_path: Path, conclusions: tuple[str, ...]) -> None:
    result = _run(tmp_path, _runs(*conclusions))
    assert result.returncode == 0
    assert SHA in result.stdout


@pytest.mark.parametrize(
    "conclusions",
    [(), ("cancelled",), ("failure",), (None,), ("failure", "cancelled", None)],
)
def test_refuses_without_a_successful_run(
    tmp_path: Path, conclusions: tuple[str | None, ...]
) -> None:
    result = _run(tmp_path, _runs(*conclusions))
    assert result.returncode == 1
    assert "no successful push run" in result.stderr


def test_refuses_when_the_answer_is_not_a_count(tmp_path: Path) -> None:
    result = _run(tmp_path, _runs("success"), gh="#!/usr/bin/env bash\necho '<html>'\n")
    assert result.returncode == 1
    assert "could not read" in result.stderr


def test_refuses_when_the_api_call_fails(tmp_path: Path) -> None:
    result = _run(tmp_path, _runs("success"), gh="#!/usr/bin/env bash\nexit 1\n")
    assert result.returncode != 0


def test_asks_for_completed_push_runs_of_ci_on_main_for_the_sha(tmp_path: Path) -> None:
    result = _run(tmp_path, _runs("success"))
    assert result.returncode == 0
    args = (tmp_path / "args").read_text()
    assert "repos/alice/example/actions/workflows/ci.yml/runs?" in args
    for part in (f"head_sha={SHA}", "event=push", "branch=main", "status=completed"):
        assert part in args


@pytest.mark.parametrize("sha", ["main", "v0.2.5", "0123abc", SHA.upper()])
def test_refuses_anything_but_a_full_lowercase_sha(tmp_path: Path, sha: str) -> None:
    result = _run(tmp_path, _runs("success"), sha=sha)
    assert result.returncode == 1
    assert "not a full commit SHA" in result.stderr
