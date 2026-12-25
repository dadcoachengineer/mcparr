"""SABnzbd: a key that does everything, held to nine reads by the request list (R1), and no link,
key, password or path out of a job's name or a message (R4)."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from kind_harness import BASE_URL, FAKE_KEY, FakeContext, call, dumped, tool
from pydantic import ValidationError
from sabnzbd_fixtures import (
    FULLSTATUS_SERVERS,
    KEY,
    LINK,
    LINK_KEY,
    PASSWORD,
    FakeSab,
    failed,
    hist,
    recent,
    slot,
)

from mcparr import download_code, reasons
from mcparr.kinds import sabnzbd as sab
from mcparr.kinds.sabnzbd import REQUESTS, SABNZBD, probe, split_name
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed, build_request
from mcparr.safety import masker, redact
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8080"


async def run(
    name: str, fake: FakeSab | None = None, arguments: Mapping[str, Any] | None = None
) -> tuple[Any, FakeSab]:
    fake = fake or FakeSab()
    output, _ = await call(SABNZBD, name, {"/api": fake}, arguments)
    return output, fake


def form(body: Mapping[str, str]) -> httpx.Request:
    return httpx.Request(
        "POST",
        f"{BASE}/api",
        content=str(httpx.QueryParams(body)).encode(),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


# --- the request list -----------------------------------------------------------------------------


def test_sabnzbd_is_a_kind_with_one_key() -> None:
    assert SABNZBD.schema.credential_parts == {"api_key"}
    assert SABNZBD.schema.required_parts == {"api_key"}
    assert {t.name for t in SABNZBD.tools} == {
        "sabnzbd_queue",
        "sabnzbd_history",
        "sabnzbd_transfer",
        "sabnzbd_status",
        "sabnzbd_warnings",
        "sabnzbd_categories",
    }


def test_every_rule_is_a_post_to_api_with_its_mode_and_output_pinned() -> None:
    modes = {}
    for rule in REQUESTS.rules:
        assert (rule.method, rule.path) == ("POST", "/api")
        assert rule.fixed_query == {}
        assert rule.free_query == frozenset()
        assert rule.fixed_body["output"] == "json"
        assert "name" not in rule.free_body | set(rule.fixed_body)
        modes[rule.name] = rule.fixed_body["mode"]
    assert modes == {
        "version": "version",
        "queue": "queue",
        "history": "history",
        "server_stats": "server_stats",
        "fullstatus": "fullstatus",
        "warnings": "warnings",
        "categories": "get_cats",
    }
    # The only free fields: paging and the two filters, and nothing a mode keys on.
    free = {r.name: set(r.free_body) for r in REQUESTS.rules if r.free_body}
    assert free == {
        "queue": {"start", "limit", "cat"},
        "history": {"start", "limit", "cat", "failed_only"},
    }
    assert REQUESTS.auth_body == {"apikey"}
    assert {r.name for r in REQUESTS.rules if r.auth_body} == {r.name for r in REQUESTS.rules} - {
        "version"
    }


@pytest.mark.parametrize(
    "body",
    [
        {"mode": "queue", "name": "delete", "value": "all"},
        {"mode": "queue", "name": "purge"},
        {"mode": "queue", "name": "pause", "value": "x"},
        {"mode": "history", "name": "delete", "value": "all", "del_files": "1"},
        {"mode": "history", "archive": "1"},
        {"mode": "history", "search": "x"},
        {"mode": "queue", "search": "x"},
        {"mode": "queue", "nzo_ids": "x"},
        {"mode": "status", "name": "unblock_server", "value": "x"},
        {"mode": "status"},
        {"mode": "warnings", "name": "clear"},
        {"mode": "warnings", "name": "show"},
        {"mode": "config", "name": "speedlimit", "value": "1"},
        {"mode": "config", "name": "set_pause", "value": "1"},
        {"mode": "get_config"},
        {"mode": "get_config", "section": "servers"},
        {"mode": "set_config", "section": "misc", "keyword": "x", "value": "y"},
        {"mode": "shutdown"},
        {"mode": "restart"},
        {"mode": "addurl", "name": "https://x.example/a.nzb"},
        {"mode": "addfile"},
        {"mode": "addlocalfile", "name": "/x"},
        {"mode": "retry", "value": "x"},
        {"mode": "pause"},
        {"mode": "resume"},
        {"mode": "showlog"},
        {"mode": "scriptlog", "name": "x"},
        {"mode": "browse", "name": "/"},
        {"mode": "nzbsearch", "name": "x"},
        {"mode": "disconnect"},
        {"mode": "rss_now"},
        {"mode": "fullstatus", "skip_dashboard": "0"},
        {"mode": "fullstatus", "skip_dashboard": "true"},
        {"mode": "fullstatus"},
        {"mode": "fullstatus", "skip_dashboard": "1", "calculate_performance": "1"},
        {"mode": "fullstatus", "skip_dashboard": "1", "name": "x"},
        {"mode": "server_stats", "name": "x"},
        {"mode": "get_cats", "name": "x"},
        {"mode": "version", "name": "x"},
        {"mode": "queue", "output": "xml"},
    ],
)
def test_no_other_mode_name_or_parameter_is_on_the_list(body: dict[str, str]) -> None:
    fields = {"output": "json", "apikey": KEY, **body}
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(form(fields))
    # And with the key in the right place or not at all, still no rule takes it.
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(form({"output": "json", **body}))


def test_a_get_a_query_string_and_a_key_in_the_url_are_refused() -> None:
    fields = {"mode": "queue", "output": "json", "apikey": KEY}
    REQUESTS.match(form(fields))
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}/api?mode=queue&output=json&apikey={KEY}"))
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(
            httpx.Request(
                "POST",
                f"{BASE}/api?apikey={KEY}",
                content=form(fields).content,
                headers=form(fields).headers,
            )
        )
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(
            httpx.Request(
                "POST",
                f"{BASE}/api?name=delete",
                content=form(fields).content,
                headers=form(fields).headers,
            )
        )
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(
            httpx.Request(
                "POST", f"{BASE}/api/", content=form(fields).content, headers=form(fields).headers
            )
        )


def test_the_same_field_twice_or_a_json_body_is_refused() -> None:
    twice = httpx.Request(
        "POST",
        f"{BASE}/api",
        content=b"mode=queue&mode=shutdown&output=json&apikey=" + KEY.encode(),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(twice)
    as_json = httpx.Request(
        "POST", f"{BASE}/api", json={"mode": "queue", "output": "json", "apikey": KEY}
    )
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(as_json)


CRAFTED = [
    "tv&name=delete",
    "tv&mode=shutdown",
    "tv\n&name=delete",
    "tv%26name%3Ddelete",
    "a=b&c=d",
    "&&",
    "=",
    "tv;name=delete",
    "x\r\nContent-Type: text/plain",
    "../../shutdown",
    "{{x}}",
    "\x00",
    "é",
    "0&mode=shutdown",
]


FREE = [
    (rule, field)
    for rule, fields in (
        ("queue", ("cat", "start", "limit")),
        ("history", ("cat", "start", "limit", "failed_only")),
    )
    for field in fields
]


@pytest.mark.parametrize("value", CRAFTED)
@pytest.mark.parametrize(("rule", "field"), FREE)
def test_no_value_of_a_free_field_reaches_another_mode_or_name(
    rule: str, field: str, value: str
) -> None:
    request = build_request(REQUESTS, rule, BASE, body={field: value}, auth={"apikey": FAKE_KEY})
    sent = dict(httpx.QueryParams(request.content.decode()))
    assert set(sent) == {"mode", "output", "apikey", field}
    assert sent["mode"] == rule
    assert sent["apikey"] == FAKE_KEY
    assert sent[field] == value
    assert request.url.query == b""
    assert str(request.url) == f"{BASE}/api"


def test_a_free_field_the_rule_does_not_name_is_refused_to_build() -> None:
    for extra in ("name", "mode", "value", "archive", "search", "output", "apikey"):
        for rule in ("queue", "history"):
            with pytest.raises(ValueError, match="does not take"):
                build_request(REQUESTS, rule, BASE, body={extra: "x"})
    for rule in ("server_stats", "warnings", "categories", "fullstatus", "version"):
        with pytest.raises(ValueError, match="does not take"):
            build_request(REQUESTS, rule, BASE, body={"name": "clear"})


def test_the_key_is_added_by_the_client_to_the_rules_that_take_it_only() -> None:
    with pytest.raises(ValueError, match="does not take a credential"):
        build_request(REQUESTS, "version", BASE, auth={"apikey": FAKE_KEY})
    request = build_request(REQUESTS, "queue", BASE, auth={"apikey": FAKE_KEY})
    assert httpx.QueryParams(request.content.decode())["apikey"] == FAKE_KEY


# --- every tool sends only its own requests, the key in the body, and fullstatus pinned -----------

TOOL_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("sabnzbd_queue", {}),
    ("sabnzbd_queue", {"limit": 2, "offset": 1, "category": "tv"}),
    ("sabnzbd_history", {}),
    ("sabnzbd_history", {"failed_only": True, "category": "tv", "offset": 3, "limit": 10}),
    ("sabnzbd_transfer", {}),
    ("sabnzbd_status", {}),
    ("sabnzbd_warnings", {}),
    ("sabnzbd_categories", {}),
]


@pytest.mark.parametrize(("name", "arguments"), TOOL_CALLS)
async def test_a_tool_sends_post_api_with_the_key_in_the_body_and_never_a_name(
    name: str, arguments: dict[str, Any]
) -> None:
    _, fake = await run(name, arguments=arguments)
    assert fake.requests
    allowed = {"queue", "history", "server_stats", "fullstatus", "warnings", "get_cats"}
    for request, fields in zip(fake.requests, fake.seen, strict=True):
        assert request.method == "POST"
        assert str(request.url) == f"{BASE_URL}/api"
        assert KEY not in str(request.url)
        assert request.url.query == b""
        assert fields["apikey"] == KEY
        assert fields["mode"] in allowed
        assert fields["output"] == "json"
        assert not {"name", "value", "archive", "search", "calculate_performance"} & set(fields)
        if fields["mode"] == "fullstatus":
            assert fields["skip_dashboard"] == "1"
        else:
            assert "skip_dashboard" not in fields


async def test_the_modes_a_tool_sends_are_its_own() -> None:
    spec_modes = {
        "sabnzbd_queue": {"queue"},
        "sabnzbd_history": {"history"},
        "sabnzbd_status": {"fullstatus", "server_stats"},
        "sabnzbd_warnings": {"warnings", "server_stats", "fullstatus"},
        "sabnzbd_categories": {"get_cats"},
    }
    for name, modes in spec_modes.items():
        _, fake = await run(name)
        assert {f["mode"] for f in fake.seen} == modes, name
    _, fake = await run("sabnzbd_transfer")
    assert {f["mode"] for f in fake.seen} == {"queue", "server_stats"}


async def test_a_tool_cannot_send_what_its_own_client_does_not_hold() -> None:
    context = FakeContext(SABNZBD, tool(SABNZBD, "sabnzbd_categories"), {"/api": FakeSab()})
    client = context.client("main")
    with pytest.raises(RequestNotAllowed):
        await client.send("queue")
    await client.aclose()


# --- sabnzbd_queue ------------------------------------------------------------------------------


async def test_the_queue_is_a_page_of_jobs_with_their_numbers_read() -> None:
    output, fake = await run("sabnzbd_queue")
    assert output.total == 6
    assert output.returned == 6
    assert output.truncated is False
    first = output.items[0]
    assert first.download == download_code.code("SABnzbd_nzo_q0001")
    assert first.name.endswith("Show.S01E01.1080p.WEB-DL<</>>")
    assert (first.category.endswith("tv<</>>"), first.state, first.priority) == (
        True,
        "Downloading",
        "Normal",
    )
    assert first.size_bytes == round(2048.25 * 1024**2)
    assert first.left_bytes == round(512.5 * 1024**2)
    assert first.progress_percent == 75
    assert first.eta_seconds == 12 * 60 + 33
    assert first.added == "2025-12-06T05:46:41Z"
    paused = output.items[1]
    assert paused.state == "Paused"
    assert paused.priority == "Low"
    assert paused.eta_seconds is None  # "0:00:00" is "unknown", not zero
    assert output.items[2].labels == ["DUPLICATE"]
    assert dict(fake.seen[0]) == {
        "mode": "queue",
        "output": "json",
        "start": "0",
        "limit": "51",
        "apikey": KEY,
    }


async def test_the_queue_reads_a_job_whose_name_is_a_link_and_shows_none_of_it() -> None:
    output, _ = await run("sabnzbd_queue")
    fetching = output.items[3]
    assert fetching.state == "Grabbing"
    assert "indexer.example.net" not in dumped(output)
    assert LINK_KEY not in dumped(output)
    assert "apikey" not in dumped(output).lower()
    assert "4471" not in dumped(output)
    assert fetching.name is not None
    assert "Trying to fetch NZB from" in fetching.name


async def test_a_password_in_a_name_or_a_field_never_shows() -> None:
    output, _ = await run("sabnzbd_queue")
    assert PASSWORD not in dumped(output)
    named = output.items[4]
    assert named.name is not None
    assert "Pack.Name" in named.name
    assert "{{" not in dumped(output)


async def test_a_job_name_that_gives_instructions_is_fenced_text() -> None:
    output, _ = await run("sabnzbd_queue")
    crafted = output.items[5].name
    assert crafted is not None
    assert crafted.startswith("<<untrusted:sabnzbd.job.name>>")
    assert crafted.endswith("<</>>")


async def test_the_queue_pages_with_limit_and_offset_and_says_when_more_are_left() -> None:
    output, fake = await run("sabnzbd_queue", arguments={"limit": 2, "offset": 1})
    assert [i.download for i in output.items] == [
        download_code.code("SABnzbd_nzo_q0002"),
        download_code.code("SABnzbd_nzo_q0003"),
    ]
    assert output.total == 6
    assert output.truncated is True
    assert fake.seen[0]["start"] == "1"
    assert fake.seen[0]["limit"] == "3"
    last, _ = await run("sabnzbd_queue", arguments={"limit": 2, "offset": 4})
    assert last.returned == 2
    assert last.truncated is False


async def test_the_queue_filters_by_category_and_checks_the_answer_fits() -> None:
    output, fake = await run("sabnzbd_queue", arguments={"category": "movies"})
    assert output.returned == 1
    assert output.total == 1
    assert fake.seen[0]["cat"] == "movies"
    with pytest.raises(ToolError, match="ignored the category"):
        await run("sabnzbd_queue", FakeSab(ignore_category=True), {"category": "movies"})


async def test_a_queue_of_a_thousand_jobs_reads_one_page() -> None:
    big = [slot(i) for i in range(1, 1001)]
    output, fake = await run("sabnzbd_queue", FakeSab(queue=big), {"limit": 500})
    assert output.returned == 500
    assert output.total == 1000
    assert output.truncated is True
    assert fake.seen[0]["limit"] == "501"


def test_the_queue_limit_and_offset_are_bounded() -> None:
    model = tool(SABNZBD, "sabnzbd_queue").input_model
    for bad in (
        {"limit": 0},
        {"limit": 501},
        {"offset": -1},
        {"offset": 1_000_001},
        {"category": ""},
        {"category": "a\nb"},
        {"name": "x"},
        {"mode": "queue"},
    ):
        with pytest.raises(ValidationError):
            model.model_validate(bad)


async def test_an_old_queue_with_missing_fields_has_none_for_them() -> None:
    bare = {"nzo_id": "SABnzbd_nzo_x", "filename": "Old.Job", "status": "Queued"}
    output, _ = await run("sabnzbd_queue", FakeSab(queue=[bare], old=True))
    job = output.items[0]
    assert job.download is None  # an id under 16 characters has no code
    assert not hasattr(job, "id")
    assert job.state == "Queued"
    assert (job.size_bytes, job.left_bytes, job.progress_percent, job.eta_seconds) == (
        None,
        None,
        None,
        None,
    )
    assert job.added is None
    assert job.labels == []
    assert job.category is None


async def test_sizes_come_from_the_text_when_the_megabytes_are_missing() -> None:
    item = slot(1)
    del item["mb"], item["mbleft"]
    item["size"], item["sizeleft"] = "1.5 GB", "512 M"
    output, _ = await run("sabnzbd_queue", FakeSab(queue=[item]))
    assert output.items[0].size_bytes == round(1.5 * 1024**3)
    assert output.items[0].left_bytes == 512 * 1024**2


async def test_text_numbers_in_the_wrong_form_are_none_not_errors() -> None:
    item = slot(
        1,
        mb="lots",
        mbleft=None,
        percentage="abc",
        timeleft="soon",
        time_added="x",
        size="big",
        sizeleft=[1],
        status=5,
        priority={"a": 1},
        labels="DUP",
    )
    output, _ = await run("sabnzbd_queue", FakeSab(queue=[item]))
    job = output.items[0]
    assert (job.size_bytes, job.left_bytes, job.progress_percent, job.eta_seconds) == (
        None,
        None,
        None,
        None,
    )
    assert job.state is None
    assert job.priority is None
    assert job.added is None
    assert job.labels == []


async def test_a_slot_that_is_not_an_object_is_skipped() -> None:
    output, _ = await run("sabnzbd_queue", FakeSab(queue=[slot(1), "x", None, 5]))  # type: ignore[list-item]
    assert output.returned == 1


# --- sabnzbd_history ----------------------------------------------------------------------------

HISTORY = [
    hist(1),
    failed(2),
    hist(3, name=LINK, status="Failed", url=LINK, fail_message=f"Fetch of {LINK} failed"),
    hist(
        4,
        name=f"Name{{{{{PASSWORD}}}}}",
        password=PASSWORD,
        status="Failed",
        fail_message=f"Wrong password {PASSWORD}",
    ),
    hist(5, status="Extracting", completed=1765100001),
]


async def test_the_history_reads_each_jobs_numbers_and_leaves_the_rest() -> None:
    output, fake = await run("sabnzbd_history", FakeSab(history=HISTORY))
    assert output.total == 5
    assert output.returned == 5
    done = output.items[0]
    assert done.download == download_code.code("SABnzbd_nzo_h0001")
    assert done.state == "Completed"
    assert done.size_bytes == 4_294_967_296
    assert (done.download_seconds, done.postprocess_seconds) == (410, 35)
    assert done.completed == "2025-12-07T09:32:20Z"
    assert done.error is None
    assert fake.seen[0]["limit"] == "51"
    assert fake.seen[0]["start"] == "0"
    shown = dumped(output)
    for never in ("/data/", "notify.py", "someone@example.com", "d41d8cd9", ".nzb"):
        assert never not in shown


async def test_a_failed_jobs_name_reads_without_its_link_and_none_of_it_shows() -> None:
    output, _ = await run("sabnzbd_history", FakeSab(history=HISTORY))
    named = output.items[1]
    assert named.name == "<<untrusted:sabnzbd.job.name>>Show.S02E02.720p<</>>"
    assert named.state == "Failed"
    shown = dumped(output)
    for link_part in (LINK, LINK_KEY, "indexer.example.net", "4471", "apikey", "t=get", "https://"):
        assert link_part not in shown, link_part
    # A name that is only the link has no name left.
    assert output.items[2].name is None
    assert output.items[2].error is not None
    assert "failed" in output.items[2].error
    assert "indexer" not in output.items[2].error


async def test_a_password_in_a_history_name_or_message_never_shows() -> None:
    output, _ = await run("sabnzbd_history", FakeSab(history=HISTORY))
    assert PASSWORD not in dumped(output)
    assert output.items[3].name is not None
    assert "Name" in output.items[3].name
    assert output.items[3].error is not None
    assert "Wrong password" in output.items[3].error


async def test_the_history_url_is_masked_wherever_it_stands_in_the_answer() -> None:
    # The link is not in the name here, but SABnzbd's own message names the host and key.
    item = failed(7)
    item["name"] = "Plain.Name"
    item["fail_message"] = f"Server answered for indexer.example.net with key {LINK_KEY}"
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    shown = dumped(output)
    assert LINK_KEY not in shown
    assert "indexer.example.net" not in shown


async def test_a_name_that_holds_a_link_in_a_queue_and_a_history_is_cut_the_same() -> None:
    assert split_name("Show - https://x.example/a?apikey=AAAA1111BBBB2222")[0] == "Show"
    assert (
        split_name("Trying to fetch NZB from http://x.example/a")[0] == "Trying to fetch NZB from"
    )
    assert split_name("https://x.example/a")[0] == ""
    assert split_name("Pack{{pw one}}")[:1] == ("Pack",)
    assert split_name("Pack{{pw one}}")[2] == ["pw one"]
    assert split_name("Pack{{open")[0] == "Pack"
    assert split_name("Pack{{open")[2] == ["open"]
    assert split_name("Pack password=hunter22")[0] == "Pack"
    assert split_name("Pack password=hunter22")[2] == ["hunter22"]
    assert split_name("Plain Name") == ("Plain Name", [], [])
    # SABnzbd reads from the first ``{{`` to the last ``}}`` (``scan_password``).
    assert split_name("A{{x}}B{{y}}")[0] == "A"
    assert split_name("A{{x}}B{{y}}")[2] == ["x}}B{{y"]
    assert split_name("Pack{{ab}}cd}}") == ("Pack", [], ["ab}}cd"])
    assert split_name("ftp://h/p")[1] == ["ftp://h/p"]


async def test_the_history_pages_and_says_how_many_there_are() -> None:
    rows = [hist(i) for i in range(1, 31)]
    output, fake = await run("sabnzbd_history", FakeSab(history=rows), {"limit": 10, "offset": 20})
    assert output.returned == 10
    assert output.total == 30
    assert output.truncated is False
    assert (fake.seen[0]["start"], fake.seen[0]["limit"]) == ("20", "11")
    again, _ = await run("sabnzbd_history", FakeSab(history=rows), {"limit": 10})
    assert again.truncated is True
    assert again.total == 30


async def test_failed_only_and_category_are_sent_and_the_answer_is_checked() -> None:
    rows = [hist(1), failed(2), failed(3), hist(4, category="tv", status="Failed")]
    output, fake = await run(
        "sabnzbd_history", FakeSab(history=rows), {"failed_only": True, "category": "tv"}
    )
    assert fake.seen[0]["failed_only"] == "1"
    assert fake.seen[0]["cat"] == "tv"
    assert {i.state for i in output.items} == {"Failed"}
    assert output.total == 3
    _plain, fake2 = await run("sabnzbd_history", FakeSab(history=rows))
    assert "failed_only" not in fake2.seen[0]
    assert "cat" not in fake2.seen[0]
    with pytest.raises(ToolError, match="ignored the category"):
        await run(
            "sabnzbd_history", FakeSab(history=rows, ignore_category=True), {"category": "tv"}
        )


async def test_the_total_counts_jobs_in_post_processing_and_an_error_count_is_unknown() -> None:
    output, _ = await run("sabnzbd_history", FakeSab(history=[hist(1)], postproc=2))
    assert output.total == 3
    errored = FakeSab(history=[hist(1)])
    original = errored._history

    def broken(fields: Mapping[str, str]) -> dict[str, Any]:
        data = original(fields)
        data["history"]["noofslots"] = -1
        return data

    errored._history = broken  # type: ignore[method-assign]
    output, _ = await run("sabnzbd_history", errored)
    assert output.total is None
    assert output.returned == 1


async def test_history_false_is_an_unexpected_answer() -> None:
    fake = FakeSab()
    fake._history = lambda fields: {"history": False}  # type: ignore[method-assign]
    with pytest.raises(ToolError, match="not in the expected shape"):
        await run("sabnzbd_history", fake)


async def test_the_history_of_old_sabnzbd_has_no_postprocessing_count_and_reads() -> None:
    output, _ = await run("sabnzbd_history", FakeSab(old=True))
    assert output.returned == 5


async def test_a_history_of_five_hundred_failed_jobs_with_links_is_masked_whole() -> None:
    rows = [failed(i) for i in range(1, 501)]
    output, fake = await run("sabnzbd_history", FakeSab(history=rows), {"limit": 500})
    assert output.returned == 500
    assert output.note is None
    assert LINK_KEY not in dumped(output)
    assert "indexer.example.net" not in dumped(output)
    assert fake.seen[0]["limit"] == "501"


async def test_a_name_too_long_to_mask_hides_every_name_and_says_so() -> None:
    rows = [hist(1), hist(2, name="x" * 5000)]
    output, _ = await run("sabnzbd_history", FakeSab(history=rows))
    assert output.note is not None
    assert "hidden" in output.note
    assert all("[REDACTED]" in (i.name or "") for i in output.items)
    assert output.items[0].state == "Completed"
    assert output.items[0].size_bytes is not None


async def test_more_values_than_one_call_can_mask_hide_every_name() -> None:
    rows = [failed(i, nzb_name="x") for i in range(1, 11)]
    for row in rows:
        row["url"] = "https://i.example/api?apikey=" + "k" * 600
    output, _ = await run("sabnzbd_history", FakeSab(history=rows))
    assert output.note is not None
    assert "k" * 20 not in dumped(output)


# --- sabnzbd_transfer ---------------------------------------------------------------------------


async def test_transfer_reads_speed_limit_queue_disk_and_servers() -> None:
    output, fake = await run("sabnzbd_transfer")
    assert output.paused is False
    assert output.paused_because is None
    assert output.download_speed == 2048 * 1024
    assert output.download_limit is None  # speedlimit_abs "0": none, whatever speedlimit says
    assert output.queued_jobs == 6
    assert output.queue_size_bytes == round(6144.75 * 1024**2)
    assert output.queue_left_bytes == round(1536.5 * 1024**2)
    assert output.eta_seconds == 12 * 60 + 33
    assert output.free_bytes == round(812.4 * 1024**3)
    assert output.total_bytes == 1000 * 1024**3
    assert output.complete_free_bytes == 1500 * 1024**3
    assert output.complete_total_bytes == 2000 * 1024**3
    assert output.quota_bytes is None
    assert output.quota_left_bytes is None
    assert output.warnings == 2
    assert output.downloaded_total_bytes == 11 * 1024**3
    assert [f["mode"] for f in fake.seen] == ["queue", "server_stats"]
    assert fake.seen[0]["limit"] == "1"


async def test_the_servers_are_numbered_and_a_host_name_is_masked() -> None:
    output, _ = await run("sabnzbd_transfer")
    assert [s.number for s in output.servers] == [1, 2, 3]
    names = [s.name for s in output.servers]
    assert names[0] is not None
    assert "[REDACTED" in names[0]
    for name in names:
        assert name is not None
        assert "[REDACTED" in name
    for never in ("provideone", "providetwo", "backupnews", "Provider One"):
        assert never not in dumped(output)
    first = output.servers[0]
    assert first.downloaded_total_bytes == 10 * 1024**3
    assert (first.articles_tried, first.articles_failed) == (1000, 10)
    assert output.servers[1].articles_tried == 0


@pytest.mark.parametrize(
    ("fake", "because", "asked_history"),
    [
        (FakeSab(paused=True, paused_all=True), "all_activity", False),
        (FakeSab(paused=True, pause_int="12:05"), "timer", False),
        (FakeSab(paused=True, have_quota=True, left_quota="0 B"), "quota", False),
        (FakeSab(paused=True, postproc=2), "post_processing_or_manual", True),
        (FakeSab(paused=True, postproc=0), "manual_or_schedule", True),
        (FakeSab(paused=True, old=True), "unknown", True),
        (FakeSab(paused=False, postproc=3), None, False),
    ],
)
async def test_paused_says_which_kind_of_pause_it_is(
    fake: FakeSab, because: str | None, asked_history: bool
) -> None:
    output, fake = await run("sabnzbd_transfer", fake)
    assert output.paused_because == because
    assert ("history" in {f["mode"] for f in fake.seen}) is asked_history


async def test_a_timer_and_the_jobs_in_post_processing_are_given() -> None:
    timed, _ = await run("sabnzbd_transfer", FakeSab(paused=True, pause_int="12:05"))
    assert timed.resumes_in_seconds == 12 * 60 + 5
    waiting, fake = await run("sabnzbd_transfer", FakeSab(paused=True, postproc=2))
    assert waiting.post_processing_jobs == 2
    history = [f for f in fake.seen if f["mode"] == "history"]
    assert [(f["limit"], "start" in f) for f in history] == [("1", False)]


async def test_a_quota_is_read_from_its_text() -> None:
    output, _ = await run("sabnzbd_transfer", FakeSab(have_quota=True, left_quota="250.5 GB"))
    assert output.quota_bytes == 1024**4
    assert output.quota_left_bytes == round(250.5 * 1024**3)


async def test_transfer_with_a_missing_header_is_null_not_an_error() -> None:
    fake = FakeSab()
    fake._header = lambda: {"paused": False}  # type: ignore[method-assign]
    output, _ = await run("sabnzbd_transfer", fake)
    assert output.paused is False
    assert output.download_speed is None
    assert output.free_bytes is None
    assert output.queued_jobs is None
    assert output.eta_seconds is None


# --- sabnzbd_status -----------------------------------------------------------------------------


async def test_status_lists_each_server_numbered_with_no_address_or_folder() -> None:
    output, fake = await run("sabnzbd_status")
    assert output.version == "5.2.0"
    assert output.returned == 2
    one, two = output.servers
    assert (one.number, two.number) == (1, 2)
    assert (one.active, one.connections_active, one.connections_total) == (True, 8, 20)
    assert (one.ssl, one.priority, one.optional) == (True, 0, False)
    assert one.download_speed == round(1.5 * 1024**2)
    assert (two.active, two.ssl, two.optional, two.connections_active) == (False, False, True, 0)
    assert fake.seen == [
        {"mode": "fullstatus", "output": "json", "skip_dashboard": "1", "apikey": KEY},
        {"mode": "server_stats", "output": "json", "apikey": KEY},
    ]


async def test_status_shows_nothing_a_server_or_a_folder_would_tell() -> None:
    output, _ = await run("sabnzbd_status")
    shown = dumped(output)
    for never in (
        "provider-one",
        "provider-two",
        "Provider One",
        "Provider Two",
        "provideone",
        "providetwo",
        "203.0.113",
        "edge1",
        "/config",
        "/data",
        "secret.part",
        "TLS_AES",
        "sabnzbd.ini",
        "192.0.2",
    ):
        assert never not in shown, never
    assert output.servers[0].warning is not None
    assert "Cannot connect" in output.servers[0].warning
    assert output.servers[0].name is not None
    assert "[REDACTED" in output.servers[0].name


async def test_a_server_warning_that_names_another_servers_host_is_masked_too() -> None:
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[1]["serverwarning"] = "Fell back from Provider One"
    output, _ = await run("sabnzbd_status", FakeSab(full=rows))
    assert "provider-one" not in dumped(output)


async def test_status_with_no_servers_and_a_missing_version_reads() -> None:
    fake = FakeSab(full=[])
    fake._fullstatus = lambda fields: {"status": {}}  # type: ignore[method-assign]
    output, _ = await run("sabnzbd_status", fake)
    assert output.servers == []
    assert output.version is None


# --- the work a history page does (#519) -------------------------------------------------------


def unique_failed(tag: str, count: int) -> list[dict[str, Any]]:
    """Failed link fetches, each with a link and a key of its own, as a real history has."""
    rows = []
    for n in range(count):
        link = f"https://indexer{tag}{n}.example.net/api?t=get&id={n}&apikey=FAKE{tag}{n:05d}abcdef"
        rows.append(
            hist(
                n,
                name=f"Show.S02E{n:02d}.720p - {link}",
                status="Failed",
                url=link,
                fail_message=f"URL Fetching failed; HTTP 404: Not Found {link}",
                nzo_id=f"SABnzbd_nzo_{tag}{n:05d}",
            )
        )
    return rows


async def history_work(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], limit: int
) -> tuple[int, int]:
    """(maskers built, values written out in their forms) for one history call: work, not time."""
    built: list[int] = []
    forms: list[int] = []
    real_init = masker.Masker.__init__
    real_forms = redact.written_forms

    def counted_init(self: masker.Masker, *args: Any, **more: Any) -> None:
        built.append(1)
        real_init(self, *args, **more)

    def counted_forms(value: str) -> frozenset[str]:
        forms.append(1)
        return real_forms(value)

    monkeypatch.setattr(masker.Masker, "__init__", counted_init)
    monkeypatch.setattr("mcparr.safety.masker.written_forms", counted_forms)
    output, _ = await run("sabnzbd_history", FakeSab(history=rows), {"limit": limit})
    assert output.returned == min(limit, len(rows))
    assert output.note is None
    return len(built), len(forms)


async def test_a_history_page_builds_one_masker_and_its_work_grows_with_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cost of #519 was a masker, or the forms of a value, made again for each job. One
    masker is built for the page, and each link a row holds is written out in its forms a
    fixed number of times, so twice the rows is twice the work and no more."""
    small_built, small_forms = await history_work(monkeypatch, unique_failed("a", 16), 50)
    large_built, large_forms = await history_work(monkeypatch, unique_failed("b", 32), 50)
    assert small_built == large_built == 1
    assert small_forms > 0
    assert large_forms <= 2 * small_forms
    # A finished download holds no link, so it declares nothing to write out.
    _, finished_forms = await history_work(monkeypatch, [hist(n) for n in range(50)], 50)
    assert finished_forms == 0


# --- sabnzbd_warnings ---------------------------------------------------------------------------


async def test_warnings_are_newest_first_from_the_hours_asked_and_leave_the_origin() -> None:
    entries = [
        recent("old one", ago=3 * 86400),
        recent("first", level="ERROR", ago=7200),
        recent("second", ago=60),
    ]
    output, fake = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    assert [e.text.split(">>")[1].split("<<")[0] for e in output.items] == ["second", "first"]
    assert [e.level for e in output.items] == ["WARNING", "ERROR"]
    assert output.total == 2
    assert output.truncated is False
    assert "newswrapper" not in dumped(output)
    assert {f["mode"] for f in fake.seen} == {"warnings", "server_stats", "fullstatus"}
    wide, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries), {"since_hours": 100})
    assert wide.total == 3
    few, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries), {"limit": 1})
    assert few.returned == 1
    assert few.truncated is True
    assert few.total == 2


async def test_warnings_page_by_offset_from_the_whole_list_the_app_gave() -> None:
    entries = [recent(f"warn {n}", ago=60 + n) for n in range(5)]
    first, fake = await run("sabnzbd_warnings", FakeSab(warnings=entries), {"limit": 2})
    second, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries), {"limit": 2, "offset": 2})
    last, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries), {"limit": 2, "offset": 4})
    past, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries), {"limit": 2, "offset": 9})

    def texts(output: Any) -> list[str]:
        return [e.text.split(">>")[1].split("<<")[0] for e in output.items]

    assert texts(first) == ["warn 0", "warn 1"]
    assert texts(second) == ["warn 2", "warn 3"]
    assert texts(last) == ["warn 4"]
    assert (first.truncated, second.truncated, last.truncated) == (True, True, False)
    assert past.items == []
    assert past.truncated is False
    assert {first.total, second.total, last.total, past.total} == {5}
    # The app's mode takes no start or limit: nothing of the page is asked of it.
    assert not {k for f in fake.seen for k in f} & {"start", "limit", "offset"}


async def test_a_warning_that_names_a_news_server_has_the_name_masked() -> None:
    entries = [recent("Server Provider One has timeouts"), recent("Server provideone is slow")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    # The display name of fullstatus and the config keyword of server_stats are two strings,
    # never matched to each other: each one is hidden by its own.
    assert "Provider One" not in dumped(output)
    assert "provideone" not in dumped(output)
    assert "timeouts" in dumped(output)
    assert "slow" in dumped(output)


async def test_the_two_names_of_a_server_are_never_joined() -> None:
    transfer, _ = await run("sabnzbd_transfer")
    status, _ = await run("sabnzbd_status")
    shown = dumped(transfer) + dumped(status)
    for name in ("provideone", "providetwo", "Provider One", "Provider Two"):
        assert name not in shown
    assert [s.number for s in transfer.servers] == [1, 2, 3]
    assert [s.number for s in status.servers] == [1, 2]


async def test_warnings_hold_a_link_key_and_traceback_and_show_only_a_masked_message() -> None:
    entries = [recent(f"Fetch {LINK} failed\nTraceback (most recent call last):\n  File x")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    assert LINK_KEY not in dumped(output)


async def test_a_warning_with_odd_fields_reads() -> None:
    entries = [{"type": ["x"], "text": 5, "time": "x"}, "text", None, recent("ok")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))  # type: ignore[arg-type]
    assert output.returned == 1


def test_since_hours_is_bounded() -> None:
    model = tool(SABNZBD, "sabnzbd_warnings").input_model
    for bad in ({"since_hours": 0}, {"since_hours": 721}, {"name": "clear"}):
        with pytest.raises(ValidationError):
            model.model_validate(bad)


# --- sabnzbd_categories -------------------------------------------------------------------------


async def test_categories_are_names_only() -> None:
    output, fake = await run("sabnzbd_categories")
    assert [c.split(">>")[1].split("<<")[0] for c in output.categories] == ["*", "movies", "tv"]
    assert fake.seen[0]["mode"] == "get_cats"


# --- errors ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [t.name for t in SABNZBD.tools])
@pytest.mark.parametrize("error", ["API Key Incorrect", "API Key Required"])
async def test_http_200_with_status_false_is_an_error_naming_the_key(name: str, error: str) -> None:
    body = json.dumps({"status": False, "error": error}).encode()
    with pytest.raises(ToolError, match="key was refused") as caught:
        await call(SABNZBD, name, {"/api": lambda r: httpx.Response(200, content=body)})
    assert KEY not in str(caught.value)
    assert error not in str(caught.value)


async def test_any_other_error_with_status_false_is_a_fixed_message() -> None:
    body = json.dumps({"status": False, "error": f"boom {LINK} {KEY}"}).encode()
    with pytest.raises(ToolError, match="answered with an error") as caught:
        await call(SABNZBD, "sabnzbd_queue", {"/api": lambda r: httpx.Response(200, content=body)})
    assert LINK not in str(caught.value)
    assert KEY not in str(caught.value)


@pytest.mark.parametrize("name", [t.name for t in SABNZBD.tools])
async def test_a_wrong_key_through_the_app_is_refused(name: str) -> None:
    with pytest.raises(ToolError, match="key was refused"):
        await call(
            SABNZBD, name, {"/api": FakeSab()}, credentials={"api_key": "fake-wrong-key-0000"}
        )


@pytest.mark.parametrize("status", [404, 500, 502])
async def test_an_http_error_is_a_service_error_with_no_body_in_it(status: int) -> None:
    body = f"<html>{KEY} {LINK}</html>".encode()
    with pytest.raises(ServiceError) as caught:
        await call(
            SABNZBD, "sabnzbd_queue", {"/api": lambda r: httpx.Response(status, content=body)}
        )
    assert str(status) in str(caught.value)
    assert KEY not in str(caught.value)
    assert LINK not in str(caught.value)


async def test_an_app_that_is_down_is_a_service_error() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(ServiceError, match="unreachable"):
        await call(SABNZBD, "sabnzbd_queue", {"/api": down})


@pytest.mark.parametrize("body", [b"", b"<html>", b"[]", b"5", b"null", b'"x"', b"{"])
async def test_an_answer_that_is_not_the_json_object_is_a_clear_message(body: bytes) -> None:
    with pytest.raises(ToolError, match=r"not JSON|expected shape"):
        await call(SABNZBD, "sabnzbd_queue", {"/api": lambda r: httpx.Response(200, content=body)})


@pytest.mark.parametrize(
    "body",
    [{}, {"queue": "x"}, {"queue": []}, {"queue": None}, {"history": {}}],
)
async def test_an_answer_without_its_section_is_a_clear_message(body: dict[str, Any]) -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(SABNZBD, "sabnzbd_queue", {"/api": lambda r: httpx.Response(200, json=body)})


async def test_an_unknown_instance_is_refused() -> None:
    with pytest.raises(ToolError, match="no enabled sabnzbd instance"):
        await call(SABNZBD, "sabnzbd_queue", {"/api": FakeSab()}, {"instance": "other"})


# --- the status check -----------------------------------------------------------------------------


def client_for(fake: FakeSab, key: str = FAKE_KEY) -> ServiceClient:
    return ServiceClient(
        "main",
        BASE,
        SABNZBD.narrowed(SABNZBD.probe_requests),
        body_credentials=sab.body_credentials({"api_key": key}),
        transport=httpx.MockTransport(fake),
    )


async def test_the_probe_reads_the_version_and_then_a_read_that_needs_the_key() -> None:
    fake = FakeSab()
    result = await probe(client_for(fake))
    assert result.version == "5.2.0"
    assert result.problem is None
    assert [(f["mode"], "apikey" in f) for f in fake.seen] == [("version", False), ("queue", True)]
    assert fake.seen[1]["limit"] == "1"


async def test_the_probe_says_the_key_is_wrong_though_version_answered() -> None:
    result = await probe(client_for(FakeSab(), key="fake-wrong-key-0000"))
    assert result.version == "5.2.0"
    assert result.problem is not None
    assert "key was refused" in result.problem


async def test_the_probe_of_an_old_version_reads() -> None:
    result = await probe(client_for(FakeSab(old=True)))
    assert result.version == "3.7.2"
    assert result.problem is None


def test_the_probe_holds_only_the_version_and_the_queue() -> None:
    assert {r.name for r in SABNZBD.narrowed(SABNZBD.probe_requests).rules} == {"version", "queue"}


# --- what the kind declares -----------------------------------------------------------------------


def test_the_kind_declares_the_values_its_text_can_hold() -> None:
    from mcparr.masking_policy import ValueKind as V

    assert SABNZBD.values == {V.ADDRESS, V.EMAIL, V.USER_NAME, V.FILE_PATH}


async def test_the_password_field_is_masked_in_a_message_though_the_name_has_none() -> None:
    item = hist(1, status="Failed", password="Zx9-pass-word", name="Plain.Name")
    item["fail_message"] = "Wrong password Zx9-pass-word for the archive"
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    assert "Zx9-pass-word" not in dumped(output)
    assert output.items[0].error is not None
    assert "archive" in output.items[0].error


async def test_a_link_with_no_scheme_is_cut_from_the_name_and_masked_in_the_message() -> None:
    bare = "idx.example.net/getnzb/k1?apikey=ZZZ0123456789"
    item = hist(1, status="Failed", name=f"Show.S03E01 - {bare}", url=bare)
    item["fail_message"] = f"Could not fetch {bare}"
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    shown = dumped(output)
    for never in ("idx.example.net", "ZZZ0123456789", "getnzb"):
        assert never not in shown
    assert output.items[0].name == "<<untrusted:sabnzbd.job.name>>Show.S03E01<</>>"


async def test_a_servers_canonical_name_and_address_are_masked_in_what_it_reports() -> None:
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[0]["serveripaddress"] = "3405803796"
    rows[0]["serverwarning"] = "Via edge1.provider-one.example at 3405803796 timed out"
    output, _ = await run("sabnzbd_status", FakeSab(full=rows))
    shown = dumped(output)
    assert "edge1" not in shown
    assert "3405803796" not in shown
    assert "timed out" in shown


async def test_a_link_in_a_message_that_is_not_the_jobs_own_is_left_out_whole() -> None:
    other = "https://other.example.org/api?id=99&apikey=ABCD1234EFGH5678"
    item = hist(1, status="Failed", fail_message=f"Mirror {other} said no")
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    shown = dumped(output)
    for never in ("other.example.org", "id=99", "ABCD1234EFGH5678", "https://"):
        assert never not in shown
    assert output.items[0].error == "<<untrusted:sabnzbd.job.error>>Mirror [link] said no<</>>"
    warned, _ = await run("sabnzbd_warnings", FakeSab(warnings=[recent(f"Fetch {other} failed")]))
    assert "id=99" not in dumped(warned)
    assert "[link]" in dumped(warned)
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[0]["servererror"] = f"See {other}"
    status, _ = await run("sabnzbd_status", FakeSab(full=rows))
    assert "id=99" not in dumped(status)


# --- the word Activity records for a failure -----------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("name", [t.name for t in SABNZBD.tools])
async def test_a_403_in_plain_text_says_the_key_was_refused(name: str, status: int) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, content=b"API Key Incorrect", headers={"content-type": "text/plain"}
        )

    with pytest.raises(ToolError, match="key was refused") as caught:
        await call(SABNZBD, name, {"/api": answer})
    assert reasons.of(caught.value) == reasons.REFUSED
    assert "Incorrect" not in str(caught.value)


async def test_a_running_5_2_answers_a_wrong_key_with_403_and_plain_text() -> None:
    fake = FakeSab()
    with pytest.raises(ToolError) as caught:
        await call(
            SABNZBD, "sabnzbd_queue", {"/api": fake}, credentials={"api_key": "fake-wrong-key-0000"}
        )
    assert reasons.of(caught.value) == reasons.REFUSED
    assert len(fake.seen) == 1


@pytest.mark.parametrize("said", ["API Key Incorrect", "API Key Required"])
async def test_an_old_release_refuses_a_key_with_status_false_and_the_same_word(said: str) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": False, "error": said})

    with pytest.raises(ToolError, match="key was refused") as caught:
        await call(SABNZBD, "sabnzbd_queue", {"/api": answer})
    assert reasons.of(caught.value) == reasons.REFUSED


async def test_any_other_status_false_is_an_app_error_that_shows_none_of_its_text() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": False, "error": f"boom {LINK}"})

    with pytest.raises(ToolError) as caught:
        await call(SABNZBD, "sabnzbd_queue", {"/api": answer})
    assert reasons.of(caught.value) == reasons.APP_ERROR
    assert "boom" not in str(caught.value)
    assert LINK not in str(caught.value)


@pytest.mark.parametrize("body", [[], "text", None, {"queue": []}, {"queue": "x"}])
async def test_an_answer_of_another_shape_is_an_unexpected_answer(body: object) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(ToolError) as caught:
        await call(SABNZBD, "sabnzbd_queue", {"/api": answer})
    assert reasons.of(caught.value) == reasons.UNEXPECTED_ANSWER


async def test_an_answer_that_is_not_json_is_an_unexpected_answer() -> None:
    with pytest.raises(ToolError) as caught:
        await call(SABNZBD, "sabnzbd_queue", {"/api": lambda r: httpx.Response(200, text="<html>")})
    assert reasons.of(caught.value) == reasons.UNEXPECTED_ANSWER


async def test_an_ignored_category_is_an_unexpected_answer_not_bad_arguments() -> None:
    with pytest.raises(ToolError) as caught:
        await call(
            SABNZBD,
            "sabnzbd_queue",
            {"/api": FakeSab(ignore_category=True)},
            arguments={"category": "movies"},
        )
    assert reasons.of(caught.value) == reasons.UNEXPECTED_ANSWER


async def test_an_unknown_instance_and_a_missing_name_keep_their_words() -> None:
    with pytest.raises(ToolError) as caught:
        await call(SABNZBD, "sabnzbd_queue", {"/api": FakeSab()}, arguments={"instance": "nope"})
    assert reasons.of(caught.value) == reasons.UNKNOWN_INSTANCE


async def test_a_speed_limit_is_read_from_speedlimit_abs_alone() -> None:
    free, _ = await run("sabnzbd_transfer", FakeSab(limit_abs="1048576"))
    assert free.download_limit == 1048576
    none, _ = await run("sabnzbd_transfer", FakeSab(limit_abs="0"))
    assert none.download_limit is None


# --- review fixes ---------------------------------------------------------------------------------


@pytest.mark.parametrize("left", ["-3.4 MB", "-0.01 B", "0 B", "0"])
async def test_a_spent_quota_that_ends_below_zero_is_a_pause_by_quota(left: str) -> None:
    fake = FakeSab(paused=True, have_quota=True, left_quota=left)
    output, fake = await run("sabnzbd_transfer", fake)
    assert output.paused_because == "quota"
    assert output.quota_left_bytes == 0
    assert output.quota_bytes is not None
    assert [f["mode"] for f in fake.seen] == ["queue", "server_stats"]


async def test_a_quota_with_room_left_is_not_a_pause_by_quota() -> None:
    fake = FakeSab(paused=True, have_quota=True, left_quota="12.5 GB", postproc=0)
    output, _ = await run("sabnzbd_transfer", fake)
    assert output.paused_because == "manual_or_schedule"
    assert output.quota_left_bytes == round(12.5 * 1024**3)


_HOST_SENTENCES = [
    "Cannot connect to server news.realhost.example [Connection refused]",
    "Too many connections to server news.realhost.example [Max connections]",
    "Failed login for server news.realhost.example [Wrong login]",
    "Login from too many different IP addresses to server news.realhost.example [x] - "
    "https://sabnzbd.org/multiple-adresses",
    "Server news.realhost.example will be ignored for 10 minutes",
    "Server news.realhost.example reported: 502 go away",
    "Server news.realhost.example uses an untrusted certificate [bad]",
    "Failed to connect: timed out 4@news.realhost.example:563 (edge.realhost.example)",
    "Failed to connect: timed out news.realhost.example:563 (edge.realhost.example)",
    "4@news.realhost.example: Received unknown status code 403 for article <a@b>",
]


@pytest.mark.parametrize("sentence", _HOST_SENTENCES)
async def test_a_warning_that_holds_a_servers_real_host_hides_it(sentence: str) -> None:
    # The host is neither the config keyword nor the display name of any server.
    entries = [recent(f"{sentence}; again, {sentence}")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    shown = dumped(output)
    assert "realhost" not in shown


@pytest.mark.parametrize("sentence", _HOST_SENTENCES)
async def test_a_servers_complaint_in_status_hides_its_real_host(sentence: str) -> None:
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[0]["serverwarning"] = sentence
    rows[1]["servererror"] = f"Later: news.realhost.example is back ({sentence})"
    output, _ = await run("sabnzbd_status", FakeSab(full=rows))
    assert "realhost" not in dumped(output)


async def test_a_warning_keeps_what_the_sentence_says_besides_the_host() -> None:
    entries = [recent("Server news.realhost.example will be ignored for 10 minutes")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    assert output.items[0].text is not None
    assert "will be ignored for 10 minutes" in output.items[0].text


async def test_a_traceback_in_a_warning_is_cut_to_its_first_line() -> None:
    trace = (
        "Fatal error in the downloader\nTraceback (most recent call last):\n"
        '  File "/opt/sabnzbd/sabnzbd/downloader.py", line 12, in run\n    x()\n'
        '  File "/home/someone/private/plugin.py", line 3, in x\nValueError: bad'
    )
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=[recent(trace)]))
    shown = dumped(output)
    assert "Fatal error in the downloader" in shown
    for never in ("/opt/sabnzbd", "/home/someone", "plugin.py", "ValueError", "Traceback"):
        assert never not in shown


@pytest.mark.parametrize("status", ["Extracting", "Verifying", "Repairing", "Running", "Queued"])
async def test_a_job_in_post_processing_has_no_completed_time_and_no_post_processing_time(
    status: str,
) -> None:
    item = hist(1, status=status, completed=1765100000, postproc_time=0)
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    assert output.items[0].completed is None
    assert output.items[0].postprocess_seconds is None


@pytest.mark.parametrize("status", ["Completed", "Failed"])
async def test_a_finished_job_has_its_completed_time_and_post_processing_time(
    status: str,
) -> None:
    item = hist(1, status=status, completed=1765100000, postproc_time=42)
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    assert output.items[0].completed == "2025-12-07T09:33:20Z"
    assert output.items[0].postprocess_seconds == 42


async def test_the_numbers_of_the_two_tools_are_said_not_to_be_the_same_server() -> None:
    from mcparr.kinds.sabnzbd import ServerState, ServerTraffic

    traffic = ServerTraffic.model_fields["number"].description or ""
    state = ServerState.model_fields["number"].description or ""
    assert "sabnzbd_status" in traffic
    assert "sabnzbd_transfer" in state
    assert "not the same server" in traffic
    assert "not the same server" in state
    descriptions = {t.name: t.description for t in SABNZBD.tools}
    assert "sabnzbd_status" in descriptions["sabnzbd_transfer"]
    assert "sabnzbd_transfer" in descriptions["sabnzbd_status"]


async def test_a_403_with_no_body_names_both_the_key_and_the_host_check() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"")

    with pytest.raises(ToolError, match="host_whitelist") as caught:
        await call(SABNZBD, "sabnzbd_queue", {"/api": answer})
    assert "key was refused" in str(caught.value)
    assert reasons.of(caught.value) == reasons.REFUSED


async def test_the_article_counts_name_their_period() -> None:
    from mcparr.kinds.sabnzbd import ServerTraffic

    tried = ServerTraffic.model_fields["articles_tried"].description or ""
    assert "every day" in tried
    assert "not a day" in tried
    output, _ = await run("sabnzbd_transfer")
    assert (output.servers[0].articles_tried, output.servers[0].articles_failed) == (1000, 10)


async def test_a_queue_jobs_password_field_is_masked_wherever_the_text_holds_it() -> None:
    item = slot(1, filename="Plain.Name Zx9-pass-word more", password="Zx9-pass-word")
    output, _ = await run("sabnzbd_queue", FakeSab(queue=[item]))
    assert "Zx9-pass-word" not in dumped(output)
    assert output.items[0].name is not None
    assert "Plain.Name" in output.items[0].name


async def test_a_history_failure_message_declares_the_link_it_holds() -> None:
    item = hist(
        1,
        status="Failed",
        name="Show.S01.tok3n9zQQ.Extra",
        url="",
        url_info="",
        fail_message="Fetch failed: https://idx.example.net/get?apikey=tok3n9zQQ&id=7",
    )
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    assert "tok3n9zQQ" not in dumped(output)
    assert "Show.S01" in dumped(output)


async def test_a_history_failure_message_declares_the_host_of_a_server_sentence() -> None:
    item = hist(
        1,
        status="Failed",
        name="Retry.via.news.realhost.example.now",
        fail_message="Cannot connect to server news.realhost.example [refused]",
    )
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    assert "realhost" not in dumped(output)


# --- a translated SABnzbd ------------------------------------------------------------------------

# The nine sentences of SABnzbd that hold a news server's host, written in my own words in three
# languages (German, French and Russian, the last in Cyrillic): no pattern of the kind knows them.
_H = "news.realhost.example"
_TRANSLATED = [
    # German
    f"Verbindung zum Server {_H} fehlgeschlagen [abgelehnt]",
    f"Zu viele Verbindungen zu {_H} [Limit]",
    f"Anmeldung bei {_H} gescheitert [falsches Passwort]",
    f"Anmeldung von zu vielen Adressen bei {_H} [x]",
    f"{_H} wird 10 Minuten lang uebergangen",
    f"{_H} meldet: 502 geht nicht",
    f"Zertifikat von {_H} nicht vertrauenswuerdig [x]",
    f"Verbinden gescheitert: Zeitueberschreitung 4@{_H}:563 (edge.realhost.example)",
    f"4@{_H}: Unbekannter Statuscode 403 fuer Artikel <a@b>",
    # French
    f"Impossible de joindre le serveur {_H} [refuse]",
    f"Trop de connexions vers {_H} [limite]",
    f"Echec de connexion au serveur {_H} [mauvais mot de passe]",
    f"Le serveur {_H} sera ignore pendant 10 minutes",
    f"Le serveur {_H} repond : 502 non",
    f"Certificat du serveur {_H} non fiable [x]",
    f"Connexion impossible : delai depasse 4@{_H}:563 (edge.realhost.example)",
    f"Le serveur ({_H}) a repondu, voir '{_H}:563' et \"{_H}\"",
    # Russian, in Cyrillic
    f"Не удалось подключиться к серверу {_H} [отказ]",  # noqa: RUF001
    f"Слишком много соединений с {_H} [лимит]",  # noqa: RUF001
    f"Ошибка входа на сервер {_H} [неверный пароль]",
    f"Сервер {_H} будет пропущен на 10 минут",
    f"Сервер {_H} ответил: 502",
    f"Сертификат сервера {_H} не доверенный",
    f"Не удалось соединиться: тайм-аут 4@{_H}:563 (edge.realhost.example)",  # noqa: RUF001
    f"4@{_H}: неизвестный код 403 для статьи",
]


@pytest.mark.parametrize("sentence", _TRANSLATED)
async def test_a_translated_sentence_in_a_servers_complaint_hides_the_host(sentence: str) -> None:
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[0]["serverwarning"] = sentence
    rows[1]["servererror"] = sentence
    output, _ = await run("sabnzbd_status", FakeSab(full=rows))
    assert "realhost" not in dumped(output)


@pytest.mark.parametrize("sentence", _TRANSLATED)
async def test_a_translated_sentence_in_a_warning_hides_the_host(sentence: str) -> None:
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=[recent(sentence)]))
    assert "realhost" not in dumped(output)
    assert output.items[0].text is not None


@pytest.mark.parametrize("sentence", _TRANSLATED[:6])
async def test_a_translated_sentence_in_a_failure_hides_the_host(sentence: str) -> None:
    item = hist(1, status="Failed", name="Plain.Name", fail_message=sentence)
    output, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    assert "realhost" not in dumped(output)


_RELEASES = [
    "Some.Show.S01E02.1080p.WEB-GRP",
    "Some.Show.S01E02.720p.HDTV.x264-GRP",
    "The.Long.Show.Name.S10E11.2160p.WEB-DL.DDP5.1.H.265-GRP",
    "Another.Show.S03.1080p.BluRay.x265-GRP",
    "Movie.Name.2021.1080p.BluRay.x264-GRP",
    "Movie.Name.2019.2160p.UHD.BluRay.REMUX.HEVC-GRP",
    "A.Film.2005.720p.WEB-DL.AAC2.0.H.264-GRP",
    "Old.Movie.1975.1080p.BluRay.x264-GRP",
    "Film.Title.2022.German.DL.1080p.WEB.x264-GRP",
    "Series.Name.S02E05.German.1080p.WEB.h264-GRP",
    "Show.With.Numbers.2.S04E01.720p.WEB.x264-GRP",
    "Apollo13.1995.1080p.BluRay.x264-GRP",
    "Spider-Man.No.Way.Home.2021.1080p.WEB-DL.x264-GRP",
    "My.Show.S05E12.The.Episode.Title.1080p.AMZN.WEB-DL.DDP5.1.H.264-GRP",
    "Docu.Series.S01E03.720p.WEB-DL.AAC2.0.H.264-GRP",
    "Anime.Title.S01E24.1080p.WEB.H264-GRP",
    "Mini.Series.S01.COMPLETE.1080p.WEB-DL.x264-GRP",
    "Show.Name.2020.S02E07.1080p.HDTV.x264-GRP",
    "Big.Film.2023.1080p.WEB.H264-GRP",
    "Tiny.Film.2018.480p.DVDRip.x264-GRP",
    "Space.Show.S07E21.2160p.WEB.H265-GRP",
    "Cooking.Show.S12E03.720p.HDTV.x264-GRP",
    "News.Show.2024.01.15.720p.WEB.h264-GRP",
    "Show.Name.S01E01E02.1080p.BluRay.x264-GRP",
    "The.Movie.Part.2.2016.1080p.BluRay.x264-GRP",
    "Comedy.Special.2021.1080p.WEB.h264-GRP",
    "Western.Show.S03E09.1080p.WEB-DL.DD5.1.H.264-GRP",
    "Show.Name.S01E02.PROPER.720p.HDTV.x264-GRP",
    "Show.Name.S01E02.REPACK.1080p.WEB.h264-GRP",
    "Film.Noir.1948.1080p.BluRay.FLAC1.0.x264-GRP",
]


def test_there_are_thirty_release_names() -> None:
    assert len(_RELEASES) == len(set(_RELEASES)) == 30


@pytest.mark.parametrize("release", _RELEASES)
async def test_a_release_name_in_a_warning_or_a_failure_stays_readable(release: str) -> None:
    warning = recent(f"Download of {release} failed, article missing")
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=[warning]))
    assert release in (output.items[0].text or "")
    item = hist(1, status="Failed", name="Plain.Name", fail_message=f"Aborted {release} (bad)")
    history, _ = await run("sabnzbd_history", FakeSab(history=[item]))
    assert release in (history.items[0].error or "")


@pytest.mark.parametrize(
    "host",
    [
        "news.example.net",
        "news.example.net:563",
        "eu.news.provider.example",
        "news.2020.example.com",
        "web.hdtv.example",
        "tv.s01.example.net",
        "www.show.s01e02.1080p.example",
        "Some.Name.example.org",
        "x264.example.net",
    ],
)
async def test_a_host_is_hidden_in_a_warning_though_it_has_a_tag_like_label(host: str) -> None:
    entries = [recent(f"Gesperrt: {host} ist nicht erreichbar")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    assert host.split(":")[0] not in dumped(output)


async def test_every_host_form_word_of_a_servers_complaint_is_hidden_even_a_release_like_one() -> (
    None
):
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[0]["serverwarning"] = "Vu: Some.Show.S01E02.1080p.WEB-GRP.example.net et web.example"
    output, _ = await run("sabnzbd_status", FakeSab(full=rows))
    assert "Some.Show" not in dumped(output)
    assert "example.net" not in dumped(output)


async def test_where_addresses_are_shown_a_host_in_a_message_is_not_masked_by_form() -> None:
    from mcparr.kinds.sabnzbd import _hide_hosts

    assert _hide_hosts(keep_releases=False)("Cannot reach news.realhost.example") == (
        "Cannot reach [REDACTED-HOST]"
    )


async def test_a_one_word_host_in_a_translated_sentence_is_what_can_still_show() -> None:
    entries = [recent("Verbindung zu usenet fehlgeschlagen")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    assert "usenet" in (output.items[0].text or "")


async def test_failed_to_connect_with_empty_parentheses_hides_the_host() -> None:
    entries = [recent("Failed to connect: timed out news.realhost.example:563 ()")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    assert "realhost" not in dumped(output)
    status_rows = [dict(r) for r in FULLSTATUS_SERVERS]
    status_rows[0]["serverwarning"] = "Failed to connect: timed out 2@other.realhost.example:563 ()"
    status, _ = await run("sabnzbd_status", FakeSab(full=status_rows))
    assert "realhost" not in dumped(status)


async def test_the_port_of_a_host_goes_with_it() -> None:
    entries = [recent("Verbindung zu news.realhost.example:563 abgebrochen")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    assert "563" not in dumped(output)
    assert "abgebrochen" in dumped(output)


async def test_a_release_name_in_a_servers_complaint_is_hidden_as_any_host_form_word() -> None:
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[0]["serverwarning"] = "Fehler bei Some.Show.S01E02.1080p.WEB-GRP gemeldet"
    output, _ = await run("sabnzbd_status", FakeSab(full=rows))
    assert "Some.Show" not in dumped(output)
    assert "gemeldet" in dumped(output)


async def test_the_sentence_with_empty_parentheses_declares_a_host_of_one_word() -> None:
    entries = [recent("Failed to connect: timed out 4@usenetbox:563 ()")]
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=entries))
    assert "usenetbox" not in dumped(output)


# --- the third review ----------------------------------------------------------------------------


def _servers_keyed(keyword: str) -> dict[str, Any]:
    return {
        keyword: {
            "total": 5,
            "month": 4,
            "week": 3,
            "day": 2,
            "daily": "",
            "articles_tried": {},
            "articles_failed": {},
        }
    }


async def test_a_host_of_one_word_is_hidden_where_the_keyword_is_host_and_port() -> None:
    fake = FakeSab(
        servers=_servers_keyed("newsbox:563"), warnings=[recent("Fehler Server newsbox [x]")]
    )
    output, _ = await run("sabnzbd_warnings", fake)
    assert "newsbox" not in dumped(output)
    assert "Fehler" in dumped(output)
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[0]["serverwarning"] = "Fehler Server newsbox [x]"
    status, _ = await run(
        "sabnzbd_status", FakeSab(servers=_servers_keyed("newsbox:563"), full=rows)
    )
    assert "newsbox" not in dumped(status)
    transfer, _ = await run("sabnzbd_transfer", FakeSab(servers=_servers_keyed("newsbox:563")))
    assert "newsbox" not in dumped(transfer)


async def test_a_host_of_one_word_shows_where_the_keyword_was_renamed() -> None:
    fake = FakeSab(
        servers=_servers_keyed("mainprovider"), warnings=[recent("Fehler Server newsbox [x]")]
    )
    output, _ = await run("sabnzbd_warnings", fake)
    assert "newsbox" in dumped(output)


async def test_a_job_name_of_the_page_is_kept_in_a_failure_message_though_it_has_no_tag() -> None:
    name = "Album.Title.Disc.Two-GRP"
    items = [
        hist(1, status="Failed", name=name, fail_message=f"Aborted {name} (bad)"),
        hist(2, status="Failed", name="Other", fail_message="Aborted Not.On.This.Page (bad)"),
    ]
    output, _ = await run("sabnzbd_history", FakeSab(history=items))
    assert name in (output.items[0].error or "")
    assert "Not.On.This.Page" not in (output.items[1].error or "")
    # The warnings call read no job: the same name is a host to it.
    warned, _ = await run("sabnzbd_warnings", FakeSab(warnings=[recent(f"Aborted {name} (bad)")]))
    assert name not in dumped(warned)


async def test_the_descriptions_say_a_release_name_can_be_hidden_as_a_host() -> None:
    descriptions = {t.name: t.description for t in SABNZBD.tools}
    for name in ("sabnzbd_history", "sabnzbd_warnings", "sabnzbd_status"):
        assert "release's name" in descriptions[name]
        assert "host marker" in descriptions[name]


async def test_a_servers_error_hides_a_release_like_word_as_its_warning_does() -> None:
    rows = [dict(r) for r in FULLSTATUS_SERVERS]
    rows[1]["serverwarning"] = ""
    rows[1]["servererror"] = "Fehler bei Some.Show.S01E02.1080p.WEB-GRP gemeldet"
    output, _ = await run("sabnzbd_status", FakeSab(full=rows))
    assert "Some.Show" not in dumped(output)


@pytest.mark.parametrize("extension", ["mkv", "mp4", "avi", "srt"])
async def test_a_release_name_with_a_media_extension_stays_readable(extension: str) -> None:
    release = f"Some.Show.S01E02.1080p.WEB-GRP.{extension}"
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=[recent(f"Bad file {release} now")]))
    assert release in (output.items[0].text or "")


@pytest.mark.parametrize(
    "word",
    [
        "aB3xK9.S01E02.1080p.WEB",
        "x7Qp2LmZ.2021.1080p.BluRay",
        "www.Some.Show.S01E02.1080p.WEB",
        "Some.Show.S01E02.1080p.WEB-GRP.example.net",
        "Some.Show.S01E02.1080p.randomlabel",
    ],
)
async def test_a_word_with_a_tag_is_still_a_host_where_its_other_labels_are_not_a_release(
    word: str,
) -> None:
    output, _ = await run("sabnzbd_warnings", FakeSab(warnings=[recent(f"Fehler {word} jetzt")]))
    assert word not in dumped(output)


def test_a_host_word_is_masked_and_a_release_is_not_by_the_pass_itself() -> None:
    from mcparr.kinds.sabnzbd import _hide_hosts

    then = _hide_hosts(keep_releases=True)
    assert then("a Some.Show.S01E02.1080p.WEB-GRP b news.host.example c") == (
        "a Some.Show.S01E02.1080p.WEB-GRP b [REDACTED-HOST] c"
    )
    assert _hide_hosts(keep_releases=False)("n.host.example:563") == "[REDACTED-HOST]"


async def test_a_job_named_as_a_host_does_not_bring_the_host_back_in_a_failure() -> None:
    def failure(index: int, name: str, message: str) -> dict[str, Any]:
        return hist(index, status="Failed", name=name, fail_message=message)

    items = [
        failure(1, "news.realhost.example", "Aborted news.realhost.example now"),
        failure(2, "Plain", "Aborted news.realhost.example:563 now"),
        failure(3, "Album.Title.Disc.Two-GRP", "x Album.Title.Disc.Two-GRP y"),
    ]
    output, _ = await run("sabnzbd_history", FakeSab(history=items))
    errors = [job.error or "" for job in output.items]
    assert "realhost" not in errors[0]
    assert "realhost" not in errors[1]
    assert "563" not in errors[1]
    assert "Album.Title.Disc.Two-GRP" in errors[2]


async def test_the_history_says_it_reads_no_server_list() -> None:
    descriptions = {t.name: t.description for t in SABNZBD.tools}
    assert "reads no server list" in descriptions["sabnzbd_history"]
    assert "reads no server list" not in descriptions["sabnzbd_warnings"]
    assert "reads no server list" not in descriptions["sabnzbd_status"]


async def test_a_one_word_host_shows_in_the_history_even_with_a_host_and_port_keyword() -> None:
    item = hist(1, status="Failed", name="Plain", fail_message="Fehler Server newsbox [x]")
    fake = FakeSab(history=[item], servers=_servers_keyed("newsbox:563"))
    output, _ = await run("sabnzbd_history", fake)
    assert "newsbox" in (output.items[0].error or "")


# --- a history of failed jobs costs time in proportion to its length (#519) --------------------


def _history_of_failed_jobs(count: int) -> list[dict[str, Any]]:
    from sabnzbd_fixtures import failed

    return [failed(n) for n in range(1, count + 1)]


async def test_the_maskers_built_for_a_page_do_not_grow_with_its_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = [0]
    real = masker.Masker.__init__

    def counting(self: masker.Masker, *args: Any, **kwargs: Any) -> None:
        built[0] += 1
        real(self, *args, **kwargs)

    monkeypatch.setattr(masker.Masker, "__init__", counting)
    counts = []
    for jobs in (50, 500):
        built[0] = 0
        output, _ = await run(
            "sabnzbd_history",
            FakeSab(history=_history_of_failed_jobs(jobs)),
            {"limit": jobs},
        )
        assert output.returned == jobs
        counts.append(built[0])
    # A masker is built for the page's values and one for the held ones, not one for each job's
    # link: 500 jobs build no more than 50 do.
    assert counts[1] <= counts[0] < 20


@pytest.mark.timing
async def test_the_time_for_500_failed_jobs_is_in_proportion_to_that_for_50() -> None:
    async def cost(jobs: int) -> float:
        fake = FakeSab(history=_history_of_failed_jobs(jobs))
        start = time.perf_counter()
        await run("sabnzbd_history", fake, {"limit": jobs})
        return time.perf_counter() - start

    await cost(50)
    small = min([await cost(50) for _ in range(3)])
    large = min([await cost(500) for _ in range(3)])
    # Ten times the jobs, and the time is far from a hundred times (a linear cost is 10).
    assert large < small * 30


# --- a job's id is nowhere in an answer (#516) ------------------------------------------------

OWN_ID = "SABnzbd_nzo_k3m9x2pq"
OTHER_ID = "SABnzbd_nzo_zz99yy88"


async def test_an_id_in_a_queue_name_shows_the_code_and_never_the_id() -> None:
    fake = FakeSab(queue=[slot(1, nzo_id=OWN_ID, filename=f"Pack.{OWN_ID.lower()}.x")])
    output, _ = await run("sabnzbd_queue", fake)
    name = output.items[0].name
    assert download_code.code(OWN_ID) in name
    assert OWN_ID.lower() not in dumped(output).lower()
    assert "nzo_k3m9x2pq" not in dumped(output).lower()


async def test_an_id_in_a_history_name_and_a_failure_message_shows_the_code() -> None:
    row = hist(
        1, nzo_id=OWN_ID, name=f"Done {OWN_ID}", status="Failed", fail_message=f"{OTHER_ID} gone"
    )
    output, _ = await run("sabnzbd_history", FakeSab(history=[row]))
    shown = dumped(output).lower()
    assert OWN_ID.lower() not in shown
    assert OTHER_ID.lower() not in shown
    assert download_code.code(OWN_ID) in output.items[0].name
    assert download_code.code(OTHER_ID) in (output.items[0].error or "")


async def test_a_warning_with_an_id_shows_its_code() -> None:
    fake = FakeSab(warnings=[recent(f"Job {OTHER_ID} was paused")])
    output, _ = await run("sabnzbd_warnings", fake)
    assert OTHER_ID.lower() not in dumped(output).lower()
    assert str(download_code.code(OTHER_ID)) in dumped(output)


def test_an_id_that_is_too_short_for_a_code_reads_id_in_its_place() -> None:
    assert sab.without_ids("Job SABnzbd_nzo_x ended") == "Job [id] ended"
    assert sab.without_ids("Job SABnzbd_nzo_x1 ended") == "Job [id] ended"


def test_the_jobs_own_id_is_found_first_in_any_case_and_the_shape_after_it() -> None:
    code = download_code.code(OWN_ID)
    other = download_code.code(OTHER_ID)
    assert (
        sab.without_ids(f"a {OWN_ID.upper()} b {OTHER_ID}", sab.JobIds([{"nzo_id": OWN_ID}]))
        == f"a {code} b {other}"
    )
    # What stands behind an id is no part of it.
    assert sab.without_ids(f"a {OTHER_ID}_word") == f"a {other}_word"
    assert sab.without_ids(f"a {OWN_ID}_word", sab.JobIds([{"nzo_id": OWN_ID}])) == f"a {code}_word"
    assert sab.without_ids(5, sab.JobIds([])) == 5


GUID_A = "3f2b8c1e-9a47-4d6b-8e15-0c7a52d4f9b1"
GUID_B = "a1b2c3d4-0000-4fff-8aaa-123456789abc"
GUID_C = "0e9d8c7b-6a5f-4e3d-9c2b-1a0f9e8d7c6b"


async def test_a_dashed_id_of_any_job_read_is_hidden_in_every_name_and_message() -> None:
    queue = [
        slot(1, nzo_id=GUID_A, filename=f"One {GUID_B.upper()}"),
        slot(2, nzo_id=GUID_B, filename=f"Two {GUID_A}"),
    ]
    queue_out, _ = await run("sabnzbd_queue", FakeSab(queue=queue))
    history = [
        hist(
            1, nzo_id=GUID_A, name=f"Done {GUID_B}", status="Failed", fail_message=f"{GUID_B} bad"
        ),
        hist(2, nzo_id=GUID_B, name="Other", status="Failed", fail_message=f"{GUID_A.upper()} bad"),
    ]
    history_out, _ = await run("sabnzbd_history", FakeSab(history=history))
    for out in (queue_out, history_out):
        shown = dumped(out).lower()
        assert GUID_A not in shown
        assert GUID_B not in shown
        assert str(download_code.code(GUID_B)) in dumped(out)  # a job this call read: its code


async def test_a_guid_in_a_warning_shows_its_code_and_a_uuid_look_alike_in_a_name_is_left() -> None:
    out, _ = await run(
        "sabnzbd_warnings", FakeSab(warnings=[recent(f"Job {GUID_C} failed in {GUID_C[:13]}")])
    )
    assert GUID_C not in dumped(out)
    assert str(download_code.code(GUID_C)) not in dumped(out)  # no job was read: no code leads
    assert "Job [id] failed" in dumped(out)
    assert GUID_C[:13] in dumped(out)  # a part of one is no id


async def test_a_guid_of_a_job_the_call_did_not_read_is_id_and_not_a_code() -> None:
    history = [hist(1, nzo_id=GUID_A, name="One", status="Failed", fail_message=f"see {GUID_C}")]
    out, _ = await run("sabnzbd_history", FakeSab(history=history))
    assert out.items[0].error == "<<untrusted:sabnzbd.job.error>>see [id]<</>>"


async def test_the_ids_are_those_the_call_read_and_not_only_those_it_shows() -> None:
    # Two jobs read, one shown (limit 1): the shown job's message names the other, which is
    # hidden as its code all the same.
    history = [
        hist(1, nzo_id=GUID_A, name="One", status="Failed", fail_message=f"same as {GUID_B}"),
        hist(2, nzo_id=GUID_B, name="Two", status="Failed", fail_message="x"),
    ]
    out, _ = await run("sabnzbd_history", FakeSab(history=history), {"limit": 1})
    assert len(out.items) == 1
    assert out.items[0].error == (
        f"<<untrusted:sabnzbd.job.error>>same as {download_code.code(GUID_B)}<</>>"
    )


def test_the_longest_id_is_read_first_and_a_guid_has_no_other_guid_stuck_to_it() -> None:
    short = "SABnzbd_nzo_abcdefgh"
    longer = f"{short}-extra"
    ids = sab.JobIds([{"nzo_id": short}, {"nzo_id": longer}])
    assert sab.without_ids(f"a {longer} b", ids) == f"a {download_code.code(longer)} b"
    assert sab.without_ids(f"a {short} b", ids) == f"a {download_code.code(short)} b"
    # Only a whole GUID is one: not one with a hexadecimal digit or a dash before or after it.
    assert sab._guids_hidden(f"a {GUID_C} b") == "a [id] b"
    for stuck in (f"f{GUID_C}", f"-{GUID_C}", f"{GUID_C}0", f"{GUID_C}-1"):
        assert sab._guids_hidden(stuck) == stuck


# --- why the queue does not move, and where each job stands (#531) -----------------------------


def _modes(fake: FakeSab) -> list[str]:
    return [f.get("mode", "") for f in fake.seen]


async def test_a_queue_that_moves_says_nothing_and_asks_nothing_more() -> None:
    output, fake = await run("sabnzbd_queue")
    assert output.not_moving_because == []
    assert output.resumes_in_seconds is None
    assert "fullstatus" not in _modes(fake)
    assert "Not moving" not in output.text()


@pytest.mark.parametrize(
    ("options", "why", "resumes"),
    [
        ({"paused": True}, ["paused"], None),
        ({"paused": True, "paused_all": True}, ["paused"], None),
        ({"paused": True, "pause_int": "0:05:00"}, ["paused_for_a_time"], 300),
        (
            {"paused": True, "have_quota": True, "left_quota": "0 B"},
            ["paused", "quota_used_up"],
            None,
        ),
        ({"have_quota": True, "left_quota": "0 B"}, ["quota_used_up"], None),
        ({"have_quota": True, "left_quota": "10 G"}, [], None),
        ({"free": "0.00"}, ["no_space_left"], None),
        ({"free": "0.40"}, [], None),
        ({"limit_abs": "5120"}, ["speed_limit_near_zero"], None),
        ({"limit_abs": "10240"}, [], None),
        ({"limit_abs": "0"}, [], None),
    ],
)
async def test_the_queue_says_what_sabnzbd_states_as_the_reason(
    options: dict[str, Any], why: list[str], resumes: int | None
) -> None:
    output, fake = await run("sabnzbd_queue", FakeSab(**options))
    assert output.not_moving_because == why
    assert output.resumes_in_seconds == resumes
    assert ("Not moving" in output.text()) == bool(why)
    assert "fullstatus" not in _modes(fake)  # it moves: speed is above zero


async def test_the_news_servers_are_asked_only_when_jobs_wait_with_no_speed() -> None:
    output, fake = await run("sabnzbd_queue", FakeSab(kb_per_sec="0.00"))
    assert _modes(fake).count("fullstatus") == 1
    assert fake.seen[_modes(fake).index("fullstatus")].get("skip_dashboard") == "1"
    assert output.not_moving_because == []  # the first server is on, and none says it is blocked


@pytest.mark.parametrize(
    ("servers", "why"),
    [
        ([], ["no_news_server_on"]),
        ([{"servername": "P", "serveractive": False}], ["news_servers_blocked"]),
        (
            # An old error is not cleared by SABnzbd: a server that is active is not blocked.
            [
                {"servername": "P", "serveractive": True, "servererror": "Login failed"},
                {"servername": "Q", "serveractive": True, "servererror": "Timed out"},
            ],
            [],
        ),
        (
            [
                {"servername": "P", "serveractive": True, "servererror": "Login failed"},
                {"servername": "Q", "serveractive": True, "servererror": ""},
            ],
            [],
        ),
    ],
)
async def test_no_news_server_on_and_no_server_answering_are_told_apart(
    servers: list[dict[str, Any]], why: list[str]
) -> None:
    output, _ = await run("sabnzbd_queue", FakeSab(kb_per_sec="0.00", full=servers))
    assert output.not_moving_because == why


@pytest.mark.parametrize(
    "options",
    [
        {"paused": True},
        {"have_quota": True, "left_quota": "0 B"},
    ],
)
async def test_the_servers_are_not_asked_when_a_pause_or_the_quota_explains_it(
    options: dict[str, Any],
) -> None:
    _, fake = await run("sabnzbd_queue", FakeSab(kb_per_sec="0.00", **options))
    assert "fullstatus" not in _modes(fake)


async def test_an_empty_queue_with_no_speed_asks_nothing_more() -> None:
    output, fake = await run("sabnzbd_queue", FakeSab(queue=[], kb_per_sec="0.00", full=[]))
    assert output.not_moving_because == []
    assert "fullstatus" not in _modes(fake)


async def test_the_reason_is_read_when_one_job_is_asked_for_by_its_code() -> None:
    code = download_code.code("SABnzbd_nzo_q0001")
    output, _ = await run(
        "sabnzbd_queue", FakeSab(paused=True, pause_int="0:01:00"), {"download": code}
    )
    assert output.total == 1
    assert output.not_moving_because == ["paused_for_a_time"]
    assert output.resumes_in_seconds == 60


@pytest.mark.parametrize(
    ("status", "word"),
    [
        ("Downloading", "downloading"),
        ("Paused", "paused"),
        ("Queued", "queued"),
        ("Fetching", "downloading"),
        ("Grabbing", "waiting"),
        ("Propagating", "waiting"),
        ("Checking", "checking"),
        ("QuickCheck", "checking"),
        ("Verifying", "checking"),
        ("Repairing", "repairing"),
        ("Extracting", "unpacking"),
        ("Moving", "moving"),
        ("Running", None),
        ("Something New", None),
    ],
)
async def test_a_job_stands_in_the_words_every_download_client_shares(
    status: str, word: str | None
) -> None:
    output, _ = await run("sabnzbd_queue", FakeSab(queue=[slot(1, status=status)]))
    assert output.items[0].standing == word
    assert output.items[0].state == status


# --- what the reasons never say (#531, the review) ----------------------------------------------


async def test_a_disk_of_size_zero_is_one_that_could_not_be_read_and_has_no_space_to_speak_of() -> (
    None
):
    options: dict[str, Any] = {"free": "0.00"}
    output, _ = await run("sabnzbd_queue", FakeSab(**options))
    assert output.not_moving_because == ["no_space_left"]
    unread = sab._not_moving({"noofslots": 2, "noofslots_total": 2, "diskspace1": "0.00"}, None)
    assert unread[0] == []
    zero_total = sab._not_moving(
        {"noofslots": 2, "noofslots_total": 2, "diskspace1": "0.00", "diskspacetotal1": "0.00"},
        None,
    )
    assert zero_total[0] == []


async def test_an_empty_queue_says_no_reason_whatever_the_state() -> None:
    output, fake = await run(
        "sabnzbd_queue", FakeSab(queue=[], paused=True, kb_per_sec="0.00", have_quota=True)
    )
    assert output.not_moving_because == []
    assert output.resumes_in_seconds is None
    assert "Not moving" not in output.text()
    assert "fullstatus" not in _modes(fake)


async def test_a_failing_read_of_the_servers_leaves_the_queue_and_says_what_is_not_known() -> None:
    class Failing(FakeSab):
        def _fullstatus(self, fields: Mapping[str, str]) -> dict[str, Any]:
            raise RuntimeError("never reached")

        def __call__(self, request: httpx.Request) -> httpx.Response:
            if b"mode=fullstatus" in request.content:
                return httpx.Response(500, text="boom")
            return super().__call__(request)

    output, _ = await run("sabnzbd_queue", Failing(kb_per_sec="0.00"))
    assert output.returned == output.total == 6
    assert output.not_moving_because == []
    assert output.not_moving_unchecked == ["no_news_server_on", "news_servers_blocked"]
    assert "Not known" in output.text()


async def test_a_queue_whose_reads_all_answer_has_nothing_unchecked() -> None:
    output, _ = await run("sabnzbd_queue", FakeSab(kb_per_sec="0.00"))
    assert output.not_moving_unchecked == []
