"""The Journal page has words for each of MCParr's own short words a row of the journal can hold
(``ui/src/pages/journalWords.ts``). The words are read from the source that writes them."""

import ast
import re
from pathlib import Path

import pytest

from mcparr.writes import confirm, guard, journal, limits, person, settings
from mcparr.writes.actions import arr_search, seerr_approve

ROOT = Path(__file__).resolve().parents[1]
WRITES = ROOT / "src/mcparr/writes"
PAGE = (ROOT / "ui/src/pages/journalWords.ts").read_text(encoding="utf-8")
JOURNAL_PAGE = (ROOT / "ui/src/pages/Journal.tsx").read_text(encoding="utf-8")
NOT_SENT = "not sent: "


def test_the_page_has_words_for_a_search_that_the_app_says_did_not_finish() -> None:
    assert arr_search.outcome_words().drift_detail in table(PAGE, "NOTES")


def table(source: str, name: str) -> set[str]:
    """The keys of the object ``name`` in ``source``."""
    body = source.split(f"const {name}: Record<string, string> = {{", 1)[1].split("\n};", 1)[0]
    found = re.findall(r'^  (?:"((?:[^"\\]|\\.)*)"|([a-z_]+)):', body, re.MULTILINE)
    return {quoted or bare for quoted, bare in found}


def text(node: ast.expr, module: str) -> str | None:
    """The text ``node`` stands for, where it is one written out or a name of one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id.isupper():
        found = getattr(__import__(f"mcparr.writes.{module}", fromlist=[node.id]), node.id, None)
        return found if isinstance(found, str) else None
    return None


# Every f-string that makes a note, ``{}`` where a value goes, with a note it makes. A new one fails
# until it is listed here and the page has words for it. None: it only joins or prefixes notes,
# which the page takes apart.
PATTERNS: dict[str, str | None] = {
    "{}; {}": None,
    "not sent: {}": None,
    "source: {}": None,
    "taken over at {}": "taken over at 2026-01-02 03:04:05 UTC",
    "the head was {}; the database ends at row {} {}": (
        "the head was row 5 ab12; the database ends at row 3 cd34"
    ),
    "row {} {}": None,
    "removed {} rows through row {}": "removed 12 rows through row 40",
    "the head was one row behind, at row {}": "the head was one row behind, at row 9",
}
MODULES = ("changes", "confirm", "journal", "person", "preview", "wclient")


def shape(node: ast.JoinedStr) -> str:
    return "".join(str(one.value) if isinstance(one, ast.Constant) else "{}" for one in node.values)


def places(module: str) -> list[ast.expr]:
    """Where ``module`` gives a row something to say: the end of a change, why a request did not
    leave or got no answer, and a row's ``detail``."""
    tree = ast.parse((WRITES / f"{module}.py").read_text(encoding="utf-8"))
    found: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            position = {"_Ended": 1, "_not_sent": 0, "_unknown": 0, "WriteRefused": 2}.get(called)
            if position is not None and len(node.args) > position:
                found.append(node.args[position])
            if called == "_close" and module == "journal" and len(node.args) > 1:
                found.append(node.args[1])
            found += [one.value for one in node.keywords if one.arg == "detail"]
        elif isinstance(node, ast.Assign):
            names = [getattr(one, "attr", getattr(one, "id", "")) for one in node.targets]
            wanted = {"confirm": ("why", "reason"), "wclient": ("reason",)}
            if names[0] in ("detail", *wanted.get(module, ())):
                found.append(node.value)
            # ``row["detail"] = ...``
            found += [
                node.value
                for one in node.targets
                if isinstance(one, ast.Subscript)
                and isinstance(one.slice, ast.Constant)
                and one.slice.value == "detail"
            ]
            if isinstance(node.targets[0], ast.Tuple) and isinstance(node.value, ast.Tuple):
                pairs = zip(node.targets[0].elts, node.value.elts, strict=True)
                found += [value for name, value in pairs if getattr(name, "attr", "") == "why"]
        elif isinstance(node, ast.Dict):
            found += [
                value
                for key, value in zip(node.keys, node.values, strict=False)
                if isinstance(key, ast.Constant) and key.value == "detail"
            ]
        elif isinstance(node, ast.FunctionDef) and node.name == "_why_not":
            found += [
                one.value
                for one in ast.walk(node)
                if isinstance(one, ast.Return) and one.value is not None
            ]
    # One of two, as in ``STOPPED if ... else CUT_OFF``.
    for one in found:
        if isinstance(one, ast.IfExp):
            found += [one.body, one.orelse]
    return found


def written(module: str) -> set[str]:
    """The notes that ``module`` writes out."""
    said = {value for one in places(module) if (value := text(one, module)) is not None}
    return {one.removeprefix(NOT_SENT) for one in said}


def notes() -> set[str]:
    words = {reason.value for reason in limits.Reason}
    for module in MODULES:
        words |= written(module)
    words |= {
        confirm.UNANSWERED_DRIFT,
        confirm.ERROR_DRIFT,
        confirm.ANSWERED_WITH_ERROR,
        person.STOPPED,
        person.CUT_OFF,
        limits.SERVER_STOPPED,
        journal.HELD_REMOVED,
        "an earlier one did not end as planned",
        "the call had too little time left",
        "it could not be sent safely",
        "the call ended first",
        seerr_approve.APART_WORDS.removesuffix("."),
        *(
            f"refused by a limit: {one.value}"
            for one in (limits.Limit.UNREADABLE, limits.Limit.REWOUND, limits.Limit.CLOCK)
        ),
        settings.NOT_SENT_AT_LIMIT.removeprefix(NOT_SENT),
        "source: web",
        "source: file",
        "source: time limit",
    }
    # A whole sentence is an answer to the caller, which needs no words; the time limit's too.
    return {one for one in words if not one.endswith(".") and "Turn it on again" not in one}


def test_the_search_finds_the_words() -> None:
    """A search that found nothing would pass the test below."""
    found = notes()
    assert len(found) > 40
    for one in ("unreachable", "MCParr is stopping", "the read back differs", "voided"):
        assert one in found
    assert "reviewed by the owner" in found
    assert "the journal was busy, so preview again" in found
    assert "the head file was not written" in found


def test_every_note_has_words() -> None:
    assert sorted(notes() - table(PAGE, "NOTES")) == []


def test_every_note_made_from_values_has_words() -> None:
    found = {
        shape(one)
        for module in MODULES
        for place in places(module)
        for one in ast.walk(place)
        if isinstance(one, ast.JoinedStr)
    }
    # ``was``, the head a restore was accepted over, is made before the note that holds it.
    found.add("row {} {}")
    assert 'f"row {old.id} {old.mac}"' in (WRITES / "journal.py").read_text(encoding="utf-8")
    assert sorted(found ^ set(PATTERNS)) == []
    expressions = [
        re.compile(one) for one in re.findall(r"^const [A-Z_]+ = /(.+)/;$", PAGE, re.MULTILINE)
    ]
    for sample in filter(None, PATTERNS.values()):
        assert any(one.search(sample) for one in expressions), sample


def test_every_place_of_the_safety_check_has_words() -> None:
    tree = ast.parse((WRITES / "guard.py").read_text(encoding="utf-8"))
    places = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.fullmatch(r"the request (path|query|body)", node.value)
    }
    assert len(places) == 3
    places |= {guard._JOINED, guard.CHECK_FAILED, guard._NO_TOKEN}
    assert sorted(places - table(PAGE, "GUARD")) == []
    assert 'where = f"the argument {name}"' in (WRITES / "guard.py").read_text(encoding="utf-8")
    assert 'const ARGUMENT = "the argument ";' in PAGE


@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("EVENT_NAMES", {*journal.RECORDED_EVENTS, "sending", "settled", "reconciled", "config"}),
        ("OUTCOMES", set(journal.OUTCOMES)),
        ("CONFIRMED", {confirm.CONFIRMED_BY, person.CONFIRMED_BY}),
    ],
)
def test_events_outcomes_and_who_confirmed_have_words(name: str, words: set[str]) -> None:
    body = JOURNAL_PAGE.split(f"const {name}: Record<string, string> = {{", 1)[1]
    keys = re.findall(r'(?:^  |\{ )(?:"([^"]+)"|([a-z_]+)):', body.split("};", 1)[0], re.M)
    assert sorted(words - {quoted or bare for quoted, bare in keys}) == []


def causes() -> set[str]:
    """Every cause of a pause that ``limits.py`` writes out: what it assigns to ``why`` or passes
    as it, what closes a tuple of age, token and cause, and how a question ended. The one made
    from an age is held against the page's pattern below."""
    found = set(limits._QUESTION_ENDS.values())
    for node in ast.walk(ast.parse((WRITES / "limits.py").read_text(encoding="utf-8"))):
        values: list[ast.expr] = []
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(one, ast.Name) and one.id == "why" for one in node.targets)
        ) or (isinstance(node, ast.keyword) and node.arg == "why"):
            values = [node.value]
        elif isinstance(node, ast.Tuple) and len(node.elts) == 3:
            values = [node.elts[2]]
        found |= {
            one.value
            for one in values
            if isinstance(one, ast.Constant) and isinstance(one.value, str)
        }
    return found


def test_every_cause_of_a_pause_has_words() -> None:
    found = causes()
    assert {"a question about it is still open", "the last try was refused"} <= found
    # Equal, so that a cause leaves the list when the page gets its words.
    assert found <= table(PAGE, "NOTES")


def test_why_a_target_was_paused_has_words() -> None:
    tried = next(
        re.compile(one) for one in re.findall(r"^const TRIED = /(.+)/;$", PAGE, re.MULTILINE)
    )
    for age in (5.0, 70.0, 600.0):
        row = limits._Row(1, 0.0, "a", "sending", None, "t", "t", "local", "r", None)
        why = limits._why_cooled(limits._Aged(age, row))
        assert why is not None
        assert tried.search(why), why
