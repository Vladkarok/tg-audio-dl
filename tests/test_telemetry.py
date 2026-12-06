"""The per-request telemetry event: what it records and that it never gets in the way."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest

from src import telemetry
from src.bot.captions import AudioMessage
from src.bot.delivery import Track, send_track
from src.bot.handlers import handle_url
from src.bot.media import AudioTags
from src.cache.memory import InMemoryCache
from src.downloader.client import DownloadError, FailureKind, _PhaseClock
from tests.test_handlers import make_context, make_update


def _events(caplog: pytest.LogCaptureFixture) -> list[dict]:
    return [
        json.loads(r.getMessage().removeprefix("request "))
        for r in caplog.records
        if r.name == "src.telemetry" and r.getMessage().startswith("request ")
    ]


@pytest.fixture
def events(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO, logger="src.telemetry")
    return lambda: _events(caplog)


class TestTheEvent:
    def test_one_line_per_request_with_phases_and_fields(self, events) -> None:
        with telemetry.request("url", platform="youtube"):
            telemetry.record("fetch", 1.0)
            telemetry.record("fetch", 0.5)
            telemetry.note("cache", "miss")
            telemetry.add("retries", 1)
            telemetry.add("retries", 1)

        [event] = events()
        assert event["command"] == "url"
        assert event["platform"] == "youtube"
        assert event["phases"] == {"fetch": 1.5}
        assert event["cache"] == "miss"
        assert event["retries"] == 2
        assert event["outcome"] == "ok"
        for key in ("total_s", "cpu_self_s", "cpu_children_s", "peak_rss_mb"):
            assert isinstance(event[key], int | float)

    def test_an_escaping_exception_is_the_outcome_and_still_raises(
        self, events
    ) -> None:
        with pytest.raises(ValueError), telemetry.request("url"):
            raise ValueError("boom")

        [event] = events()
        assert event["outcome"] == "exception:ValueError"

    def test_an_outcome_set_inside_is_kept(self, events) -> None:
        with telemetry.request("url"):
            telemetry.note("outcome", "too_large")

        assert events()[0]["outcome"] == "too_large"

    def test_outside_a_request_the_helpers_do_nothing(self, events) -> None:
        telemetry.record("fetch", 1.0)
        telemetry.note("cache", "hit")
        telemetry.add("retries", 1)
        with telemetry.timed("upload"):
            pass

        assert telemetry.current() is None
        assert events() == []

    def test_timed_records_even_when_the_block_raises(self) -> None:
        with telemetry.request("url") as event:
            with pytest.raises(RuntimeError), telemetry.timed("upload"):
                raise RuntimeError

            assert "upload" in event.phases

    async def test_worker_threads_record_into_the_same_event(self) -> None:
        with telemetry.request("url") as event:
            await asyncio.to_thread(telemetry.record, "extract", 2.0)

        assert event.phases == {"extract": 2.0}

    def test_an_event_that_cannot_be_logged_does_not_break_the_request(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with telemetry.request("url"):
            telemetry.note("unserialisable", object())

        assert any("Could not log" in r.getMessage() for r in caplog.records)


class TestPhaseClock:
    def _report(self, clock: _PhaseClock) -> dict:
        with telemetry.request("url") as event:
            clock.report()
        return {**event.phases, **event.fields}

    def test_extract_fetch_and_postprocess_split_at_the_progress_events(
        self,
    ) -> None:
        clock = _PhaseClock()
        with patch("src.downloader.client.time.monotonic") as now:
            clock.start = 0.0
            now.return_value = 3.0
            clock.saw({"status": "downloading"})
            now.return_value = 5.0
            clock.saw({"status": "finished", "total_bytes": 1000})
            now.return_value = 6.5
            got = self._report(clock)

        assert got["extract"] == 3.0
        assert got["fetch"] == 2.0
        assert got["postprocess"] == 1.5
        assert got["fetched_bytes"] == 1000

    def test_an_attempt_that_never_reached_the_transfer_is_all_extraction(
        self,
    ) -> None:
        clock = _PhaseClock()
        got = self._report(clock)

        assert set(got) - {"outcome"} == {"extract"}

    def test_a_transfer_cut_off_has_no_postprocess(self) -> None:
        clock = _PhaseClock()
        clock.saw({"status": "downloading"})
        got = self._report(clock)

        assert "fetch" in got
        assert "postprocess" not in got

    def test_a_downloader_that_reports_only_finished_is_not_called_extraction(
        self,
    ) -> None:
        clock = _PhaseClock()
        clock.saw({"status": "finished", "total_bytes": 10})
        got = self._report(clock)

        assert "extract_fetch" in got
        assert "extract" not in got
        assert "fetch" not in got

    def test_a_finished_written_after_the_report_read_is_ignored(self) -> None:
        clock = _PhaseClock()
        clock.saw({"status": "downloading"})
        clock.finished = clock.start + 10**6  # the worker wrote it "later"
        got = self._report(clock)

        assert got["fetch"] >= 0
        assert "postprocess" not in got


class TestDeliveryRecordsTheSendPath:
    @pytest.fixture(autouse=True)
    def _no_tags(self):
        with patch("src.bot.delivery.read_tags", return_value=AudioTags()):
            yield

    def _bot(self) -> MagicMock:
        bot = MagicMock()
        sent = MagicMock(message_id=1)
        sent.audio.file_id = "NEW"
        bot.send_audio = AsyncMock(return_value=sent)
        return bot

    async def test_a_resend_by_file_id(self) -> None:
        cache = InMemoryCache()
        await cache.store_file_id("abc123defgh", "OLD")
        with telemetry.request("url") as event:
            await send_track(
                self._bot(),
                cache,
                chat_id=1,
                track=Track("abc123defgh", title="t"),
                message=AudioMessage(caption="t"),
                progress=None,
            )

        assert event.fields["sent_by_file_id"] == 1
        assert "send_file_id" in event.phases
        assert "upload" not in event.phases

    async def test_no_stored_id_is_not_timed_as_a_resend(self, tmp_path: Path) -> None:
        path = tmp_path / "abc123defgh.m4a"
        path.write_bytes(b"x")
        with telemetry.request("url") as event:
            await send_track(
                self._bot(),
                InMemoryCache(),
                chat_id=1,
                track=Track("abc123defgh", title="t", path=path),
                message=AudioMessage(caption="t"),
                progress=None,
            )

        assert "send_file_id" not in event.phases
        assert event.fields["sent_by_upload"] == 1

    async def test_an_upload_with_its_size(self, tmp_path: Path) -> None:
        path = tmp_path / "abc123defgh.m4a"
        path.write_bytes(b"x" * 10)
        with telemetry.request("url") as event:
            await send_track(
                self._bot(),
                InMemoryCache(),
                chat_id=1,
                track=Track("abc123defgh", title="t", path=path),
                message=AudioMessage(caption="t"),
                progress=None,
                use_file_id=False,
            )

        assert event.fields["sent_by_upload"] == 1
        assert event.fields["uploaded_bytes"] == 10
        assert "upload" in event.phases


class TestHandleUrlLogsOneEvent:
    async def test_a_cache_miss(self, events) -> None:
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"fake audio data")),
        ):
            await handle_url(make_update(), make_context())

        [event] = events()
        assert event["command"] == "url"
        assert event["video_id"] == "dQw4w9WgXcQ"
        assert event["cache"] == "miss"
        assert event["outcome"] == "ok"
        assert event["tracks_sent"] == 1
        assert {"download", "lock_wait"} <= set(event["phases"])

    async def test_a_download_failure_names_its_kind(self, events) -> None:
        downloader = MagicMock()
        downloader.download = AsyncMock(
            side_effect=DownloadError("gone", kind=FailureKind.UNAVAILABLE)
        )

        await handle_url(make_update(), make_context(downloader=downloader))

        [event] = events()
        assert event["outcome"] == "download_error:unavailable"

    async def test_a_download_that_returns_nothing_is_not_ok(self, events) -> None:
        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[])

        await handle_url(make_update(), make_context(downloader=downloader))

        [event] = events()
        assert event["outcome"] == "no_tracks"
        assert event["tracks_sent"] == 0
