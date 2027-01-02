"""What docs/changes.md quotes of MCParr is what the code says."""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from writes.test_action_sonarr import FakeSonarr, planned

from mcparr.safety.marker_guard import plain_markers
from mcparr.stop import BUDGET_SECONDS
from mcparr.writes import confirm, elicit, journal, limits, preview, settings
from mcparr.writes.actions import docker as action
from mcparr.writes.actions.docker import RESTART_CONTAINER
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import ActionClass

ROOT = Path(__file__).resolve().parent.parent
DOC = (ROOT / "docs" / "changes.md").read_text(encoding="utf-8")
FLAT = " ".join(DOC.split())


def _text(node: ast.expr) -> str | None:
    """A string as the source writes it. ``{app}`` of an f-string reads as Sonarr, any other
    placeholder as a mark that no document holds."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if not isinstance(node, ast.JoinedStr):
        return None
    parts: list[str] = []
    for part in node.values:
        if isinstance(part, ast.Constant):
            parts.append(str(part.value))
        else:
            assert isinstance(part, ast.FormattedValue)
            name = part.value
            is_app = isinstance(name, ast.Name) and name.id == "app"
            parts.append("Sonarr" if is_app else "\x00")
    return "".join(parts)


def _said() -> Iterator[str]:
    for path in sorted((ROOT / "src" / "mcparr" / "writes").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.expr) and (found := _text(node)) is not None:
                yield found


def _answers() -> list[str]:
    """The answers the page quotes: the first cell of each row of the table under "What each
    answer means", and each item of the list under "When something goes wrong"."""
    table = DOC.split("\n## What each answer means\n")[1].split("\n## ")[0]
    wrong = DOC.split("\n## When something goes wrong\n")[1].split("\n### ")[0]
    return re.findall(r"(?m)^\| `([^`]+)` \|", table) + re.findall(r"(?m)^- `([^`]+)`$", wrong)


def test_the_quoted_answers_are_found() -> None:
    assert len(_answers()) >= 13


@pytest.mark.parametrize("quoted", _answers())
def test_each_quoted_answer_is_one_the_code_gives(quoted: str) -> None:
    assert any(quoted in said for said in _said()), quoted


@pytest.mark.anyio
async def test_the_question_shown_is_the_one_the_code_asks() -> None:
    plan = await planned(FakeSonarr())
    asked = elicit.build_prompt(
        instance="sonarr-main", action=SET_MONITORED, plan=plan, mask=plain_markers
    )
    shown = DOC.split("\n## Who confirms\n")[1].split("```text\n")[1].split("```")[0]
    assert " ".join(shown.split()) == asked


def test_the_field_and_its_choices_are_the_forms() -> None:
    field = elicit.form_schema()["properties"]["decision"]
    title = field["title"]
    assert f"one field, **{title}**" in FLAT
    assert f"**{elicit.DO_NOT_RUN}** and **{elicit.RUN}**" in FLAT


def test_who_confirms_is_named_as_the_changes_page_names_it() -> None:
    page = (ROOT / "ui" / "src" / "pages" / "Changes.tsx").read_text(encoding="utf-8")
    for said in ("\n            Who confirms\n", ">Me<", ">The assistant<"):
        assert said in page
    assert "under **Who confirms**, you can change **Me** to **The assistant**" in FLAT


def test_the_limits_in_the_text_are_the_codes() -> None:
    found = limits.LimitSettings()
    caps = limits.DEFAULT_CAPS[ActionClass.LOCAL]
    assert f"can make {caps.per_hour} changes an hour and {caps.per_day} a day" in FLAT
    searches = limits.DEFAULT_CAPS[ActionClass.INDEXER]
    numbers = f"{searches.per_hour} an hour and {searches.per_day} a day"
    assert f"Searches have their own numbers: {numbers} for each token." in FLAT
    assert (
        f"up to the [limit](#limits) of {searches.per_hour} an hour and {searches.per_day} a"
        in FLAT
    )
    assert f"can ask you {found.prompt_per_hour} questions an hour" in FLAT
    assert f"that series waits {found.cooldown_minutes} minutes" in FLAT
    words = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}
    assert (
        f"Within an hour, {words[limits.FAILURES]} failures, {words[limits.DECLINES]} noes or "
        f"{words[limits.UNANSWERED]} cancelled or unanswered questions pause changes to all series "
        f"for {found.pause_minutes} minutes"
    ) in FLAT


def test_the_times_in_the_text_are_the_codes() -> None:
    found = limits.LimitSettings()
    cooldown, pause = found.cooldown_minutes, found.pause_minutes
    assert cooldown is not None
    assert pause is not None
    assert f"for {journal.RETENTION_DAYS} days unless you set another time" in FLAT
    assert limits.HOUR == 3600
    assert "Within an hour, " in FLAT
    assert f"that series waits {cooldown} minutes" in FLAT
    assert f"ask again after {cooldown} minutes" in FLAT
    # After a restore: the longest of the hourly limits, the wait and the pause.
    assert max(limits.HOUR, cooldown * 60, pause * 60) == 3600
    assert "for at least an hour" in FLAT


@pytest.mark.parametrize(
    ("quoted", "said"),
    [
        ("The change may have been made.", confirm.UNCERTAIN),
        ("The change may have been made.", confirm.PERSON_UNCERTAIN),
        ("This change needs a person to confirm it", elicit.NEEDS_PERSON),
        ("This change needs a person to confirm it", preview.NOT_LISTED),
    ],
)
def test_an_answer_that_has_two_forms_starts_both(quoted: str, said: str) -> None:
    assert f"`{quoted}`" in FLAT
    assert said.startswith(quoted)


def test_the_setting_that_names_a_program_is_the_codes() -> None:
    assert "`person_clients`" in FLAT
    assert "writes.person_clients" in preview.NOT_LISTED


def _ui(name: str) -> str:
    return (ROOT / "ui" / "src" / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("page", "written", "label"),
    [
        ("pages/Journal.tsx", ">needs a look</span>", "needs a look"),
        ("pages/Access.tsx", "\n          Make a token\n", "Make a token"),
        ("pages/Access.tsx", "<Pencil size={14} aria-hidden /> Edit", "Edit"),
        ("pages/Access.tsx", '<th scope="col">Level</th>', "Level"),
        ("pages/Changes.tsx", "\n          Refresh\n", "Refresh"),
    ],
)
def test_a_button_or_field_is_named_as_the_interface_names_it(
    page: str, written: str, label: str
) -> None:
    assert written in _ui(page)
    assert f"**{label}**" in FLAT


def test_the_labels_are_the_interfaces() -> None:
    changes, journal_page = _ui("pages/Changes.tsx"), _ui("pages/Journal.tsx")
    assert "Serve MCP over HTTP at /mcp" in _ui("pages/Settings.tsx")
    assert 'label="Allow changes"' in changes
    for words in ("For 1 hour", "For 4 hours", "For 24 hours", "Until I turn it off"):
        assert f'"{words}"' in changes
        assert f"**{words}**" in FLAT, words
    assert "\n          Turn everything off\n" in changes
    assert 'local: "Read and write",' in _ui("token.ts")
    assert 'read: "Read only",' in _ui("token.ts")
    assert "<summary>\n              Advanced\n" in changes
    assert "I&apos;ve looked at it" in journal_page
    assert "Check the journal" in journal_page
    assert 'lease: "MCParr took over changes",' in journal_page
    for label in (
        "Serve MCP over HTTP",
        "Allow changes",
        "Turn everything off",
        "Read and write",
        "Read only",
        SET_MONITORED.title,
        "I've looked at it",
        "Check the journal",
        "MCParr took over changes",
    ):
        assert f"**{label}**" in FLAT, label
    assert "under **Advanced** on the Changes page" in FLAT


def test_the_tool_and_the_version_of_older_programs_are_the_codes() -> None:
    assert f"`{SET_MONITORED.name}`" in FLAT
    assert all(f"older than {version}" in FLAT for version in MODERN_PROTOCOL_VERSIONS)


def test_the_example_of_a_named_program_is_read_by_the_code() -> None:
    example = yaml.safe_load(DOC.split("```yaml\n")[1].split("```")[0])
    found = settings.resolve(example["writes"])
    assert found.person_clients == frozenset({"name-as-activity-shows-it"})
    assert found.problems == ()


def test_the_restart_is_named_as_the_code_names_it() -> None:
    assert f"`{RESTART_CONTAINER.name}`" in FLAT
    assert f"**{RESTART_CONTAINER.title}**" in FLAT
    assert f"at most {action.MAX_WAIT_SECONDS}" in FLAT
    assert f"and {action.MARGIN_SECONDS} seconds" in FLAT


def test_what_a_stop_of_mcparr_leaves_of_a_restart_is_the_codes_own_time() -> None:
    """The time a stop has is under Docker's own 10 seconds, and the guide gives it."""
    assert BUDGET_SECONDS < 10
    text = " ".join((ROOT / "docs" / "changes.md").read_text(encoding="utf-8").split())
    assert f"ends within {int(BUDGET_SECONDS)} seconds and does not read the container back" in text


def test_the_patterns_of_the_restart_proxy_pass_the_restart_and_nothing_else() -> None:
    """The proxy adds ``^`` and ``$`` to each pattern (wollomatic/socket-proxy)."""
    guide = (ROOT / "docs" / "restart-proxy.md").read_text(encoding="utf-8")
    example = yaml.safe_load(guide.split("```yaml\n")[1].split("```")[0])
    flags = dict(
        flag.lstrip("-").split("=", 1) for flag in example["services"]["restart-proxy"]["command"]
    )
    post, get = flags["allowPOST"], flags["allowGET"]
    assert set(flags) == {"listenip", "allowfrom", "allowGET", "allowPOST"}
    assert re.fullmatch(post, "/containers/sonarr/restart")
    for refused in (
        "/containers/sonarr/stop",
        "/containers/sonarr/kill",
        "/containers/other/restart",
        "/containers/sonarr2/restart",
        "/containers/create",
        "/containers/sonarr/restart/x",
    ):
        assert not re.fullmatch(post, refused), refused
    for read in ("/version", "/containers/json", "/containers/radarr/json"):
        assert re.fullmatch(get, read), read
    assert not re.fullmatch(get, "/containers/sonarr/logs")
    assert not re.fullmatch(get, "/containers/sonarr/archive")
    whole = guide.split("```text\n")[1].split("```")[0].strip().removeprefix("-allowGET=")
    assert re.fullmatch(whole, "/containers/sonarr/logs")
    assert not re.fullmatch(whole, "/containers/sonarr/export")
    found = settings.resolve(yaml.safe_load(guide.split("```yaml\n")[2].split("```")[0])["writes"])
    assert found.problems == ()
    assert found.docker["docker-restart"].restartable == {"sonarr", "radarr"}


LISTS = DOC.split("\n## Tags and containers\n")[1]


def test_the_example_of_the_lists_is_read_by_the_code() -> None:
    example = yaml.safe_load(LISTS.split("```yaml\n")[1].split("```")[0])
    found = settings.resolve(example["writes"])
    assert found.tags == settings.Tags(frozenset({"reviewed", "keep"}), frozenset({"do-not-touch"}))
    assert found.docker["my-docker"] == settings.Restarts(
        frozenset({"player"}),
        frozenset({"player"}),
        frozenset({"database"}),
        media={"player": "my-plex"},
    )
    assert found.problems == ()


def test_the_lists_are_named_as_the_changes_page_names_them() -> None:
    interface = _ui("pages/ChangeLists.tsx")
    named = [row.split("**")[1] for row in LISTS.splitlines() if row.startswith("| `")]
    assert len(named) == 6
    # The page ends the last one with the name of each media server.
    assert named.pop() == "Container that runs …"
    assert "`Container that runs ${" in interface
    for label in named:
        assert f'label: "{label}"' in interface, label
