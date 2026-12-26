"""The tokens API (#464): the list, make, rename and revoke, with the revision that refuses a stale
page, and nothing that asks for a password or lets a bearer token in."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_web_instances import Site

from mcparr.credentials import read_credential_file
from mcparr.tokens import MAX_TOKENS, current_tokens, make_token, replace_default

pytestmark = pytest.mark.anyio

URL = "/api/v1/settings/tokens"


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


async def listed(c: httpx.AsyncClient) -> dict[str, Any]:
    body: dict[str, Any] = (await c.get(URL)).json()
    return body


async def make(
    c: httpx.AsyncClient, name: str, revision: str | None = None, **extra: Any
) -> httpx.Response:
    current = revision if revision is not None else (await listed(c))["revision"]
    return await c.post(URL, json={"name": name, "revision": current, **extra})


async def revoke(c: httpx.AsyncClient, name: str, revision: str | None = None) -> httpx.Response:
    current = revision if revision is not None else (await listed(c))["revision"]
    return await c.request("DELETE", f"{URL}/{name}", json={"revision": current})


async def rename(
    c: httpx.AsyncClient, old: str, new: str, revision: str | None = None
) -> httpx.Response:
    current = revision if revision is not None else (await listed(c))["revision"]
    return await c.put(f"{URL}/{old}", json={"name": new, "revision": current})


def names(body: dict[str, Any]) -> list[str]:
    return [t["name"] for t in body["tokens"]]


def files(site: Site) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in site.data_dir.iterdir() if p.is_file()}


# --- the list ------------------------------------------------------------------------------------


async def test_the_list_is_empty_with_a_revision_and_the_limit(site: Site) -> None:
    async with site.client() as c:
        body = await listed(c)
    assert body["tokens"] == []
    assert body["max"] == MAX_TOKENS == 32
    assert isinstance(body["revision"], str)


async def test_the_list_shows_each_token_with_what_is_known_and_what_is_not(site: Site) -> None:
    replace_default(site.data_dir)
    make_token(site.data_dir, "laptop", time.time() + 5 * 86_400)
    laptop = next(t for t in current_tokens(site.data_dir).tokens if t.name == "laptop")
    used = time.time() - 100
    site.db.touch_token(laptop.id, used)
    async with site.client() as c:
        body = await listed(c)
    default, laptop_view = body["tokens"]
    assert default["name"] == "default"
    assert default["expires"] is None
    assert default["state"] == "active"
    assert default["last_used"] is None
    assert laptop_view["state"] == "expiring"
    assert laptop_view["last_used"] == used
    # Not known is null, never zero or "none": Activity holds these from part 3 on.
    assert [laptop_view[k] for k in ("last_client", "last_address", "open_sessions")] == [None] * 3


async def test_the_list_holds_no_hash_and_no_token(site: Site) -> None:
    value = replace_default(site.data_dir)
    other = make_token(site.data_dir, "laptop")
    stored = read_credential_file(site.data_dir / "credentials.json").mcp_token_sha256
    assert stored is not None
    async with site.client() as c:
        text = (await c.get(URL)).text
        home = (await c.get("/api/v1/home")).text
    for body in (text, home):
        assert value not in body
        assert other not in body
        assert stored[:12] not in body


async def test_a_revision_changes_with_every_change_and_with_a_replaced_default(
    site: Site,
) -> None:
    async with site.client() as c:
        seen = [(await listed(c))["revision"]]
        make_token(site.data_dir, "laptop")
        seen.append((await listed(c))["revision"])
        replace_default(site.data_dir)
        seen.append((await listed(c))["revision"])
        replace_default(site.data_dir)
        seen.append((await listed(c))["revision"])
        assert (await rename(c, "laptop", "phone")).status_code == 200
        seen.append((await listed(c))["revision"])
    assert len(set(seen)) == len(seen)


# --- make ----------------------------------------------------------------------------------------


async def test_a_made_token_is_shown_once_beside_the_others_and_kept_as_a_hash(site: Site) -> None:
    default = replace_default(site.data_dir)
    async with site.client() as c:
        made = await make(c, "laptop", expires="30d")
        after = await listed(c)
    assert made.status_code == 200
    assert made.headers["cache-control"] == "no-store"
    value = made.json()["token"]
    assert made.json()["name"] == "laptop"
    assert names(made.json()) == names(after) == ["default", "laptop"]
    tokens = current_tokens(site.data_dir)
    now = time.time()
    assert tokens.match(value, now).token is not None
    # Never in place of one: the default still works.
    assert tokens.match(default, now).token is not None
    assert value not in (site.data_dir / "tokens.json").read_text()
    assert after["tokens"][1]["expires"] is not None


async def test_a_token_made_with_no_expiry_sent_never_expires(site: Site) -> None:
    async with site.client() as c:
        made = await make(c, "laptop")
        assert (await make(c, "phone", expires=None)).status_code == 200
    assert made.status_code == 200
    assert [t["expires"] for t in made.json()["tokens"]] == [None]


async def test_a_stale_make_is_refused_with_409_and_writes_nothing(site: Site) -> None:
    async with site.client() as c:
        old = (await listed(c))["revision"]
        assert (await make(c, "laptop")).status_code == 200
        before = files(site)
        stale = await make(c, "phone", revision=old)
    assert stale.status_code == 409
    assert stale.json()["code"] == "stale"
    assert files(site) == before
    assert "token" not in stale.json()


async def test_a_name_in_use_is_409_and_not_stale_and_replaces_nothing(site: Site) -> None:
    async with site.client() as c:
        first = await make(c, "laptop")
        second = await make(c, "laptop")
    assert second.status_code == 409
    assert "code" not in second.json()
    assert "token" not in second.json()
    assert current_tokens(site.data_dir).match(first.json()["token"], time.time()).token


@pytest.mark.parametrize("name", ["Laptop", "lap top", "default", "x" * 25, "192.0.2.1", "", "-a"])
async def test_a_bad_name_is_400_and_the_answer_holds_no_token(site: Site, name: str) -> None:
    async with site.client() as c:
        response = await make(c, name)
    assert response.status_code == 400
    assert "token" not in response.json()
    assert not (site.data_dir / "tokens.json").exists()


@pytest.mark.parametrize("expires", ["soon", "0d", "2000-01-01", "9999d", 5, ""])
async def test_a_bad_expiry_is_400(site: Site, expires: Any) -> None:
    async with site.client() as c:
        response = await make(c, "laptop", expires=expires)
    assert response.status_code == 400
    assert not (site.data_dir / "tokens.json").exists()


async def test_the_33rd_token_is_refused_and_the_limit_counts_default(site: Site) -> None:
    replace_default(site.data_dir)
    for n in range(MAX_TOKENS - 1):
        make_token(site.data_dir, f"t{n}")
    async with site.client() as c:
        response = await make(c, "one-too-many")
    assert response.status_code == 409
    assert "32" in response.json()["error"]
    assert len(current_tokens(site.data_dir).tokens) == MAX_TOKENS


# --- rename and revoke ---------------------------------------------------------------------------


async def test_rename_keeps_the_token_and_refuses_a_used_or_reserved_name(site: Site) -> None:
    async with site.client() as c:
        value = (await make(c, "laptop")).json()["token"]
        await make(c, "phone")
        assert (await rename(c, "laptop", "phone")).status_code == 409
        assert (await rename(c, "laptop", "default")).status_code == 400
        assert (await rename(c, "nobody", "x")).status_code == 409
        done = await rename(c, "laptop", "work-desktop")
    assert done.status_code == 200
    assert names(done.json()) == ["work-desktop", "phone"]
    assert current_tokens(site.data_dir).match(value, time.time()).token is not None


async def test_revoke_takes_a_token_off_and_default_can_be_revoked_too(site: Site) -> None:
    default = replace_default(site.data_dir)
    async with site.client() as c:
        value = (await make(c, "laptop")).json()["token"]
        gone = await revoke(c, "laptop")
        assert names(gone.json()) == ["default"]
        assert (await revoke(c, "laptop")).status_code == 409
        assert (await revoke(c, "default")).status_code == 200
    tokens = current_tokens(site.data_dir)
    assert tokens.match(value, time.time()).token is None
    assert tokens.match(default, time.time()).token is None
    assert tokens.tokens == ()


@pytest.mark.parametrize("change", ["rename", "revoke"])
async def test_a_stale_rename_or_revoke_is_409_and_changes_nothing(site: Site, change: str) -> None:
    async with site.client() as c, site.client() as other:
        await make(c, "laptop")
        page = (await listed(other))["revision"]
        await make(c, "phone")
        before = files(site)
        if change == "rename":
            stale = await rename(other, "laptop", "work", revision=page)
        else:
            stale = await revoke(other, "laptop", revision=page)
    assert stale.status_code == 409
    assert stale.json()["code"] == "stale"
    assert files(site) == before


# --- who may ask ---------------------------------------------------------------------------------


async def test_a_page_needs_a_session_and_the_csrf_token(site: Site) -> None:
    async with site.client() as c:
        revision = (await listed(c))["revision"]
        csrf = c.headers.pop("x-csrf-token")
        refused = [
            await c.post(URL, json={"name": "laptop", "revision": revision}),
            await rename(c, "x", "y", revision),
            await revoke(c, "x", revision),
        ]
        c.headers["x-csrf-token"] = csrf
    assert [r.status_code for r in refused] == [403, 403, 403]
    assert not (site.data_dir / "tokens.json").exists()


async def test_no_bearer_token_reaches_these_routes(site: Site) -> None:
    # R7: not the default, not a named one, and nothing changes.
    default = replace_default(site.data_dir)
    named = make_token(site.data_dir, "laptop")
    before = {k: v for k, v in files(site).items() if k != "mcparr.db"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=site.app),
        base_url="http://localhost:9797",
        headers={"origin": "http://localhost:9797"},
    ) as anonymous:
        for secret in (default, named):
            headers = {"authorization": f"Bearer {secret}"}
            answers = [
                await anonymous.get(URL, headers=headers),
                await anonymous.post(URL, json={"name": "x", "revision": "r"}, headers=headers),
                await anonymous.put(
                    f"{URL}/laptop", json={"name": "y", "revision": "r"}, headers=headers
                ),
                await anonymous.request(
                    "DELETE", f"{URL}/laptop", json={"revision": "r"}, headers=headers
                ),
            ]
            assert [a.status_code for a in answers] == [401] * 4
    assert {k: v for k, v in files(site).items() if k != "mcparr.db"} == before


async def test_the_old_route_that_replaced_the_only_token_is_gone(site: Site) -> None:
    # An old page left open across the upgrade must not replace `default` unwarned.
    default = replace_default(site.data_dir)
    before = {k: v for k, v in files(site).items() if k != "mcparr.db"}
    async with site.client() as c:
        answer = await c.post("/api/v1/settings/token", json={})
        again = await c.post("/api/v1/settings/token", json={"password": "x"})
    assert answer.status_code == again.status_code == 404
    assert {k: v for k, v in files(site).items() if k != "mcparr.db"} == before
    assert current_tokens(site.data_dir).match(default, time.time()).token is not None


async def test_a_body_with_a_password_is_refused_like_any_unknown_field(site: Site) -> None:
    async with site.client() as c:
        revision = (await listed(c))["revision"]
        response = await c.post(
            URL, json={"name": "laptop", "revision": revision, "password": "fake-password-0001"}
        )
    assert response.status_code == 400
    assert "the body must be an object" in response.json()["error"]
    assert not (site.data_dir / "tokens.json").exists()


# --- faults and logs -----------------------------------------------------------------------------


async def test_a_broken_token_file_is_409_for_every_route_and_is_left_as_it_is(site: Site) -> None:
    make_token(site.data_dir, "laptop")
    path = site.data_dir / "tokens.json"
    path.write_text("not json")
    path.chmod(0o600)
    async with site.client() as c:
        answers = [
            await c.get(URL),
            await c.post(URL, json={"name": "phone", "revision": "r"}),
            await c.put(f"{URL}/laptop", json={"name": "x", "revision": "r"}),
            await c.request("DELETE", f"{URL}/laptop", json={"revision": "r"}),
        ]
    assert [a.status_code for a in answers] == [409] * 4
    assert all("fix the token files first" in a.json()["error"] for a in answers)
    assert path.read_text() == "not json"


async def test_what_is_logged_names_no_token_and_no_name(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        async with site.client() as c:
            made = await make(c, "work-desktop")
            await rename(c, "work-desktop", "phone")
            await revoke(c, "phone")
            await make(c, "bad name")
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("mcparr"))
    assert "was made" in ours
    assert made.json()["token"] not in caplog.text
    for word in ("work-desktop", "phone", "bad name"):
        assert word not in ours


async def test_no_error_holds_a_token(site: Site) -> None:
    value = replace_default(site.data_dir)
    async with site.client() as c:
        answers = [
            await make(c, value),
            await make(c, "laptop", expires=value),
            await rename(c, "default", value),
            await revoke(c, value),
        ]
    assert all(value not in a.text for a in answers)


# --- home ----------------------------------------------------------------------------------------


async def test_home_counts_the_tokens_and_names_none(site: Site) -> None:
    replace_default(site.data_dir)
    make_token(site.data_dir, "work-desktop", time.time() + 86_400)
    make_token(site.data_dir, "old-phone", time.time() + 10)
    time.sleep(0.01)
    async with site.client() as c:
        mcp = (await c.get("/api/v1/home")).json()["mcp"]
        text = (await c.get("/api/v1/home")).text
    assert mcp["tokens"] == {"count": 3, "expiring": 2, "expired": 0}
    assert "work-desktop" not in text
    assert "old-phone" not in text


async def test_home_says_none_and_not_zero_when_the_file_cannot_be_read(site: Site) -> None:
    make_token(site.data_dir, "laptop")
    path = site.data_dir / "tokens.json"
    path.write_text("x")
    path.chmod(0o600)
    async with site.client() as c:
        mcp = (await c.get("/api/v1/home")).json()["mcp"]
    assert mcp["tokens"] is None


# --- in force before the answer ------------------------------------------------------------------


async def test_a_change_is_in_force_in_this_process_before_the_answer_is_given(site: Site) -> None:
    from mcparr.token_watch import TokenWatch

    watch = TokenWatch(site.data_dir)
    site.state.tokens = watch
    refreshed: list[str] = []
    real = watch.refresh

    def spy() -> Any:
        refreshed.append("x")
        return real()

    watch.refresh = spy  # type: ignore[method-assign]
    async with site.client() as c:
        made = await make(c, "laptop")
        assert refreshed == ["x"]
        assert made.json()["applied"] is True
        # No poll, no request, no wait between the answer and the check.
        value = made.json()["token"]
        assert watch.current.match(value, time.time()).token is not None
        done = await revoke(c, "laptop")
        assert len(refreshed) == 2
        assert done.json()["applied"] is True
        assert watch.current.match(value, time.time()).token is None
        await make(c, "phone")
        renamed = await rename(c, "phone", "work-desktop")
        assert len(refreshed) == 4
        assert renamed.json()["applied"] is True
        assert [t.name for t in watch.current.tokens] == ["work-desktop"]


async def test_a_token_route_waits_for_no_reload_of_the_configuration(site: Site) -> None:
    from mcparr.web.api import NOT_SAVES

    assert {
        ("POST", "/settings/tokens"),
        ("PUT", "/settings/tokens/{name}"),
        ("DELETE", "/settings/tokens/{name}"),
    } <= NOT_SAVES


# --- what the earlier route's tests guarded, for these routes -----------------------------------


async def test_the_token_tag_is_eight_characters_and_never_the_whole_hash(site: Site) -> None:
    value = replace_default(site.data_dir)
    async with site.client() as c:
        made = await make(c, "laptop")
        home = await c.get("/api/v1/home")
        body = await listed(c)
    stored = read_credential_file(site.data_dir / "credentials.json").mcp_token_sha256
    assert stored is not None
    tag = home.json()["mcp"]["token_tag"]
    assert len(tag) == 8
    assert stored.startswith(tag)
    for text in (made.text, home.text, str(body)):
        assert stored not in text
        assert stored[:9] not in text
        assert value not in text


@pytest.mark.parametrize("day", ["9999-12-31", "9999-12-30", "2100-01-01"])
async def test_a_far_expiry_is_a_400_in_words_for_the_page_and_never_a_500(
    site: Site, day: str
) -> None:
    async with site.client() as c:
        refused = await make(c, "laptop", expires=day)
        after = await listed(c)
    assert refused.status_code == 400
    assert "ten years" in refused.json()["error"]
    assert after["tokens"] == []


async def test_a_bad_expiry_is_told_in_words_for_the_page(site: Site) -> None:
    async with site.client() as c:
        refused = await make(c, "laptop", expires="tomorrow")
    assert refused.status_code == 400
    assert "--" not in refused.json()["error"]
    assert "30d" not in refused.json()["error"]


async def test_a_made_token_is_given_even_when_the_list_cannot_be_read_after(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr.web import api
    from mcparr.web.instances import InstanceError

    async with site.client() as c:
        revision = (await listed(c))["revision"]

        def broken(*args: Any, **kwargs: Any) -> Any:
            raise InstanceError(409, "fix the token files first: broken")

        monkeypatch.setattr(api, "_token_list", broken)
        made = await make(c, "laptop", revision)
    assert made.status_code == 200
    body = made.json()
    assert body["list_unavailable"] is True
    assert "tokens" not in body
    assert made.headers["cache-control"] == "no-store"
    # It is on the list, so it must be given: it works.
    assert current_tokens(site.data_dir).match(body["token"], time.time()).token is not None


async def test_a_token_made_on_a_folder_whose_credential_file_is_gone_makes_no_install(
    site: Site,
) -> None:
    async with site.client() as c:
        revision = (await listed(c))["revision"]
        (site.data_dir / "credentials.json").unlink()
        refused = await make(c, "laptop", revision)
    assert refused.status_code == 409
    assert not (site.data_dir / "credentials.json").exists()


async def test_a_last_use_that_cannot_be_read_is_not_known_and_never_never_used(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr.db import DatabaseError

    make_token(site.data_dir, "laptop", None)
    async with site.client() as c:
        known = (await listed(c))["tokens"][0]

        def broken(*args: Any, **kwargs: Any) -> Any:
            raise DatabaseError("database error: OperationalError")

        monkeypatch.setattr(site.db, "token_last_used", broken)
        unknown = (await listed(c))["tokens"][0]
    assert known["last_used"] is None
    assert known["last_used_known"] is True
    assert unknown["last_used"] is None
    assert unknown["last_used_known"] is False
