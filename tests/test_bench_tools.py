"""The scripts that read benchmark results and production request lines."""

from __future__ import annotations

import json

from scripts.bench_compare import render
from scripts.request_stats import parse
from scripts.request_stats import render as render_stats


def _run(total: float, kind: str = "fresh", outcome: str = "ok") -> dict:
    return {
        "url": "u",
        "video_id": "abc123defgh",
        "kind": kind,
        "outcome": outcome,
        "total_s": total,
        "phases": {"fetch": total / 2},
        "fetched_bytes": 1_000_000,
        "downloaded_bytes": 1_000_000,
    }


def _doc(*runs: dict) -> dict:
    return {"kind": "bench", "label": "x", "git_sha": "abc", "runs": list(runs)}


def test_a_change_beyond_the_spread_is_marked() -> None:
    base = _doc(_run(10), _run(10.2), _run(9.9))
    new = _doc(_run(5), _run(5.1), _run(4.9))

    table = render(base, new)

    assert "| total | 10.00s" in table
    assert "-50% 🟢" in table


def test_a_change_inside_the_spread_is_noise() -> None:
    base = _doc(_run(10), _run(14))
    new = _doc(_run(11), _run(13))

    assert "~)" in render(base, new)


def test_failed_runs_are_counted_not_timed() -> None:
    base = _doc(_run(10), _run(999, outcome="download_error:transient"))

    table = render(base, None)

    assert "1/2 (download_error:transient)" in table
    assert "999" not in table


def test_request_lines_are_found_in_a_docker_log() -> None:
    event = {
        "command": "url",
        "outcome": "ok",
        "cache": "hit",
        "total_s": 0.5,
        "phases": {"send_file_id": 0.4},
        "peak_rss_mb": 120.0,
    }
    lines = [
        "2026-12-06 10:00:00,000 [INFO] apscheduler: unrelated",
        f"2026-12-06 10:00:01,000 [INFO] src.telemetry: request {json.dumps(event)}",
        "2026-12-06 10:00:02,000 [INFO] src.telemetry: request {not json",
    ]

    events = parse(lines)

    assert events == [event]
    assert "cache: hit 1" in render_stats(events)


def test_the_youtube_route_and_retries_are_summarised() -> None:
    events = [
        {
            "command": "url",
            "outcome": "ok",
            "cache": "miss",
            "total_s": 5,
            "player_js": "skipped",
            "format": "140",
            "abr": 129.5,
        },
        {
            "command": "url",
            "outcome": "ok",
            "cache": "miss",
            "total_s": 9,
            "player_js": "used",
            "player_js_fallback": True,
            "retry_reason": "HTTP Error 403: Forbidden",
        },
    ]

    text = render_stats(events)

    assert "YouTube player JS: skipped 1, used 1; fell back 1" in text
    assert "formats: 140@130k 1" in text
    assert "retried 1x: HTTP Error 403" in text
