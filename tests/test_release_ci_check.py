"""Tests for scripts/release_ci_check.sh, run against a fake `gh` that prints a canned answer."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release_ci_check.sh"
SHA = "0123456789abcdef0123456789abcdef01234567"


def _run(tmp_path: Path, gh_body: str, sha: str = SHA) -> subprocess.CompletedProcess[str]:
    fake = tmp_path / "gh"
    fake.write_text(f"#!/usr/bin/env bash\n{gh_body}\n")
    fake.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "GH_REPO": "alice/example",
        "GH_TOKEN": "fake",
    }
    return subprocess.run([str(SCRIPT), sha], env=env, capture_output=True, text=True, check=False)


def test_passes_when_ci_succeeded_on_the_commit(tmp_path: Path) -> None:
    result = _run(tmp_path, "echo 1")
    assert result.returncode == 0
    assert SHA in result.stdout


def test_refuses_when_ci_has_no_successful_run(tmp_path: Path) -> None:
    result = _run(tmp_path, "echo 0")
    assert result.returncode == 1
    assert "no successful push run" in result.stderr


def test_refuses_when_the_answer_is_not_a_count(tmp_path: Path) -> None:
    result = _run(tmp_path, "echo '<html>'")
    assert result.returncode == 1
    assert "could not read" in result.stderr


def test_refuses_when_the_api_call_fails(tmp_path: Path) -> None:
    result = _run(tmp_path, "exit 1")
    assert result.returncode != 0


def test_asks_for_push_runs_of_the_ci_workflow_on_the_sha(tmp_path: Path) -> None:
    log = tmp_path / "args"
    result = _run(tmp_path, f'echo "$@" > {log}; echo 1')
    assert result.returncode == 0
    args = log.read_text()
    assert "workflows/ci.yml/runs" in args
    assert f"head_sha={SHA}" in args
    assert "event=push" in args


@pytest.mark.parametrize("sha", ["main", "v0.2.5", "0123abc", SHA.upper()])
def test_refuses_anything_but_a_full_lowercase_sha(tmp_path: Path, sha: str) -> None:
    result = _run(tmp_path, "echo 1", sha=sha)
    assert result.returncode == 1
    assert "not a full commit SHA" in result.stderr
