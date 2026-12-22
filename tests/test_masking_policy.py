"""Which kinds of value each service shows (#333, step 4a): the policy, and what fails strict."""

import ast
import inspect
import logging
import random
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml

from mcparr.config import Config, KindSchema, parse_config
from mcparr.kinds import KINDS
from mcparr.masking_policy import (
    DECLARING,
    DEFAULT_SHOWN,
    KindMasking,
    MaskPolicy,
    Problem,
    ValueKind,
    capabilities,
    log_reports,
    on_masker,
    resolve,
)
from mcparr.runtime import load_runtime
from mcparr.web.instances import config_document

V = ValueKind


@pytest.fixture(autouse=True)
def _fresh_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mcparr.masking_policy._logged_digest", None)


ALL = frozenset(V) - {V.CREDENTIAL}
KINDS_FAKE: Mapping[str, KindMasking] = {
    "moved": KindMasking(frozenset({V.ADDRESS, V.EMAIL, V.FILE_PATH, V.TRACKER_NAME}), True),
    "other": KindMasking(frozenset({V.ADDRESS, V.USER_NAME, V.DISPLAY_NAME}), True),
    "legacy": KindMasking(frozenset({V.ADDRESS}), False),
}


def shown(raw: object, service: str = "moved") -> frozenset[ValueKind]:
    return resolve(raw, KINDS_FAKE).policy.shown_for(service)


def section(**entries: object) -> dict[str, object]:
    return {"services": {"moved": entries}}


def problems(raw: object) -> list[Problem]:
    return [r.problem for r in resolve(raw, KINDS_FAKE).reports]


def test_no_section_gives_each_moved_service_its_defaults() -> None:
    policy = resolve(None, KINDS_FAKE).policy
    assert policy.shown_for("moved") == {V.FILE_PATH, V.TRACKER_NAME}
    assert policy.shown_for("other") == {V.DISPLAY_NAME}
    assert policy.shown_for("legacy") == frozenset()
    assert policy.beyond_default("moved") == frozenset()
    assert resolve(None, KINDS_FAKE).reports == ()


@pytest.mark.parametrize(
    ("entry", "expect"),
    [
        ({"address": "show"}, {V.ADDRESS, V.FILE_PATH, V.TRACKER_NAME}),
        ({"file_path": "mask"}, {V.TRACKER_NAME}),
        ({"file_path": "show"}, {V.FILE_PATH, V.TRACKER_NAME}),
        ({"address": "mask"}, {V.FILE_PATH, V.TRACKER_NAME}),
        ({"address": "show", "email": "show"}, {V.ADDRESS, V.EMAIL, V.FILE_PATH, V.TRACKER_NAME}),
    ],
)
def test_show_and_mask_move_a_kind_from_its_default(
    entry: dict[str, str], expect: set[ValueKind]
) -> None:
    assert shown(section(**entry)) == expect
    assert problems(section(**entry)) == []


def test_v1_a_section_that_is_not_a_mapping_of_services_shows_nothing() -> None:
    for raw in ("show", 3, ["address"], {"services": ["moved"]}, {"services": "x"}):
        policy = resolve(raw, KINDS_FAKE).policy
        assert policy.shown_for("moved") == frozenset()
        assert policy.shown_for("other") == frozenset()
        assert problems(raw) == [Problem.STRUCTURE]


def test_v2_an_unknown_service_is_ignored() -> None:
    raw = {"services": {"nothere": {"address": "show"}, 7: {"address": "show"}}}
    assert shown(raw) == {V.FILE_PATH, V.TRACKER_NAME}
    (report,) = resolve(raw, KINDS_FAKE).reports
    assert (report.problem, report.count, report.services) == (Problem.UNKNOWN, 2, ())


def test_v3_a_service_that_has_not_moved_is_ignored() -> None:
    raw = {"services": {"legacy": {"address": "show"}}}
    resolved = resolve(raw, KINDS_FAKE)
    assert resolved.policy.shown_for("legacy") == frozenset()
    assert [(r.problem, r.services) for r in resolved.reports] == [(Problem.NOT_MOVED, ("legacy",))]


def test_v4_an_unknown_kind_of_value_or_one_the_service_lacks_is_ignored() -> None:
    assert shown(section(shoes="show", user_name="show")) == {V.FILE_PATH, V.TRACKER_NAME}
    assert problems(section(shoes="show", user_name="show")) == [Problem.UNKNOWN, Problem.NOT_HAD]
    assert problems({"services": {"moved": {}}, "extra": 1}) == [Problem.UNKNOWN]
    assert problems({"services": {"moved": {5: "show"}}}) == [Problem.UNKNOWN]


@pytest.mark.parametrize("bad", ["sho", "SHOW", "Show", " show", True, 1, None, [], {}, "unmask"])
def test_v5_a_value_that_is_not_show_or_mask_masks_that_kind_even_a_default_shown_one(
    bad: object,
) -> None:
    assert shown(section(file_path=bad, address=bad)) == {V.TRACKER_NAME}
    assert problems(section(file_path=bad)) == [Problem.BAD_VALUE]


def test_v5_an_unreadable_service_entry_shows_nothing() -> None:
    for raw in ("show", ["address"], 5, {k: "mask" for k in "abcdefghi"}):
        assert shown({"services": {"moved": raw}}) == frozenset()
        assert problems({"services": {"moved": raw}}) == [Problem.BAD_VALUE]
    assert shown({"services": {"moved": None}}) == frozenset()


@pytest.mark.parametrize("value", ["show", "mask", "x", True, None])
def test_v6_the_credential_is_never_shown(value: object) -> None:
    assert V.CREDENTIAL not in shown(section(credential=value))
    (report,) = resolve(section(credential=value), KINDS_FAKE).reports
    assert (report.problem, report.services, report.values) == (
        Problem.CREDENTIAL,
        ("moved",),
        (V.CREDENTIAL,),
    )


def test_v6_a_policy_cannot_be_built_with_a_credential() -> None:
    with pytest.raises(ValueError, match="never shown"):
        MaskPolicy({"moved": frozenset({V.CREDENTIAL})})


def test_v7_too_many_services_shows_nothing() -> None:
    raw = {"services": {f"s{i}": {"address": "show"} for i in range(65)}}
    assert problems(raw) == [Problem.STRUCTURE]
    assert shown(raw) == frozenset()


def test_v8_a_service_kind_that_declares_the_credential_cannot_be_built() -> None:
    from dataclasses import replace

    base = KINDS["kuma"]
    with pytest.raises(ValueError, match="no setting"):
        replace(base, values=frozenset({V.CREDENTIAL}))


def test_random_sections_never_show_a_credential_or_an_unreadable_entry() -> None:
    rnd = random.Random(333)  # noqa: S311 - a fixed seed for a repeatable test
    words: list[object] = [
        "show", "mask", "sho", "", None, True, 3, [], {}, "credential", "address", "email",
        "user_name", "file_path", "moved", "other", "legacy", "services", "nothere",
    ]  # fmt: skip

    def junk(depth: int = 0) -> object:
        pick = rnd.random()
        if depth > 3 or pick < 0.4:
            return rnd.choice(words)
        if pick < 0.8:
            return {
                rnd.choice([w for w in words if isinstance(w, str | int)]): junk(depth + 1)
                for _ in range(rnd.randint(0, 5))
            }
        return [junk(depth + 1) for _ in range(rnd.randint(0, 3))]

    for _ in range(5000):
        raw = junk()
        resolved = resolve(raw, KINDS_FAKE)
        for service, offered in KINDS_FAKE.items():
            kinds = resolved.policy.shown_for(service)
            assert V.CREDENTIAL not in kinds
            assert kinds <= offered.values
            if not offered.on_masker:
                assert kinds == frozenset()
        # A kind shown beyond its default was written as exactly "show" for that service.
        written = (
            raw.get("services")
            if isinstance(raw, dict) and isinstance(raw.get("services"), dict)
            else {}
        )
        for service in ("moved", "other"):
            entry = written.get(service) if isinstance(written, dict) else None
            for kind in resolved.policy.beyond_default(service):
                assert isinstance(entry, dict)
                assert entry.get(kind.value) == "show"


def test_every_shipped_kind_declares_values_and_no_credential() -> None:
    for name, kind in KINDS.items():
        assert V.CREDENTIAL not in kind.values, name
    assert {name for name, kind in capabilities(KINDS).items() if kind.on_masker} == {
        "kuma",
        "qbittorrent",
    }
    assert {name for name, kind in KINDS.items() if not kind.values} == {
        "flaresolverr",
        "mousehole",
        "shelfmark",
    }


def returns_free_text(module: str) -> bool:
    """Whether the kind's module calls the shared ``text()`` or ``message()`` (or its own wrapper
    ``_text``): a function call, not a ``.text()`` method of a result."""
    tree = ast.parse(inspect.getsource(sys.modules[module]))
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"text", "message", "_text"}
        for node in ast.walk(tree)
    )


def test_free_text_kinds_have_address_email_and_user_name_and_the_others_none() -> None:
    free = {V.ADDRESS, V.EMAIL, V.USER_NAME}
    for name, kind in KINDS.items():
        if returns_free_text(f"mcparr.kinds.{name}"):
            assert free <= kind.values, name
        else:
            assert kind.values == frozenset(), name


def test_the_kinds_only_one_or_a_few_services_have() -> None:
    having = {
        v: {n for n, k in KINDS.items() if v in k.values}
        for v in (V.IRC_NICK, V.DISPLAY_NAME, V.FILE_PATH, V.TRACKER_NAME)
    }
    assert having[V.IRC_NICK] == {"autobrr"}
    assert having[V.DISPLAY_NAME] == {"plex", "tautulli", "seerr"}
    assert having[V.FILE_PATH] == {"bazarr", "tdarr", "calibreweb", "docker"}
    assert having[V.TRACKER_NAME] == {"sonarr", "radarr", "prowlarr", "qbittorrent", "autobrr"}


def test_defaults_are_the_descriptive_kinds_a_service_has() -> None:
    caps = capabilities(KINDS)
    policy = resolve(None, caps).policy
    assert policy.shown_for("qbittorrent") == {V.TRACKER_NAME}
    assert policy.shown_for("kuma") == frozenset()
    assert policy.shown_for("plex") == frozenset()  # not on the shared masker
    assert {V.FILE_PATH, V.TRACKER_NAME, V.DISPLAY_NAME} == DEFAULT_SHOWN


def test_a_config_without_masking_round_trips_as_before(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    document = {"server": {"port": 8099}, "tools": {"default": "disabled", "overrides": {}}}
    config = parse_config(document, kinds=kinds, tools=tools)
    assert config.masking is None
    assert "masking" not in config_document(config)
    assert config_document(config) == config_document(Config.model_validate(document))


def test_a_masking_section_is_kept_as_written_and_a_bad_one_is_not_refused(
    kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    good = {"services": {"qbittorrent": {"address": "show"}}}
    assert config_document(parse_config({"masking": good}, kinds=kinds, tools=tools)) == {
        "masking": good
    }
    for odd in ("show", 5, ["x"], {"services": 5}):
        assert parse_config({"masking": odd}, kinds=kinds, tools=tools).masking == odd


def test_load_runtime_resolves_the_policy_and_logs_one_line_per_problem(
    tmp_path: Path,
    kinds: Mapping[str, KindSchema],
    tools: frozenset[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "fake-text-0000-in-the-file"
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "masking": {
                    "services": {
                        "moved": {
                            "address": "show",
                            "credential": "show",
                            "email": secret,
                            "user_name": "show",
                            secret: "show",
                        },
                        "legacy": {"address": "show"},
                        secret: {"address": "show"},
                    },
                    secret: 1,
                }
            }
        ),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="mcparr.masking"):
        runtime = load_runtime(
            tmp_path,
            kinds=kinds,
            tools=tools,
            env={},
            create_credentials=True,
            masking=KINDS_FAKE,
        )
    assert runtime.policy.shown_for("moved") == {V.ADDRESS, V.FILE_PATH, V.TRACKER_NAME}
    assert runtime.policy.shown_for("legacy") == frozenset()
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == len(set(lines)) == 5  # unknown, not moved, not had, credential, bad value
    assert not any(secret in line for line in lines)
    assert any("has not moved to the shared masker (legacy)" in line for line in lines)
    assert any("credential" in line and "moved" in line for line in lines)


def test_a_load_with_no_kinds_given_has_an_empty_policy(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    runtime = load_runtime(tmp_path, kinds=kinds, tools=tools, env={}, create_credentials=True)
    assert runtime.policy.shown == {}


def test_log_reports_with_no_reports_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="mcparr.masking"):
        log_reports((), {"services": {}})
    assert caplog.records == []


def test_a_problem_is_logged_once_for_each_change_of_the_section(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("mcparr.masking_policy._logged_digest", None)
    bad = section(credential="show")
    other = section(credential="mask")
    with caplog.at_level(logging.WARNING, logger="mcparr.masking"):
        for raw in (bad, bad, bad):  # reloads of the same text
            log_reports(resolve(raw, KINDS_FAKE).reports, raw)
        assert len(caplog.records) == 1
        log_reports(resolve(other, KINDS_FAKE).reports, other)  # a changed section
        assert len(caplog.records) == 2
        log_reports((), None)  # fixed
        log_reports(resolve(bad, KINDS_FAKE).reports, bad)  # broken again
        assert len(caplog.records) == 3


def uses_the_masker(module: str) -> bool:
    """Whether the kind's module hands what it declares to the masker: a ``declared=`` keyword."""
    tree = ast.parse(inspect.getsource(sys.modules[module]))
    return any(isinstance(node, ast.keyword) and node.arg == "declared" for node in ast.walk(tree))


def test_a_kind_whose_text_goes_through_the_masker_is_marked_and_the_others_are_not() -> None:
    from mcparr.kinds import common

    declaring = {name for name in KINDS if uses_the_masker(f"mcparr.kinds.{name}")}
    assert declaring == DECLARING  # a kind that declares to the masker is in the record
    recorded = frozenset(getattr(common, "_MASKER_KINDS", ()))
    assert on_masker() == DECLARING | recorded  # and the record holds nothing else
    for name in set(KINDS) - declaring - recorded:
        assert not capabilities(KINDS)[name].on_masker, name
