"""The way back: the older releases run for real on a data folder that this version has used, and
this version runs on it again. Needs the git tags (releases.py).

A section with changes and a token with a level are what an owner of this version would have.
0.5.0 and 0.6.3 know neither; 0.7.1, which does, is in test_writes.py for that part.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from compat.folders import Folder, unpack
from compat.releases import (
    API_KEY,
    OLDER,
    ORIGIN,
    PRE_WRITES,
    Release,
    Server,
    Sonarr,
    this_release,
)
from compat.steps import (
    ACTION,
    as_now,
    await_offered,
    copy_of,
    lost,
    make_token,
    offered,
    record_a_change,
    rows,
    save_settings,
    set_level,
    switch_changes,
)
from mcparr.tokens import current_tokens
from mcparr.writes.classes import Tier
from mcparr.writes.journal import HEAD_FILE

Older = Callable[[str], Release]
PASSWORD = "fake-password-0000"
REFUSAL = "config.yaml: writes: Extra inputs are not permitted"


def new_release() -> Release:
    return this_release()


def fresh(data: Path, app_port: int, release: Release | None = None) -> Folder:
    """A data folder that ``release``, this version unless said, made from nothing."""
    data.mkdir(mode=0o700)
    (data / "config.yaml").write_text("server:\n  http_transport:\n    enabled: true\n")
    new = release or new_release()
    with new.serve(data) as server:
        body = {
            "token": (data / "setup-token").read_text().strip(),
            "username": "admin",
            "password": PASSWORD,
        }
        answer = server.http.post("/api/v1/setup", json=body, headers={"origin": ORIGIN})
        cookie = server.signed_in(answer)
        instance = {
            "kind": "sonarr",
            "name": "sonarr-main",
            "url": f"http://127.0.0.1:{app_port}",
            "credential": {"api_key": {"source": "stored", "value": API_KEY}},
            "options": {},
        }
        revision = server.web("GET", "/instances")["revision"]
        server.web("POST", "/instances", revision=revision, instance=instance)
        made = new.run(data, "token")
        assert made.returncode == 0, made.stderr
        token = made.stdout.strip()
        server.await_token(token)
        assert not server.call(token, "sonarr_status").get("isError")
    return Folder(new.version, data, {"default": token}, PASSWORD, cookie)


def reads(server: Server, token: str) -> None:
    answer = server.call(token, "sonarr_status")
    assert not answer.get("isError"), answer


def quiet(server: Server, seen: int) -> None:
    """Nothing broke since the log was ``seen`` long."""
    said = server.log.read_text()[seen:]
    assert " ERROR " not in said, said
    assert "Traceback" not in said, said


def log_length(data: Path) -> int:
    log = data.parent / f"{data.name}.log"
    return len(log.read_text()) if log.exists() else 0


@pytest.mark.parametrize("made_by", ["upgraded", "fresh"])
@pytest.mark.parametrize("version", OLDER)
def test_back_without_changes_ever_switched_on(
    tmp_path: Path, sonarr: Sonarr, older: Older, version: str, made_by: str
) -> None:
    old = older(version)
    data = tmp_path / "data"
    folder = (
        unpack(version, data, sonarr.port) if made_by == "upgraded" else fresh(data, sonarr.port)
    )
    if made_by == "fresh":
        # So the older release below is served a ``default`` of the new form.
        assert folder.tokens["default"].startswith("mcp_default_")
    new = new_release()
    with new.serve(data) as server:
        server.login(folder.password)
        save_settings(server, log_retention_days=21)
        newer = make_token(server, "newer")
        for token in (*folder.tokens.values(), newer):
            reads(server, token)
        assert server.web("GET", "/settings/writes")["enabled"] is False
        now = list(server.wire(folder.tokens["default"], "modern"))
    assert b"writes:" not in (data / "config.yaml").read_bytes()
    before, config = rows(data), (data / "config.yaml").read_bytes()

    check = old.run(data, "check")
    assert check.returncode == 0, check.stderr
    seen = log_length(data)
    with old.serve(data) as server:
        server.login(folder.password)
        for token in folder.tokens.values():
            reads(server, token)
            assert ACTION not in server.tools(token)
        if version == "0.5.0":
            # It knows one token. Those made since are refused, not let in.
            assert server.refused(newer)
        else:
            reads(server, newer)
            own, theirs = f'"version":"{new.version}"', f'"version":"{version}"'
            listed = server.wire(folder.tokens["default"], "modern")
            sent = [as_now(t.replace(theirs, own)) for t in listed]
            assert sent == now
        history = server.web("GET", "/activity?limit=500")["entries"]
        assert {row["id"] for row in before["activity"]} <= {row["id"] for row in history}
        assert server.web("GET", "/settings/general")["server"]["log_retention_days"] == 21
        quiet(server, seen)
    assert lost(before, data) == []
    assert (data / "config.yaml").read_bytes() == config


# The ways of starting it that read config.yaml.
STARTS: tuple[tuple[str, ...], ...] = ((), ("--stdio",), ("check",), ("admin", "create"))


def assert_refuses_to_start(
    old: Release, data: Path, ways: tuple[tuple[str, ...], ...] = STARTS
) -> None:
    """Each way of starting it says why, and leaves config.yaml as it is."""
    config = (data / "config.yaml").read_bytes()
    for args in ways:
        done = old.run(data, *args)
        assert done.returncode == 2, (args, done.stderr)
        assert REFUSAL in done.stderr, args
        assert "Traceback" not in done.stderr
    assert (data / "config.yaml").read_bytes() == config


@pytest.mark.parametrize("version", PRE_WRITES)
def test_a_writes_section_stops_the_older_release_until_stripped(
    tmp_path: Path, sonarr: Sonarr, older: Older, version: str
) -> None:
    old, new = older(version), new_release()
    folder = unpack(version, tmp_path / "data", sonarr.port)
    data = folder.path
    with new.serve(data) as server:
        server.login(folder.password)
        switch_changes(server, True)
    assert_refuses_to_start(old, data)
    # Switching everything off again on the page leaves the section, so it still refuses.
    with new.serve(data) as server:
        server.login(folder.password)
        switch_changes(server, False)
    assert b"writes:" in (data / "config.yaml").read_bytes()
    assert_refuses_to_start(old, data, ((),))

    stripped = new.run(data, "config", "strip-writes")
    assert stripped.returncode == 0, stripped.stderr
    seen = log_length(data)
    with old.serve(data) as server:
        server.login(folder.password)
        for token in folder.tokens.values():
            reads(server, token)
        quiet(server, seen)


def with_a_level(data: Path, folder: Folder, version: str) -> tuple[str, str]:
    """Switch changes on and give a named token the level that lets it use the action. Returns the
    token's name and value. A token made before 0.7.0 is used where there is one."""
    with new_release().serve(data) as server:
        server.login(folder.password)
        switch_changes(server, True)
        if version == "0.5.0":
            name, value = "changer", make_token(server, "changer")
        else:
            name, value = "laptop", folder.tokens["laptop"]
        set_level(server, name, "local")
    return name, value


def level(data: Path, name: str) -> Tier:
    return next(t.tier for t in current_tokens(data).tokens if t.name == name)


@pytest.mark.parametrize("version", PRE_WRITES)
def test_a_token_with_a_level_can_do_no_more_in_an_older_release(
    tmp_path: Path, sonarr: Sonarr, older: Older, version: str
) -> None:
    old = older(version)
    folder = unpack(version, tmp_path / "data", sonarr.port)
    data = folder.path
    name, value = with_a_level(data, folder, version)
    assert new_release().run(data, "config", "strip-writes").returncode == 0
    listed = (data / "tokens.json").read_bytes()
    assert b'"tier": "local"' in listed

    with old.serve(data) as server:
        # The older server does read: what is refused below is not refused because all is.
        reads(server, folder.tokens["default"])
        if version == "0.5.0":
            # It has no named tokens: the one with the level is refused outright.
            assert server.refused(value)
        else:
            reads(server, value)
            assert server.tools(value) == server.tools(folder.tokens["default"])
            assert ACTION not in server.tools(value)
            called = server.call(value, ACTION, series_id=1, tvdb_id=1, monitored=False)
            assert called["isError"], called
    # Using the tokens rewrites nothing, so the level is still in the file.
    assert (data / "tokens.json").read_bytes() == listed
    assert level(data, name) is Tier.LOCAL


REWRITES = {
    "make": ("token", "make", "extra"),
    "rename": ("token", "rename", "kiosk", "hall"),
    "revoke": ("token", "revoke", "kiosk"),
    "replace-default": ("token",),
}


@pytest.mark.parametrize("change", REWRITES)
def test_0_6_3_drops_the_levels_when_it_writes_the_token_list(
    tmp_path: Path, sonarr: Sonarr, older: Older, change: str
) -> None:
    old = older("0.6.3")
    folder = unpack("0.6.3", tmp_path / "data", sonarr.port)
    data = folder.path
    with new_release().serve(data) as server:
        server.login(folder.password)
        set_level(server, "laptop", "local")
    assert level(data, "laptop") is Tier.LOCAL

    done = old.run(data, *REWRITES[change])

    assert done.returncode == 0, done.stderr
    assert b'"tier"' not in (data / "tokens.json").read_bytes()
    assert {t.tier for t in current_tokens(data).tokens} == {Tier.READ}


def test_0_5_0_leaves_the_token_list_alone_even_when_it_replaces_default(
    tmp_path: Path, sonarr: Sonarr, older: Older
) -> None:
    """So a named token and its level are there again after the way forward."""
    old = older("0.5.0")
    folder = unpack("0.5.0", tmp_path / "data", sonarr.port)
    data = folder.path
    name, _ = with_a_level(data, folder, "0.5.0")
    listed = (data / "tokens.json").read_bytes()
    before = (data / "credentials.json").read_bytes()

    done = old.run(data, "token")

    assert done.returncode == 0, done.stderr
    # It did replace ``default``.
    assert done.stdout.strip() != folder.tokens["default"]
    assert (data / "credentials.json").read_bytes() != before
    assert (data / "tokens.json").read_bytes() == listed
    assert level(data, name) is Tier.LOCAL
    assert level(data, "default") is Tier.READ


# How an older release was used before the way forward, and whether the level is still there.
BACK_AND_FORTH = {
    "0.5.0": ("0.5.0", ("token",), True),
    "0.6.3": ("0.6.3", None, True),
    "0.6.3-that-changed-a-token": ("0.6.3", ("token", "make", "extra"), False),
}


@pytest.mark.parametrize("case", BACK_AND_FORTH)
def test_forward_again_the_journal_holds_and_changes_are_as_set(
    tmp_path: Path, sonarr: Sonarr, older: Older, case: str
) -> None:
    version, change, level_kept = BACK_AND_FORTH[case]
    old, new = older(version), new_release()
    folder = unpack(version, tmp_path / "data", sonarr.port)
    data = folder.path
    name, value = with_a_level(data, folder, version)
    record_a_change(data)
    assert new.run(data, "config", "strip-writes").returncode == 0
    journal = rows(data)["journal"]
    assert {"sending", "settled", "config"} <= {row["event"] for row in journal}

    with old.serve(data) as server:
        server.login(folder.password)
        reads(server, folder.tokens["default"])
        save_settings(server, log_retention_days=21)
    if change is not None:
        assert old.run(data, *change).returncode == 0
    assert rows(data)["journal"] == journal

    checked = new.run(data, "journal", "verify")
    assert checked.returncode == 0, checked.stderr
    # Changes are off, as the file now says: no token is offered the action.
    with new.serve(data) as server:
        server.login(folder.password)
        view = server.web("GET", "/settings/writes")
        assert (view["enabled"], view["journal_locked"]) == (False, False)
        assert offered(server) == []
        assert ACTION not in server.tools(value)
    assert level(data, name) is (Tier.LOCAL if level_kept else Tier.READ)
    assert lost({"journal": journal}, data) == []

    # The owner puts the copy back: changes are as they were set, and a level that is gone stays
    # gone.
    shutil.copy(data / "config.yaml.before-strip-writes", data / "config.yaml")
    with new.serve(data) as server:
        server.login(folder.password)
        other = make_token(server, "other")
        set_level(server, "other", "local")
        await_offered(server, other)
        assert offered(server) == [ACTION]
        assert (ACTION in server.tools(value)) is level_kept
        assert server.web("GET", "/settings/writes")["journal_locked"] is False
    record_a_change(data)
    checked = new.run(data, "journal", "verify")
    assert checked.returncode == 0, checked.stderr
    assert len(rows(data)["journal"]) > len(journal)


def test_an_old_backup_put_over_the_folder_is_refused_with_the_reason(
    tmp_path: Path, sonarr: Sonarr, older: Older
) -> None:
    """The way back by a copy of the folder, done by copying the files over what is there: the
    journal's head file is left, and no longer belongs to the database."""
    old, new = older("0.6.3"), new_release()
    folder = unpack("0.6.3", tmp_path / "data", sonarr.port)
    data = folder.path
    backup = copy_of(data, "backup")
    _, value = with_a_level(data, folder, "0.6.3")
    record_a_change(data)

    for file in ("mcparr.db-wal", "mcparr.db-shm"):
        (data / file).unlink(missing_ok=True)
    shutil.copytree(backup, data, dirs_exist_ok=True)
    assert (data / HEAD_FILE).exists()
    with old.serve(data) as server:
        reads(server, value)

    checked = new.run(data, "journal", "verify")
    assert checked.returncode != 0
    assert "the database is older than the record of changes" in checked.stderr
    assert "confirm the restore on the Journal page" in checked.stderr
    with new.serve(data) as server:
        server.login(folder.password)
        reads(server, value)
        health = server.web("GET", "/system/status")["health"]
        said = [m["message"] for m in health if m["key"] == "writes:locked"]
        assert len(said) == 1, health
        assert "older than the record of changes" in said[0]
    # A copy that replaces the folder has no journal file at all, and starts without complaint.
    shutil.rmtree(data)
    shutil.copytree(backup, data)
    assert new.run(data, "journal", "verify").returncode == 0
    with new.serve(data) as server:
        server.login(folder.password)
        health = server.web("GET", "/system/status")["health"]
        assert not [m for m in health if m["key"].startswith("writes:")]
