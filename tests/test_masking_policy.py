"""Which kinds of value each service shows (#333, step 4a): the policy, and what fails strict."""

import ast
import copy
import datetime
import inspect
import logging
import os
import random
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml

from mcparr.config import Config, KindSchema, parse_config
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.masking_policy import (
    DECLARING,
    DEFAULT_SHOWN,
    KindMasking,
    MaskPolicy,
    Problem,
    Report,
    ValueKind,
    _digest,
    capabilities,
    log_reports,
    on_masker,
    resolve,
)
from mcparr.reload import Reloader
from mcparr.runtime import Runtime, load_runtime, watch_candidates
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


# The shipped kinds, and a service that wrongly offers the credential, which no entry may show.
CAPS = {
    **capabilities(KINDS),
    "hostile": KindMasking(frozenset({V.CREDENTIAL, V.ADDRESS, V.FILE_PATH}), True),
}
MOVED = sorted(name for name, k in CAPS.items() if k.on_masker)
JUNK: list[object] = [
    "show", "mask", "sho", "Show", "SHOW", " show", "yes", "no", "on", "", None, True, False, 0, 1,
    3.5, [], ["show"], {}, {"x": 1}, "credential", "unmask",
]  # fmt: skip
KEYS: list[object] = [1, 2.5, True, None, "services", "nothere", "show", "legacy"]


def oracle(raw: object) -> dict[str, frozenset[ValueKind]]:
    """What a person reading the rules by hand gets, written apart from ``resolve``: a kind is
    shown if its default says so and no entry masks it, or an entry is exactly the string show."""
    out: dict[str, frozenset[ValueKind]] = {}
    section_ok = isinstance(raw, dict) and isinstance(raw.get("services", {}), dict)
    services = raw.get("services", {}) if section_ok and isinstance(raw, dict) else {}
    if raw is not None and (not section_ok or len(services) > 64):
        return {name: frozenset() for name in MOVED}
    for name in MOVED:
        has = CAPS[name].values
        now = set(DEFAULT_SHOWN & has)
        entries = services.get(name, {})
        if not isinstance(entries, dict) or len(entries) > 8:
            now = set()
        else:
            for kind in has - {V.CREDENTIAL}:
                if kind.value in entries:
                    if type(entries[kind.value]) is str and entries[kind.value] == "show":
                        now.add(kind)
                    else:
                        now.discard(kind)
        out[name] = frozenset(now)
    return out


def random_section(rnd: random.Random) -> object:
    """A masking section built from the real schema (services, kinds they have and lack) with
    junk values and keys of mixed types."""
    if rnd.random() < 0.1:
        return copy.deepcopy(
            rnd.choice([None, "show", 5, ["services"], {"services": 5}, {"services": ["x"]}])
        )
    names: list[object] = [*MOVED, "hostile", "plex", "docker", "nothere"]
    kinds: list[object] = [k.value for k in V]
    services: dict[object, object] = {}
    for _ in range(rnd.randint(0, 5)):
        entries: object
        if rnd.random() < 0.1:
            entries = copy.deepcopy(rnd.choice(JUNK))
        else:
            entries = {
                rnd.choice([*kinds, *kinds, *KEYS]): copy.deepcopy(
                    rnd.choice([*JUNK, "show", "show", "mask"])
                )
                for _ in range(rnd.randint(0, 6))
            }
        services[rnd.choice([*names, *names, *KEYS])] = entries
    section: dict[object, object] = {"services": services}
    if rnd.random() < 0.2:
        section[rnd.choice(KEYS)] = copy.deepcopy(rnd.choice(JUNK))
    return section


def load_policy(
    data_dir: Path, raw: object, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> MaskPolicy:
    document = {} if raw is None else {"masking": raw}
    (data_dir / "config.yaml").write_text(
        yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
    )
    return load_runtime(
        data_dir, kinds=kinds, tools=tools, env={}, create_credentials=True, masking=CAPS
    ).policy


def test_random_sections_through_load_runtime_match_the_rules_written_by_hand(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    rnd = random.Random(333)  # noqa: S311 - a fixed seed for a repeatable test
    differing = 0
    for _ in range(400):
        raw = random_section(rnd)
        policy = load_policy(tmp_path, raw, kinds, tools)
        expected = oracle(raw)
        assert dict(policy.shown) == expected, raw
        for kinds_shown in policy.shown.values():
            assert V.CREDENTIAL not in kinds_shown
        differing += any(expected[n] != DEFAULT_SHOWN & CAPS[n].values for n in MOVED)
    assert differing > 40  # the sections do change policies, so the check can fail


def test_a_credential_a_service_wrongly_offers_is_still_never_shown(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    hostile = {"hostile": KindMasking(frozenset({V.CREDENTIAL, V.ADDRESS, V.FILE_PATH}), True)}
    raw = {"services": {"hostile": {"credential": "show", "address": "show"}}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"masking": raw}), encoding="utf-8")
    runtime = load_runtime(
        tmp_path, kinds=kinds, tools=tools, env={}, create_credentials=True, masking=hostile
    )
    assert runtime.policy.shown_for("hostile") == {V.ADDRESS, V.FILE_PATH}


def test_mixed_type_keys_neither_stop_a_start_nor_hide_a_reload(
    tmp_path: Path,
    kinds: Mapping[str, KindSchema],
    tools: frozenset[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw = {"services": {1: {"address": "show"}, "qbittorrent": {"address": "show", 2: "x"}}}
    with caplog.at_level(logging.WARNING, logger="mcparr.masking"):
        policy = load_policy(tmp_path, raw, kinds, tools)
    assert V.ADDRESS in policy.shown_for("qbittorrent")
    assert any(
        "unknown" in r.getMessage() or "does not have" in r.getMessage() for r in caplog.records
    )


def test_a_reload_with_mixed_type_keys_applies_this_change_and_the_next(
    tmp_path: Path, kinds: Mapping[str, KindSchema], tools: frozenset[str]
) -> None:
    def write(data: object) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    def load() -> Runtime:
        return load_runtime(
            tmp_path, kinds=kinds, tools=tools, env={}, create_credentials=True, masking=CAPS
        )

    write({"server": {"log_level": "info"}})
    applied: list[Runtime] = []
    reloader = Reloader(
        load(), load, applied.append, Health(), watch=lambda: watch_candidates(tmp_path)
    )
    mixed = {"services": {1: {"address": "show"}, "qbittorrent": {"address": "show"}}}
    write({"masking": mixed})
    assert reloader.check() is True
    assert V.ADDRESS in applied[-1].policy.shown_for("qbittorrent")
    write({"masking": {"services": {"qbittorrent": {"address": "mask"}}}})  # a later edit
    assert reloader.check() is True
    assert V.ADDRESS not in applied[-1].policy.shown_for("qbittorrent")


@pytest.mark.parametrize(
    "raw",
    [
        {"services": {1: {}, "a": {}}},
        {"services": {None: 1, "a": 2}},
        {"services": {b"x": 1, "a": 2}},
        {"services": {datetime.date(2026, 1, 1): 1, "a": 2}},
        {"services": {"qbittorrent": {1: "show", "a": "show"}}},
    ],
)
def test_the_digest_works_for_what_yaml_can_give(raw: object) -> None:
    assert _digest(raw) == _digest(raw)
    assert _digest(raw) != _digest({"services": {}})
    resolve(raw, CAPS)
    log_reports(resolve(raw, CAPS).reports, raw)


def test_a_section_too_deep_to_fingerprint_is_logged_each_time_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class TooDeep:
        def __repr__(self) -> str:
            raise RecursionError

    deep: object = {"a": TooDeep()}
    assert _digest(deep) is None
    with caplog.at_level(logging.WARNING, logger="mcparr.masking"):
        report = (Report(Problem.STRUCTURE, 1),)
        log_reports(report, deep)
        log_reports(report, deep)
    assert len(caplog.records) == 2


def test_a_failure_inside_the_policy_is_the_strict_side_not_an_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(raw: object, kinds: Mapping[str, KindMasking]) -> object:
        raise RuntimeError("fake internal failure")

    monkeypatch.setattr("mcparr.masking_policy._resolve", boom)
    resolved = resolve({"services": {"qbittorrent": {"address": "show"}}}, CAPS)
    assert resolved.policy.shown_for("qbittorrent") == frozenset()
    assert [r.problem for r in resolved.reports] == [Problem.UNREADABLE]


def test_the_log_line_for_yes_says_yaml_reads_it_as_true(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw = section(address=True)
    with caplog.at_level(logging.WARNING, logger="mcparr.masking"):
        log_reports(resolve(raw, KINDS_FAKE).reports, raw)
    line = caplog.records[0].getMessage()
    assert "yes and true" in line
    assert "write show" in line


def test_every_shipped_kind_declares_values_and_no_credential() -> None:
    for name, kind in KINDS.items():
        assert V.CREDENTIAL not in kind.values, name
    assert {name for name, kind in capabilities(KINDS).items() if kind.on_masker} == {
        "kuma", "qbittorrent", "npm", "autobrr",  # they declare to the masker
        "sonarr", "radarr", "prowlarr", "bazarr", "recyclarr",  # moved: step 3, PR 4
        "plex", "tautulli", "seerr", "maintainerr", "kometa",
        "readmeabook", "calibreweb", "openaudible", "qbitmanage",
        "docker",  # moved: step 6
        "tdarr",  # moved: step 5
    }  # fmt: skip
    assert {name for name, kind in KINDS.items() if not kind.values} == {
        "flaresolverr",
        "mousehole",
        "shelfmark",
        "threadfin",  # no free text: its answers are numbers and fixed words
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


def test_the_kinds_only_some_services_have() -> None:
    having = {
        v: {n for n, k in KINDS.items() if v in k.values}
        for v in (V.IRC_NICK, V.DISPLAY_NAME, V.FILE_PATH, V.TRACKER_NAME)
    }
    assert having[V.IRC_NICK] == {"autobrr"}
    assert having[V.DISPLAY_NAME] == {"plex", "tautulli", "seerr"}
    assert having[V.FILE_PATH] == {
        "sonarr", "radarr", "prowlarr", "bazarr", "tdarr", "calibreweb", "docker", "kometa",
        "recyclarr", "openaudible",
    }  # fmt: skip
    assert having[V.TRACKER_NAME] == {
        "sonarr", "radarr", "prowlarr", "qbittorrent", "autobrr",
    }  # fmt: skip


DOC_NAMES = {
    "Sonarr": "sonarr", "Radarr": "radarr", "Prowlarr": "prowlarr", "Bazarr": "bazarr",
    "Plex": "plex", "Tautulli": "tautulli", "Seerr": "seerr", "qBittorrent": "qbittorrent",
    "autobrr": "autobrr", "Tdarr": "tdarr", "Calibre-Web": "calibreweb", "Docker": "docker",
    "Kometa": "kometa", "Recyclarr": "recyclarr", "OpenAudible": "openaudible",
    "qBit Manage": "qbitmanage", "Maintainerr": "maintainerr", "Uptime Kuma": "kuma",
    "ReadMeABook": "readmeabook", "FlareSolverr": "flaresolverr", "MouseHole": "mousehole",
    "Shelfmark": "shelfmark", "Nginx Proxy Manager": "npm", "Threadfin": "threadfin",
}  # fmt: skip


def test_the_table_in_the_docs_is_the_values_each_kind_declares() -> None:
    text = (Path(__file__).parent.parent / "docs" / "services.md").read_text(encoding="utf-8")
    block = text.split("## Kinds of value a setting can show")[1].split("\n## ")[0]
    common = {V.ADDRESS, V.EMAIL, V.USER_NAME}
    documented: dict[str, set[ValueKind]] = {}
    for line in block.splitlines():
        cells = [c.strip() for c in line.strip("|").split("|")]
        if not line.startswith("|") or len(cells) != 3 or cells[0] in {"Service", "---"}:
            continue
        if set(cells[0]) <= {"-"}:
            continue
        found = {V(w.strip("` ")) for w in cells[1].split(",") if w.strip("` ") in set(V)}
        for field_kind in found & {V.TRACKER_NAME, V.DISPLAY_NAME, V.IRC_NICK}:
            # These are found only in a field the adapter declares, and the row names it.
            assert "field" in cells[2], (cells[0], field_kind)
        for name in cells[0].split(", "):
            documented[DOC_NAMES[name]] = found
        if cells[1] == "no kinds at all":
            assert all(not KINDS[DOC_NAMES[n]].values for n in cells[0].split(", "))
    assert set(documented) == set(KINDS)
    for name, kind in KINDS.items():
        if kind.values:
            assert kind.values - common == documented[name], name
            assert common <= kind.values, name


def test_defaults_are_the_descriptive_kinds_a_service_has() -> None:
    caps = capabilities(KINDS)
    policy = resolve(None, caps).policy
    assert policy.shown_for("qbittorrent") == {V.TRACKER_NAME}
    assert policy.shown_for("kuma") == frozenset()
    assert policy.shown_for("plex") == {V.DISPLAY_NAME}  # moved to the shared masker (step 3)
    assert policy.shown_for("tdarr") == {V.FILE_PATH}  # moved to the shared masker (step 5)
    assert policy.shown_for("docker") == {V.FILE_PATH}  # moved to the shared masker (step 6)
    assert policy.shown_for("autobrr") == {V.TRACKER_NAME}  # moved to the shared masker (step 7)
    assert policy.shown_for("shelfmark") == frozenset()  # no kinds, not on the shared masker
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
