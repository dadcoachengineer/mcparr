"""A count of one reads in the singular and any other count in the plural, in each text that
changed for it (#494). The texts are built from the fields they read, so one table covers them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from mcparr.kinds import kometa, nzbget, openaudible, recyclarr, seerr


def _kometa(number: int) -> str:
    run = SimpleNamespace(
        type="normal",
        finished="2026-12-20 03:00",
        run_time="0:10:00",
        report_failed=False,
        warnings=number,
        errors=number,
        critical=0,
        problems=[],
    )
    out = kometa.LastRun.model_construct(
        instance="kometa", last_run=run, log_missing=False, running=False
    )
    return out.text()


def _recyclarr(number: int) -> str:
    sync = SimpleNamespace(
        finished="2026-12-20 03:00",
        status=None,
        ended="ok",
        warnings=number,
        errors=number,
        skipped_bytes=0,
        instances=[],
        problems=[],
    )
    out = recyclarr.LastRun.model_construct(
        instance="recyclarr", last_sync=sync, unknown_reason=None
    )
    return out.text()


def _openaudible(number: int) -> str:
    status = SimpleNamespace(
        books=3,
        version=None,
        to_download=0,
        to_convert=0,
        connected=True,
        license=True,
        downloading=0,
        converting=0,
    )
    out = openaudible.OpenAudibleStatus.model_construct(
        instance="oa",
        status=status,
        library_error=None,
        events=[],
        warnings=number,
        severe=0,
        log_cut=False,
        events_read=0,
        returned=0,
        truncated=False,
        offset=0,
    )
    return out.text()


def _nzbget(number: int) -> str:
    out = nzbget.Messages.model_construct(
        instance="nzb", total=number, returned=0, truncated=False, items=[]
    )
    return out.text()


def _seerr(number: int) -> str:
    out = seerr.Requests.model_construct(
        instance="seerr",
        total=number,
        returned=number,
        truncated=True,
        requests=[],
        searched=number,
    )
    return out.text()


def test_the_one_is_singular_and_the_others_plural() -> None:
    cases: list[tuple[Any, str, str]] = [
        (_kometa, "1 warning, 1 error,", "2 warnings, 2 errors,"),
        (_recyclarr, "1 warning, 1 error", "2 warnings, 2 errors"),
        (_openaudible, "1 warning and", "2 warnings and"),
        (_nzbget, "1 warning or error", "2 warnings and errors"),
    ]
    for build, one, many in cases:
        assert one in build(1), build.__name__
        assert many in build(2), build.__name__
        assert "1 warnings" not in build(1)


def test_a_search_that_read_every_request_but_is_cut_says_so() -> None:
    assert "(searched all 3 requests, and more matches than the limit shows)" in _seerr(3)
    shown = seerr.Requests.model_construct(
        instance="seerr", total=3, returned=3, truncated=False, requests=[], searched=3
    )
    assert shown.text().endswith("(searched all 3 requests)")
