"""Tests for scripts/gate.sh, with fake uv and npm, and a test that it matches what CI runs."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from compat.releases import OLDER

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "scripts" / "gate.sh"
WORKFLOWS = ROOT / ".github" / "workflows"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")

FAKE_TOOL = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$CALLS"
if [ -n "${FAIL_ON:-}" ] && [[ "$(basename "$0") $*" == *"$FAIL_ON"* ]]; then
    echo "E   boom in $*"
    exit 1
fi
echo "fine: $*"
"""

PLAIN_STEPS = [
    "uv sync --locked",
    "uv run ruff check .",
    "uv run ruff format --check .",
    "uv run python scripts/check_hygiene.py",
    "uv run mypy",
    "uv run pytest -n 4 -m not timing",
    "uv run pytest -m timing --no-cov",
]
UI_STEPS = ["npm run build", "npm run typecheck:site", "npm run test:e2e"]


def _git(path: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    subprocess.run(["git", *args], cwd=path, env=env, check=True, capture_output=True)  # noqa: S607


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A small repository holding a copy of the gate, with fake uv and npm first on the path."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(GATE, tmp_path / "scripts" / "gate.sh")
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / "node_modules").mkdir()
    (tmp_path / ".gitignore").write_text("gate-logs/\nui/node_modules/\n")
    (tmp_path / "file.txt").write_text("x\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "one")
    for version in OLDER:
        _git(tmp_path, "tag", f"v{version}")
    bin_dir = tmp_path.parent / (tmp_path.name + "-bin")
    bin_dir.mkdir()
    for tool in ("uv", "npm"):
        fake = bin_dir / tool
        fake.write_text(FAKE_TOOL)
        fake.chmod(0o755)
    return tmp_path


def _run(
    repo: Path, *args: str, cwd: Path | None = None, fail_on: str = ""
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    calls = repo.parent / f"{repo.name}-calls.log"  # beside the repository: it is not a change
    calls.unlink(missing_ok=True)
    env = {
        **os.environ,
        "PATH": f"{repo.parent / (repo.name + '-bin')}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(calls),
        "GIT_CONFIG_GLOBAL": "/dev/null",  # the machine's own ignore list must not decide
        "GIT_CONFIG_NOSYSTEM": "1",
        "FAIL_ON": fail_on,
    }
    done = subprocess.run(
        ["bash", str(repo / "scripts" / "gate.sh"), *args],  # noqa: S607
        cwd=cwd or repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    made = calls.read_text().splitlines() if calls.exists() else []
    return done, [line.replace('"', "") for line in made]


def _head(repo: Path) -> str:
    out = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def test_every_step_runs_in_order_and_the_last_line_names_the_commit(repo: Path) -> None:
    done, calls = _run(repo)
    assert done.returncode == 0
    assert calls == PLAIN_STEPS
    assert done.stdout.splitlines()[-1] == f"GATE OK {_head(repo)}"


@pytest.mark.parametrize("missing", OLDER)
def test_without_a_release_tag_the_gate_fails_and_says_how_to_fetch_it(
    repo: Path, missing: str
) -> None:
    _git(repo, "tag", "-d", f"v{missing}")
    done, calls = _run(repo)
    assert done.returncode == 1
    assert calls == []
    assert f"the git tag v{missing} is missing" in done.stdout
    fetch = "git fetch origin " + " ".join(f"tag v{version}" for version in OLDER)
    assert fetch in done.stdout
    assert done.stdout.splitlines()[-1].startswith("GATE FAILED")
    assert "GATE OK" not in done.stdout


def test_uncommitted_changes_are_marked(repo: Path) -> None:
    (repo / "file.txt").write_text("changed\n")
    done, _ = _run(repo)
    assert done.stdout.splitlines()[-1] == f"GATE OK {_head(repo)}+changes"


def test_a_new_untracked_file_is_marked_too(repo: Path) -> None:
    (repo / "new.txt").write_text("x\n")
    done, _ = _run(repo)
    assert done.stdout.splitlines()[-1].endswith("+changes")


def test_its_own_log_does_not_make_the_tree_dirty(repo: Path) -> None:
    _run(repo)
    done, _ = _run(repo)
    assert done.stdout.splitlines()[-1] == f"GATE OK {_head(repo)}"
    assert len(list((repo / "gate-logs").glob("gate-*.txt"))) == 2


def test_a_failing_step_stops_the_gate_and_prints_its_messages(repo: Path) -> None:
    done, calls = _run(repo, fail_on="mypy")
    assert done.returncode == 1
    assert calls == PLAIN_STEPS[:5]
    lines = done.stdout.splitlines()
    assert "E   boom in run mypy" in lines
    assert lines[-1].startswith("GATE FAILED (whole output: gate-logs/gate-")
    assert "GATE OK" not in done.stdout


def test_the_timing_tests_run_after_the_others_and_can_fail_the_gate(repo: Path) -> None:
    done, calls = _run(repo, fail_on="-m timing")
    assert done.returncode == 1
    assert calls[-1] == "uv run pytest -m timing --no-cov"
    assert "GATE OK" not in done.stdout


def test_the_log_keeps_the_whole_output_of_every_step(repo: Path) -> None:
    _run(repo, fail_on="format")
    (log,) = (repo / "gate-logs").glob("gate-*.txt")
    text = log.read_text()
    assert "=== lint: uv run ruff check ." in text
    assert "fine: sync --locked" in text
    assert "E   boom in run ruff format --check ." in text


def test_it_runs_from_a_folder_inside_the_repository(repo: Path) -> None:
    deep = repo / "docs" / "deeper"
    deep.mkdir(parents=True)
    done, calls = _run(repo, cwd=deep)
    assert done.returncode == 0
    assert calls == PLAIN_STEPS
    assert (repo / "gate-logs").is_dir()
    assert not (deep / "gate-logs").exists()


def test_the_number_of_processes_is_an_option(repo: Path) -> None:
    _, calls = _run(repo, "-j", "2")
    assert "uv run pytest -n 2 -m not timing" in calls
    _, calls = _run(repo, "-j3")
    assert "uv run pytest -n 3 -m not timing" in calls


@pytest.mark.parametrize("bad", [["-j", "0"], ["-j", "x"], ["-j"], ["--nope"]])
def test_a_bad_option_exits_two_before_running_anything(repo: Path, bad: list[str]) -> None:
    done, calls = _run(repo, *bad)
    assert done.returncode == 2
    assert calls == []


def test_the_browser_tests_run_only_with_the_option(repo: Path) -> None:
    _, calls = _run(repo)
    assert not any(call.startswith("npm") for call in calls)
    done, calls = _run(repo, "--ui")
    assert done.returncode == 0
    assert calls == [*PLAIN_STEPS, *UI_STEPS]


def test_a_failing_browser_test_fails_the_gate(repo: Path) -> None:
    done, _ = _run(repo, "--ui", fail_on="test:e2e")
    assert done.returncode == 1
    assert done.stdout.splitlines()[-1].startswith("GATE FAILED")


def test_the_browser_dependencies_are_installed_when_missing(repo: Path) -> None:
    shutil.rmtree(repo / "ui" / "node_modules")
    _, calls = _run(repo, "--ui")
    assert calls[len(PLAIN_STEPS)] == "npm ci"


def test_outside_a_git_repository_the_gate_fails_instead_of_passing(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    shutil.copy(GATE, tmp_path / "scripts" / "gate.sh")
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    for tool in ("uv", "npm"):
        (fakes / tool).write_text(FAKE_TOOL)
        (fakes / tool).chmod(0o755)
    env = {
        **os.environ,
        "GIT_CEILING_DIRECTORIES": str(tmp_path.parent),
        "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(tmp_path / "calls.log"),
    }
    done = subprocess.run(
        ["bash", str(tmp_path / "scripts" / "gate.sh")],  # noqa: S607
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1
    assert "GATE OK" not in done.stdout
    assert done.stdout.splitlines()[-1].startswith("GATE FAILED")
    assert not (tmp_path / "calls.log").exists()


def test_help_prints_the_options_and_runs_nothing(repo: Path) -> None:
    done, calls = _run(repo, "--help")
    assert done.returncode == 0
    assert "--ui" in done.stdout
    assert calls == []


def test_the_repository_ignores_the_gate_logs() -> None:
    done = subprocess.run(
        ["git", "check-ignore", "-q", "gate-logs/gate-1.txt"],  # noqa: S607
        cwd=ROOT,
        check=False,
    )
    assert done.returncode == 0


# What CI runs, and whether the gate runs it too.

# CI steps that set up a machine, and the jobs that need Docker: the gate does neither.
SETUP_PREFIXES = (
    "uv sync",
    "npm ci",
    "npx playwright install",
    # The release tags of tests/compat, which a developer's clone has and a shallow checkout lacks.
    "git fetch --no-tags --depth=1 origin tag ",
)
NEEDS_DOCKER = {"container"}


def _ci_steps(workflow: Path, *, strict: bool = True) -> list[tuple[str, str]]:
    """(job, command) of each single-line ``run:`` step.

    A multi-line step fails the test when ``strict`` (CI's own file), and is skipped otherwise.
    """
    job = ""
    steps: list[tuple[str, str]] = []
    in_jobs = False
    for line in workflow.read_text().splitlines():
        if line.startswith("jobs:"):
            in_jobs = True
        elif in_jobs and (found := re.match(r"^  ([\w-]+):\s*$", line)):
            job = found[1]
        elif found := re.match(r"^\s+(?:- )?run:\s*(\S.*)$", line):
            command = found[1].strip()
            if command in {"|", ">"}:
                assert not strict, f"{workflow.name}: can't read a multi-line run: {line}"
                continue
            steps.append((job, command))
    return steps


def _gate_text() -> str:
    return GATE.read_text()


def _as_in_gate(command: str) -> str:
    return command.replace("-n 4", '-n "$JOBS"')


def test_ci_has_the_jobs_this_test_knows() -> None:
    jobs = {job for job, _ in _ci_steps(WORKFLOWS / "ci.yml")}
    assert jobs == {"lint", "typecheck", "test", "interface", "container"}


def test_ci_runs_a_step_the_gate_does_not_when_this_fails() -> None:
    steps = [
        (job, command)
        for job, command in _ci_steps(WORKFLOWS / "ci.yml")
        if job not in NEEDS_DOCKER and not command.startswith(SETUP_PREFIXES)
    ]
    assert len(steps) >= 8
    missing = [command for _, command in steps if _as_in_gate(command) not in _gate_text()]
    assert missing == [], f"scripts/gate.sh does not run: {missing}"


def test_the_gate_runs_nothing_that_ci_does_not() -> None:
    ci = {command for _, command in _ci_steps(WORKFLOWS / "ci.yml")}
    wanted = {_as_in_gate(command) for command in ci}
    ran = re.findall(r'^step "[^"]+" (?!bash)(.+)$', _gate_text(), flags=re.MULTILINE)
    ran += re.findall(r"cd ui && (npm run [\w:-]+)", _gate_text())
    assert ran
    assert [command for command in ran if command not in wanted] == []


def test_no_other_workflow_runs_a_test_or_lint_step_the_gate_lacks() -> None:
    for workflow in WORKFLOWS.glob("*.yml"):
        if workflow.name == "ci.yml":
            continue
        for _, command in _ci_steps(workflow, strict=False):
            if command.startswith(("uv run", "npm run")):
                assert _as_in_gate(command) in _gate_text(), (workflow.name, command)
