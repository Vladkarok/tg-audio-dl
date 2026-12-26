"""The scripts that read benchmark results and production request lines."""

from __future__ import annotations

import functools
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import yt_dlp

from scripts import bench
from scripts.bench_compare import render
from scripts.request_stats import parse
from scripts.request_stats import render as render_stats
from src.config import Settings
from src.downloader.client import AudioDownloader, RetryPolicy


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


def test_rows_without_a_url_compare_with_older_ones_that_have_it() -> None:
    new_row = _run(5)
    del new_row["url"]
    only_url = {**_run(7), "url": "https://youtu.be/old"}
    del only_url["video_id"]

    table = render(_doc(_run(10), only_url), _doc(new_row))

    assert table.count("**abc123defgh** · fresh") == 1  # one track, both sides
    assert "| total | 10.00s ±0.00 | 5.00s" in table
    assert "**https://youtu.be/old** · fresh" in table


class TestPrivateLinksStayOutOfTheResult:
    URL = "https://soundcloud.com/artist/track/s-secretToken123?si=privateQuery456"

    async def _bench(
        self, tmp_path: Path, policy: RetryPolicy
    ) -> tuple[list[str], list[dict]]:
        """Run one case whose first attempt fails quoting the URL."""
        requested: list[str] = []

        def ydl_cls(opts: dict) -> MagicMock:
            def extract(url: str, download: bool = True) -> dict:
                requested.append(url)
                if len(requested) == 1:
                    raise yt_dlp.utils.DownloadError(
                        f"ERROR: {url}: HTTP Error 403: Forbidden"
                    )
                out_dir = Path(opts["outtmpl"]).parent
                (out_dir / "100000001.m4a").write_bytes(b"audio")
                return {"id": "100000001", "title": "T", "webpage_url": url}

            ydl = MagicMock()
            ydl.__enter__.return_value = ydl
            ydl.__exit__.return_value = False
            ydl.extract_info.side_effect = extract
            return ydl

        sent = MagicMock(message_id=1)
        sent.audio.file_id = "FILE_ID"
        bot = MagicMock(sent=[], delete_message=AsyncMock())
        bot.send_audio = AsyncMock(return_value=sent)
        settings = Settings(
            TELEGRAM_BOT_TOKEN="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",  # noqa: S106 — a dummy token
            CACHE_DIR=tmp_path,
            _env_file=None,
        )
        [parsed] = bench._parse_corpus([self.URL])
        with (
            patch("src.downloader.client.yt_dlp.YoutubeDL", side_effect=ydl_cls),
            patch.object(
                bench,
                "AudioDownloader",
                functools.partial(AudioDownloader, retry_policy=policy),
            ),
            patch.object(bench, "_PAUSE_SECONDS", 0),
        ):
            rows = await bench._one_case(bot, settings, 1, parsed, run=1)
        return requested, rows

    async def test_yt_dlp_gets_the_whole_link_and_the_result_none_of_it(
        self, tmp_path: Path, no_real_retry_delays: RetryPolicy
    ) -> None:
        requested, rows = await self._bench(tmp_path, no_real_retry_delays)

        assert requested == [self.URL, self.URL]
        assert [(r["kind"], r["outcome"]) for r in rows] == [
            ("fresh", "ok"),
            ("resend", "ok"),
        ]
        assert rows[0]["retries"] == 1
        assert rows[0]["retry_reason"] == "redacted"
        assert rows[0]["video_id"].startswith("sc_artist_track_")
        written = json.dumps(rows)
        for private in ("s-secretToken123", "privateQuery456", "://"):
            assert private not in written

    async def test_the_result_still_renders(
        self, tmp_path: Path, no_real_retry_delays: RetryPolicy
    ) -> None:
        _, rows = await self._bench(tmp_path, no_real_retry_delays)

        table = render(_doc(*rows), None)

        assert f"**{rows[0]['video_id']}** · fresh" in table
        assert f"**{rows[0]['video_id']}** · resend" in table
