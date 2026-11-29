"""Tests for src/bot/handlers.py — written first (TDD RED phase)."""

import asyncio
import contextlib
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest
from telegram.error import BadRequest

import src.bot.captions as captions_module
import src.bot.guard as guard_module
import src.bot.handlers as handlers_module
from src.bot.captions import (
    _build_audio_message,
    _build_caption_result,
    _build_chapter_pages,
    _extract_chapter_page_title,
    _format_timestamp,
    _normalize_chapters,
)
from src.bot.guard import _RATE_LIMIT_CLEANUP_INTERVAL, _user_request_times
from src.bot.handlers import (
    handle_chapter_page_callback,
    handle_chapters,
    handle_help,
    handle_redownload,
    handle_refresh,
    handle_start,
    handle_timestamps,
    handle_url,
)
from src.downloader.client import (
    DownloadError,
    DownloadResult,
    FileTooLargeError,
    TrackMetadata,
    VideoUnavailableError,
)
from tests.fakes import spy_cache

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Where test "downloads" live: a real per-test directory, so the cache and the
# upload see an existing file the way they do in production.
_MEDIA_DIR = Path("/nonexistent")


@pytest.fixture(autouse=True)
def _media_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "_MEDIA_DIR", tmp_path)


def _media_file(video_id: str) -> Path:
    path = _MEDIA_DIR / f"{video_id}.m4a"
    path.write_bytes(b"fake audio")
    return path


def make_download_result(video_id="dQw4w9WgXcQ", title="Test Song"):
    return DownloadResult(
        file_path=_media_file(video_id),
        video_id=video_id,
        title=title,
        artist="Test Artist",
        duration_seconds=180,
        thumbnail_url=None,
        file_size_bytes=1024 * 1024,
    )


def make_update(user_id=12345, text="https://youtu.be/dQw4w9WgXcQ"):
    update = MagicMock()
    update.message = MagicMock()
    update.message.reply_to_message = None
    update.message.text = text
    update.message.chat_id = 999
    update.message.message_id = 1
    update.message.reply_text = AsyncMock()
    update.effective_user = MagicMock()
    update.effective_user.id = user_id
    return update


def make_context(
    settings=None,
    downloader=None,
    cache=None,
    allowed_users=None,
    rate_limit=5,
):
    from src.config import Settings

    if settings is None:
        settings = MagicMock(spec=Settings)
        settings.ALLOWED_USER_IDS = allowed_users if allowed_users is not None else []
        settings.PLAYLIST_MAX_TRACKS = 50
        settings.MAX_FILE_SIZE_MB = 2000
        settings.RATE_LIMIT_PER_MINUTE = rate_limit
        settings.CHAPTER_PAGES_ENABLED = False
        settings.TIMESTAMP_EDITOR_IDS = []

    if downloader is None:
        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[make_download_result()])

    if cache is None:
        cache = spy_cache()

    context = MagicMock()
    context.bot = MagicMock()
    context.bot.send_message = AsyncMock(return_value=MagicMock(message_id=77))
    context.bot.edit_message_text = AsyncMock()
    context.bot.delete_message = AsyncMock()
    context.bot.send_audio = AsyncMock()
    context.bot.edit_message_caption = AsyncMock()
    context.bot_data = {
        "settings": settings,
        "downloader": downloader,
        "cache": cache,
    }
    return context


# ---------------------------------------------------------------------------
# Start / Help handlers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clear_rate_limit_state():
    """Reset the in-memory rate-limit dict before every test."""
    _user_request_times.clear()
    handlers_module._chapter_page_edit_locks.clear()
    handlers_module._media_locks.clear()
    yield
    _user_request_times.clear()
    handlers_module._chapter_page_edit_locks.clear()
    handlers_module._media_locks.clear()


class TestStartHandler:
    async def test_handle_start_replies(self):
        update = make_update(text="/start")
        context = make_context()
        await handle_start(update, context)
        update.message.reply_text.assert_called_once()
        call_args = update.message.reply_text.call_args
        text = call_args.args[0] if call_args.args else call_args.kwargs.get("text", "")
        assert len(text) > 0

    async def test_handle_help_replies(self):
        update = make_update(text="/help")
        context = make_context()
        await handle_help(update, context)
        update.message.reply_text.assert_called_once()

    async def test_handle_start_rejects_disallowed_user(self):
        update = make_update(text="/start", user_id=999)
        context = make_context(allowed_users=[12345])  # 999 not allowed
        await handle_start(update, context)
        update.message.reply_text.assert_not_called()

    async def test_handle_help_rejects_disallowed_user(self):
        update = make_update(text="/help", user_id=999)
        context = make_context(allowed_users=[12345])
        await handle_help(update, context)
        update.message.reply_text.assert_not_called()


# ---------------------------------------------------------------------------
# URL handler — happy paths
# ---------------------------------------------------------------------------


class TestHandleUrlCacheHit:
    async def test_handle_url_cache_hit_sends_audio(self, tmp_path):
        """Cache hit: skips download and sends audio."""
        cached_file = tmp_path / "dQw4w9WgXcQ.m4a"
        cached_file.write_bytes(b"fake audio data")

        update = make_update()
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=cached_file)
        cache.get_file_id = AsyncMock(return_value=None)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()
        downloader = MagicMock()
        downloader.download = AsyncMock()

        context = make_context(cache=cache, downloader=downloader)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_url(update, context)

        # Download must NOT have been called
        downloader.download.assert_not_called()
        # Audio must have been sent
        context.bot.send_audio.assert_called_once()


class TestHandleUrlFileIdCaching:
    async def test_cache_hit_with_file_id_sends_by_file_id(self, tmp_path):
        """Cache hit with stored file_id: bot.send_audio called with audio=file_id string."""
        update = make_update()
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get_file_id = AsyncMock(return_value="AgACAgIA_cached_file_id")
        cache.get = AsyncMock(return_value=tmp_path / "dQw4w9WgXcQ.m4a")
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        context = make_context(cache=cache)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="AgACAgIA_cached_file_id"))
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_url(update, context)

        # send_audio should be called with audio= as a string (file_id)
        context.bot.send_audio.assert_called_once()
        call_kwargs = context.bot.send_audio.call_args
        audio_arg = call_kwargs.kwargs.get("audio") or (
            call_kwargs.args[0] if call_kwargs.args else None
        )
        assert audio_arg == "AgACAgIA_cached_file_id"

    async def test_cache_hit_with_file_id_sends_chapter_index_when_overflow(
        self, tmp_path
    ):
        """File_id resend path: send_message called when chapters overflow caption."""
        long_name = "A" * 80
        # 15 chapters × ~90 chars ≈ 1363 > 1024 → Tier 2, chapter index reply expected
        overflowing_chapters = tuple((i * 60, long_name) for i in range(15))

        update = make_update()
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get_file_id = AsyncMock(return_value="AgACAgIA_cached_file_id")
        cache.get = AsyncMock(return_value=tmp_path / "dQw4w9WgXcQ.m4a")
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=overflowing_chapters)
        cache.store_chapters = AsyncMock()

        audio_msg = MagicMock()
        audio_msg.message_id = 55
        audio_msg.audio = MagicMock(file_id="AgACAgIA_cached_file_id")

        context = make_context(cache=cache)
        context.bot.send_audio = AsyncMock(return_value=audio_msg)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_url(update, context)

        context.bot.send_message.assert_called()
        call_kwargs = context.bot.send_message.call_args
        assert call_kwargs.kwargs.get("reply_to_message_id") == 55

    async def test_cache_hit_with_file_id_no_chapter_index_when_fits(self, tmp_path):
        """File_id resend path: send_message NOT called when chapters fit in caption."""
        update = make_update()
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get_file_id = AsyncMock(return_value="AgACAgIA_cached_file_id")
        cache.get = AsyncMock(return_value=tmp_path / "dQw4w9WgXcQ.m4a")
        cache.store_file_id = AsyncMock()
        # Short chapters — fit in Tier 1
        cache.get_chapters = AsyncMock(return_value=((0, "Intro"), (60, "Chorus")))
        cache.store_chapters = AsyncMock()

        audio_msg = MagicMock()
        audio_msg.message_id = 56
        audio_msg.audio = MagicMock(file_id="AgACAgIA_cached_file_id")

        context = make_context(cache=cache)
        context.bot.send_audio = AsyncMock(return_value=audio_msg)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_url(update, context)

        # send_message may be called by the progress manager, but must NOT be
        # called as a chapter index reply (reply_to_message_id == audio message_id)
        chapter_index_calls = [
            c
            for c in context.bot.send_message.call_args_list
            if c.kwargs.get("reply_to_message_id") == 56
        ]
        assert chapter_index_calls == []

    async def test_cache_hit_file_id_overflow_uses_pages_when_enabled(self, tmp_path):
        """With CHAPTER_PAGES_ENABLED, overflow sends nav buttons, not index replies."""
        long_name = "A" * 80
        overflowing_chapters = tuple((i * 60, long_name) for i in range(15))

        update = make_update()
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get_file_id = AsyncMock(return_value="AgACAgIA_cached_file_id")
        cache.get = AsyncMock(return_value=tmp_path / "dQw4w9WgXcQ.m4a")
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=overflowing_chapters)
        cache.store_chapters = AsyncMock()

        audio_msg = MagicMock()
        audio_msg.message_id = 58
        audio_msg.audio = MagicMock(file_id="AgACAgIA_cached_file_id")

        context = make_context(cache=cache)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot.send_audio = AsyncMock(return_value=audio_msg)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_url(update, context)

        # Audio sent with inline navigation markup …
        assert context.bot.send_audio.call_args.kwargs.get("reply_markup") is not None
        # … and NO chapter-index follow-up replies.
        chapter_index_calls = [
            c
            for c in context.bot.send_message.call_args_list
            if c.kwargs.get("reply_to_message_id") == 58
        ]
        assert chapter_index_calls == []

    async def test_cache_hit_no_file_id_stores_after_upload(self, tmp_path):
        """Cache hit without file_id: file_id stored after successful upload."""
        cached_file = tmp_path / "dQw4w9WgXcQ.m4a"
        cached_file.write_bytes(b"fake audio data")

        update = make_update()
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=cached_file)
        cache.get_file_id = AsyncMock(return_value=None)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        context = make_context(cache=cache)
        msg_mock = MagicMock()
        msg_mock.audio = MagicMock()
        msg_mock.audio.file_id = "new_fid_from_upload"
        context.bot.send_audio = AsyncMock(return_value=msg_mock)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_url(update, context)

        cache.store_file_id.assert_called_once_with(
            "dQw4w9WgXcQ", "new_fid_from_upload"
        )

    async def test_cache_miss_stores_file_id_after_upload(self, tmp_path):
        """Cache miss: file_id stored after successful download+upload."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        result = DownloadResult(
            file_path=audio_file,
            video_id="dQw4w9WgXcQ",
            title="Test Song",
            artist="Test Artist",
            duration_seconds=180,
            thumbnail_url=None,
            file_size_bytes=5,
        )

        update = make_update()
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=False)
        cache.put = AsyncMock(return_value=audio_file)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[result])

        context = make_context(cache=cache, downloader=downloader)
        msg_mock = MagicMock()
        msg_mock.audio = MagicMock()
        msg_mock.audio.file_id = "new_fid_after_download"
        context.bot.send_audio = AsyncMock(return_value=msg_mock)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_url(update, context)

        cache.store_file_id.assert_called_once_with(
            "dQw4w9WgXcQ", "new_fid_after_download"
        )


class TestHandleUrlCacheHitUX:
    async def test_cache_hit_shows_found_in_cache(self, tmp_path):
        """Cache hit: progress shows 'Found in cache' on DOWNLOADING DONE step."""
        cached_file = tmp_path / "dQw4w9WgXcQ.m4a"
        cached_file.write_bytes(b"fake audio data")

        update = make_update()
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=cached_file)
        cache.get_file_id = AsyncMock(return_value=None)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        context = make_context(cache=cache)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="new_fid"))
        )

        set_step_calls = []
        original_set_step = None

        async def capture_set_step(step, status, detail=""):
            set_step_calls.append((step, status, detail))
            await original_set_step(step, status, detail)

        from src.bot.progress import ProgressManager

        original_create = ProgressManager.create

        async def patched_create(self):
            nonlocal original_set_step
            original_set_step = self.set_step
            self.set_step = lambda step, status, detail="": capture_set_step(
                step, status, detail
            )
            return await original_create(self)

        with (
            patch.object(ProgressManager, "create", patched_create),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await handle_url(update, context)

        from src.bot.progress import Step, StepStatus

        # Must have called set_step with DOWNLOADING, DONE, "Found in cache"
        assert any(
            step == Step.DOWNLOADING
            and status == StepStatus.DONE
            and detail == "Found in cache"
            for step, status, detail in set_step_calls
        ), f"Expected DOWNLOADING DONE 'Found in cache' in {set_step_calls}"


class TestHandleUrlCacheMiss:
    async def test_handle_url_cache_miss_downloads_and_sends(self):
        """Cache miss: downloads then sends audio."""
        update = make_update()
        context = make_context()

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"fake audio data")),
        ):
            await handle_url(update, context)

        context.bot_data["downloader"].download.assert_called_once()
        context.bot.send_audio.assert_called_once()

    async def test_handle_url_deletes_progress_after_send(self):
        """Progress message is deleted after successful send."""
        update = make_update()
        context = make_context()

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"fake audio data")),
        ):
            await handle_url(update, context)

        context.bot.delete_message.assert_called_once()

    async def test_concurrent_same_url_downloads_once(self, tmp_path):
        """Two simultaneous requests for one uncached URL trigger a single download."""
        cached_file = tmp_path / "dQw4w9WgXcQ.m4a"
        cached_file.write_bytes(b"audio")

        stored: set[str] = set()
        cache = spy_cache()
        cache.exists = AsyncMock(side_effect=lambda vid: vid in stored)
        cache.get = AsyncMock(return_value=cached_file)
        cache.get_file_id = AsyncMock(return_value=None)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        async def put(vid, path):
            stored.add(vid)
            return cached_file

        cache.put = AsyncMock(side_effect=put)

        download_calls = 0

        async def slow_download(*a, **k):
            nonlocal download_calls
            download_calls += 1
            return [make_download_result()]

        downloader = MagicMock()
        downloader.download = AsyncMock(side_effect=slow_download)

        context = make_context(cache=cache, downloader=downloader)

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"x")),
            patch("src.bot.delivery._extract_thumbnail", return_value=None),
        ):
            await asyncio.gather(
                handle_url(make_update(), context),
                handle_url(make_update(), context),
            )

        # The per-media lock serializes the two; the second hits the cache.
        assert download_calls == 1


class TestHandleUrlChapterPagesOnDownload:
    """Fresh-download overflow must persist chapters before shipping nav buttons."""

    OVERFLOW = tuple((i * 60, "A" * 80) for i in range(15))

    def _result_with_chapters(self):
        return DownloadResult(
            file_path=_media_file("dQw4w9WgXcQ"),
            video_id="dQw4w9WgXcQ",
            title="Long Pod",
            artist=None,
            duration_seconds=180,
            thumbnail_url=None,
            file_size_bytes=1024,
            chapters=self.OVERFLOW,
        )

    async def test_chapters_stored_before_send_and_buttons_attached(self):
        update = make_update()
        context = make_context()
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot_data["downloader"].download = AsyncMock(
            return_value=[self._result_with_chapters()]
        )

        order: list[str] = []
        context.bot_data["cache"].store_chapters = AsyncMock(
            side_effect=lambda *a, **k: order.append("store")
        )

        async def send_audio(*a, **k):
            order.append("send")
            return MagicMock(message_id=70, audio=MagicMock(file_id="fid"))

        context.bot.send_audio = AsyncMock(side_effect=send_audio)

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"x")),
            patch("src.bot.delivery._extract_thumbnail", return_value=None),
        ):
            await handle_url(update, context)

        assert order[:2] == ["store", "send"]  # persisted before the callback can fire
        assert context.bot.send_audio.call_args.kwargs.get("reply_markup") is not None

    async def test_store_failure_disables_buttons(self):
        update = make_update()
        context = make_context()
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot_data["downloader"].download = AsyncMock(
            return_value=[self._result_with_chapters()]
        )
        context.bot_data["cache"].store_chapters = AsyncMock(
            side_effect=Exception("disk full")
        )
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(message_id=71, audio=MagicMock(file_id="fid"))
        )

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"x")),
            patch("src.bot.delivery._extract_thumbnail", return_value=None),
        ):
            await handle_url(update, context)

        # store failed → no dead buttons; legacy index path instead
        assert context.bot.send_audio.call_args.kwargs.get("reply_markup") is None


# ---------------------------------------------------------------------------
# URL handler — error / edge cases
# ---------------------------------------------------------------------------


class TestHandleUrlErrors:
    async def test_handle_url_invalid_url_ignored(self):
        """Non-YouTube text in message is silently ignored."""
        update = make_update(text="just some random text")
        context = make_context()
        await handle_url(update, context)
        # No download, no audio, no progress message
        context.bot_data["downloader"].download.assert_not_called()
        context.bot.send_audio.assert_not_called()

    async def test_handle_url_download_error_shows_error(self):
        """DownloadError: progress shows error step, message is NOT deleted."""
        update = make_update()
        downloader = MagicMock()
        downloader.download = AsyncMock(side_effect=DownloadError("unavailable"))
        context = make_context(downloader=downloader)

        await handle_url(update, context)

        # Progress should NOT be deleted
        context.bot.delete_message.assert_not_called()
        # Error edit should have been attempted
        context.bot.edit_message_text.assert_called()

    async def test_handle_url_file_too_large_informs_user(self):
        """FileTooLargeError results in a user-friendly edit."""
        update = make_update()
        downloader = MagicMock()
        downloader.download = AsyncMock(
            side_effect=FileTooLargeError(300 * 1024 * 1024, 200 * 1024 * 1024)
        )
        context = make_context(downloader=downloader)

        await handle_url(update, context)

        context.bot.edit_message_text.assert_called()


# ---------------------------------------------------------------------------
# URL handler — playlist
# ---------------------------------------------------------------------------


class TestHandleUrlPlaylist:
    async def test_handle_url_playlist_sends_multiple(self):
        """Playlist result: send_audio called once per track."""
        update = make_update(
            text="https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"
        )
        results = [
            make_download_result(video_id=f"vid{i:09d}", title=f"Track {i}")
            for i in range(3)
        ]
        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=results)
        context = make_context(downloader=downloader)

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"fake audio data")),
        ):
            await handle_url(update, context)

        assert context.bot.send_audio.call_count == 3


# ---------------------------------------------------------------------------
# URL handler — access control
# ---------------------------------------------------------------------------


class TestHandleUrlAccessControl:
    async def test_handle_url_respects_allowed_users(self):
        """If ALLOWED_USER_IDS is set, unknown users get no response."""
        update = make_update(user_id=99999)
        context = make_context(allowed_users=[11111, 22222])

        await handle_url(update, context)

        context.bot_data["downloader"].download.assert_not_called()
        context.bot.send_audio.assert_not_called()

    async def test_handle_url_allowed_user_can_download(self):
        """Users in ALLOWED_USER_IDS can download."""
        update = make_update(user_id=12345)
        context = make_context(allowed_users=[12345])

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"fake audio data")),
        ):
            await handle_url(update, context)

        context.bot.send_audio.assert_called_once()


# ---------------------------------------------------------------------------
# URL handler — rate limiting
# ---------------------------------------------------------------------------


class TestHandleUrlRateLimit:
    async def test_handle_url_rate_limit_blocks(self):
        """6th request within 1 minute from same user gets rate-limit reply."""
        user_id = 55555
        now = time.monotonic()
        # Pre-fill with 5 timestamps within the last minute
        _user_request_times[user_id] = [
            now - 10,
            now - 20,
            now - 30,
            now - 40,
            now - 50,
        ]

        update = make_update(user_id=user_id)
        context = make_context(rate_limit=5)

        await handle_url(update, context)

        # Download must NOT run
        context.bot_data["downloader"].download.assert_not_called()
        # A message must be sent back to inform the user
        update.message.reply_text.assert_called_once()
        msg = update.message.reply_text.call_args.args[0]
        assert "rate" in msg.lower() or "limit" in msg.lower() or "wait" in msg.lower()

    async def test_handle_url_rate_limit_allows_after_window(self):
        """Old requests outside the 60-second window are not counted."""
        user_id = 66666
        now = time.monotonic()
        # All 5 timestamps are >60 seconds ago — should NOT be counted
        _user_request_times[user_id] = [
            now - 70,
            now - 80,
            now - 90,
            now - 100,
            now - 110,
        ]

        update = make_update(user_id=user_id)
        context = make_context(rate_limit=5)

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"fake audio data")),
        ):
            await handle_url(update, context)

        context.bot.send_audio.assert_called_once()

    async def test_rate_limit_stale_entries_evicted(self):
        """Stale rate-limit entries are cleaned up after N requests."""
        now = time.monotonic()
        # Fill with stale entries (all timestamps >60s ago)
        for uid in range(200):
            _user_request_times[uid] = [now - 120]

        # Force cleanup by setting counter near threshold
        guard_module._rate_limit_request_count = _RATE_LIMIT_CLEANUP_INTERVAL - 1

        update = make_update(user_id=99999)
        context = make_context(rate_limit=5)

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"fake audio data")),
        ):
            await handle_url(update, context)

        # All 200 stale entries should be evicted; only user 99999 remains
        assert len(_user_request_times) == 1
        assert 99999 in _user_request_times


# ---------------------------------------------------------------------------
# Caption formatting
# ---------------------------------------------------------------------------


class TestFormatTimestamp:
    def test_zero(self):
        assert _format_timestamp(0) == "0:00"

    def test_seconds_only(self):
        assert _format_timestamp(45) == "0:45"

    def test_minutes_and_seconds(self):
        assert _format_timestamp(125) == "2:05"

    def test_hours(self):
        assert _format_timestamp(3661) == "1:01:01"

    def test_large_value(self):
        assert _format_timestamp(86399) == "23:59:59"


class TestNormalizeChapters:
    def test_strips_whitespace(self):
        chapters = ((0, "  Intro  "), (60, "Verse\n2"))
        result = _normalize_chapters(chapters)
        assert result == ((0, "Intro"), (60, "Verse 2"))

    def test_drops_empty_names(self):
        chapters = ((0, ""), (60, "   "), (120, "Chorus"))
        result = _normalize_chapters(chapters)
        assert result == ((120, "Chorus"),)

    def test_deduplicates_start_times(self):
        chapters = ((0, "First"), (0, "Duplicate"), (60, "Second"))
        result = _normalize_chapters(chapters)
        assert result == ((0, "First"), (60, "Second"))

    def test_empty_input(self):
        assert _normalize_chapters(()) == ()


class TestBuildCaptionResult:
    def test_no_chapters(self):
        r = _build_caption_result("My Song", None)
        assert r.caption == "🎵 My Song"
        assert r.index_messages == ()

    def test_empty_chapters(self):
        r = _build_caption_result("My Song", ())
        assert r.caption == "🎵 My Song"
        assert r.index_messages == ()

    def test_tier1_chapters_fit(self):
        """Short chapter list: full caption, no follow-up."""
        chapters = ((0, "Intro"), (60, "Verse"), (180, "Chorus"))
        r = _build_caption_result("My Song", chapters)
        assert r.caption == "🎵 My Song\n\n0:00 Intro\n1:00 Verse\n3:00 Chorus"
        assert r.index_messages == ()

    def test_tier2_numbered_timestamps_with_title(self):
        """Long names cause overflow; numbered timestamps + title fit."""
        long_name = "A" * 80
        # 15 chapters × 90 chars each ≈ 1362 chars > 1024 → Tier 2
        # Numbered: 15 × 12 chars ≈ 192 chars → fits
        chapters = tuple((i * 60, long_name) for i in range(15))
        r = _build_caption_result("My Song", chapters)
        # Caption must contain title and numbered timestamps
        assert r.caption.startswith("🎵 My Song")
        assert "1" in r.caption
        assert long_name not in r.caption
        assert len(r.caption) <= 1024
        # Index must contain full names
        assert r.index_messages
        assert long_name in "\n".join(r.index_messages)
        # Index message(s) each within 4096 chars
        for msg in r.index_messages:
            assert len(msg) <= 4096

    def test_tier3_numbered_timestamps_without_title(self):
        """Numbered timestamps + long title overflow; timestamps alone fit."""
        long_title = "T" * 500
        # Compact timestamps let more lines fit, so use a title long enough
        # that title + numbered timestamps overflow while timestamps alone fit.
        chapters = tuple((i * 60, "Ch") for i in range(70))
        r = _build_caption_result(long_title, chapters)
        assert len(r.caption) <= 1024
        # Caption must NOT contain the title (it was dropped to make room)
        assert long_title not in r.caption
        assert not r.caption.startswith("🎵")
        # Index must contain the title and chapter names
        assert r.index_messages
        assert long_title in "\n".join(r.index_messages)

    def test_tier4_extreme_title_only_caption(self):
        """Caption is title-only when even bare numbered timestamps exceed 1024."""
        # n=120: compact bare numbered timestamps still exceed 1024 → Tier 4
        chapters = tuple((i * 60, f"Chapter {i}") for i in range(120))
        r = _build_caption_result("Podcast", chapters)
        assert r.caption == "🎵 Podcast"
        assert len(r.caption) <= 1024
        assert r.index_messages
        # All chapter names present across index messages
        combined = "\n".join(r.index_messages)
        assert "Chapter 0" in combined
        assert "Chapter 119" in combined
        # Index messages each within limit
        for msg in r.index_messages:
            assert len(msg) <= 4096
        # Timestamps present in extreme mode
        assert "0:00" in combined

    def test_caption_never_exceeds_1024(self):
        """Regardless of tier, caption is always ≤ 1024."""
        for n in [1, 5, 50, 100, 200]:
            chapters = tuple(
                (i * 60, f"Long chapter name that is verbose {i}") for i in range(n)
            )
            r = _build_caption_result("Some Title", chapters)
            assert len(r.caption) <= 1024, f"Failed at n={n}"

    def test_index_messages_each_within_4096(self):
        """Every index message chunk stays within Telegram text limit."""
        chapters = tuple(
            (i * 60, f"Very long chapter name number {i} with lots of text")
            for i in range(300)
        )
        r = _build_caption_result("Podcast", chapters)
        for msg in r.index_messages:
            assert len(msg) <= 4096

    def test_no_individual_timestamp_dropped(self):
        """In Tier 4, all timestamps appear in the index messages."""
        chapters = tuple((i * 30, f"Ch{i}") for i in range(200))
        r = _build_caption_result("Podcast", chapters)
        combined = "\n".join(r.index_messages)
        # Every timestamp should be present
        for i, (s, _) in enumerate(chapters, 1):
            ts = _format_timestamp(s)
            assert ts in combined, f"Timestamp {ts} for chapter {i} missing"

    def test_tier1_boundary_exactly_1024(self):
        """Caption at exactly 1024 chars is Tier 1 (no overflow)."""
        # Craft title so full caption lands exactly at 1024
        base = "🎵 \n\n0:00 Ch"
        padding = "X" * (1024 - len(base))
        r = _build_caption_result(padding, ((0, "Ch"),))
        assert len(r.caption) == 1024
        assert r.index_messages == ()

    def test_index_messages_stay_within_4096_with_long_header(self):
        """Index chunks stay ≤ 4096 even when the Tier 3/4 header is long."""
        # Tier 3: long title in header, many short chapters
        long_title = "T" * 500
        chapters = tuple((i * 60, "Ch") for i in range(70))
        r = _build_caption_result(long_title, chapters)
        for msg in r.index_messages:
            assert len(msg) <= 4096, f"Chunk exceeds 4096: {len(msg)}"

    def test_index_messages_stay_within_4096_with_long_chapter_name(self):
        """A single long chapter name does not push a chunk past 4096."""
        # One very long name — should get its own chunk, not bleed into header chunk
        very_long_name = "N" * 3000
        chapters = ((0, "Short"), (60, very_long_name), (120, "Short2"))
        r = _build_caption_result("Podcast " + "X" * 200, chapters)
        for msg in r.index_messages:
            assert len(msg) <= 4096, f"Chunk exceeds 4096: {len(msg)}"


class TestBuildAudioMessage:
    """Unified caption/overflow composition for the normal send path."""

    VIDEO_ID = "dQw4w9WgXcQ"
    # 15 × ~88-char names overflow the 1024 caption and pack into >1 page.
    OVERFLOW = tuple((i * 60, "A" * 80) for i in range(15))

    def test_no_chapters_caption_only(self):
        m = _build_audio_message("Song", None, self.VIDEO_ID, paginate=True)
        assert m.caption == "🎵 Song"
        assert m.reply_markup is None
        assert m.index_messages == ()

    def test_fitting_chapters_no_markup_no_index(self):
        chapters = ((0, "Intro"), (60, "Verse"), (180, "Chorus"))
        for paginate in (True, False):
            m = _build_audio_message("Song", chapters, self.VIDEO_ID, paginate=paginate)
            assert m.reply_markup is None
            assert m.index_messages == ()
            assert "Intro" in m.caption

    def test_overflow_paginate_off_uses_index(self):
        m = _build_audio_message("Song", self.OVERFLOW, self.VIDEO_ID, paginate=False)
        assert m.reply_markup is None
        assert m.index_messages  # legacy four-tier fallback
        assert len(m.caption) <= 1024

    def test_overflow_paginate_on_uses_pages_and_buttons(self):
        m = _build_audio_message("Song", self.OVERFLOW, self.VIDEO_ID, paginate=True)
        assert m.index_messages == ()
        assert m.reply_markup is not None  # multi-page → nav buttons
        assert m.caption.startswith("🎵 Song")
        assert len(m.caption) <= 1024

    def test_overflow_paginate_on_without_video_id_falls_back(self):
        """No video_id → can't build callback data → legacy index fallback."""
        m = _build_audio_message("Song", self.OVERFLOW, None, paginate=True)
        assert m.reply_markup is None
        assert m.index_messages


class TestChapterPageTitleNormalization:
    """Page titles must round-trip through the callback's caption extraction."""

    def test_newline_title_collapsed_to_one_line(self):
        chapters = tuple((i * 60, "A" * 80) for i in range(15))
        pages = _build_chapter_pages("Line1\nLine2", chapters)
        assert pages
        first_line = pages[0].caption.splitlines()[0]
        assert first_line == "🎵 Line1 Line2"
        # The callback rebuilds pages from this extracted title — it must match.
        assert _extract_chapter_page_title(pages[0].caption) == "Line1 Line2"


# ---------------------------------------------------------------------------
# /redownload command
# ---------------------------------------------------------------------------


class TestHandleRedownload:
    async def test_redownload_evicts_then_downloads(self, tmp_path):
        """Cached video_id: evict is called before download starts."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        update = make_update(text="/redownload https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.evict = AsyncMock()
        cache.exists = AsyncMock(return_value=False)
        cache.put = AsyncMock(return_value=audio_file)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        result = DownloadResult(
            file_path=audio_file,
            video_id="dQw4w9WgXcQ",
            title="Test",
            artist=None,
            duration_seconds=1,
            thumbnail_url=None,
            file_size_bytes=5,
        )
        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[result])

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="fid"))
        )

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"audio")),
        ):
            await handle_redownload(update, context)

        cache.evict.assert_called_once_with("dQw4w9WgXcQ")
        downloader.download.assert_called_once()
        # cache.exists must NOT be consulted (we force redownload)
        cache.exists.assert_not_called()

    async def test_redownload_replies_usage_when_no_url(self):
        """/redownload without a URL tells the user how to use it."""
        update = make_update(text="/redownload")
        context = make_context()

        await handle_redownload(update, context)

        update.message.reply_text.assert_called_once()
        msg = update.message.reply_text.call_args.args[0]
        assert "/redownload" in msg.lower() or "url" in msg.lower()
        context.bot_data["downloader"].download.assert_not_called()

    async def test_redownload_disallowed_user_ignored(self):
        """User not in ALLOWED_USER_IDS gets no effect (no reply, no evict)."""
        update = make_update(
            user_id=99999, text="/redownload https://youtu.be/dQw4w9WgXcQ"
        )
        context = make_context(allowed_users=[11111])

        await handle_redownload(update, context)

        context.bot_data["cache"].evict.assert_not_called() if hasattr(
            context.bot_data["cache"], "evict"
        ) else None
        context.bot_data["downloader"].download.assert_not_called()

    async def test_redownload_rate_limited(self):
        """Exceeding rate limit blocks /redownload and does not evict/download."""
        user_id = 77777
        now = time.monotonic()
        _user_request_times[user_id] = [now - i for i in range(5)]

        update = make_update(
            user_id=user_id, text="/redownload https://youtu.be/dQw4w9WgXcQ"
        )
        cache = spy_cache()
        cache.evict = AsyncMock()
        context = make_context(cache=cache, rate_limit=5)

        await handle_redownload(update, context)

        update.message.reply_text.assert_called_once()
        cache.evict.assert_not_called()
        context.bot_data["downloader"].download.assert_not_called()

    async def test_redownload_playlist_skips_evict_and_runs(self):
        """Playlist URL has no video_id — evict is skipped; download still runs."""
        update = make_update(
            text=(
                "/redownload "
                "https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"
            )
        )
        cache = spy_cache()
        cache.evict = AsyncMock()
        cache.exists = AsyncMock(return_value=False)
        cache.put = AsyncMock(return_value=Path("/tmp/x.m4a"))
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[])

        context = make_context(cache=cache, downloader=downloader)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_redownload(update, context)

        cache.evict.assert_not_called()
        downloader.download.assert_called_once()

    async def test_redownload_evict_failure_is_non_fatal(self, tmp_path):
        """An exception raised by cache.evict must not crash the handler."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        update = make_update(text="/redownload https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.evict = AsyncMock(side_effect=RuntimeError("s3 down"))
        cache.exists = AsyncMock(return_value=False)
        cache.put = AsyncMock(return_value=audio_file)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        result = DownloadResult(
            file_path=audio_file,
            video_id="dQw4w9WgXcQ",
            title="Test",
            artist=None,
            duration_seconds=1,
            thumbnail_url=None,
            file_size_bytes=5,
        )
        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[result])

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="fid"))
        )

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"audio")),
        ):
            # Must not raise despite evict failure
            await handle_redownload(update, context)

        downloader.download.assert_called_once()

    async def test_redownload_concurrent_with_same_id_no_deadlock(self, tmp_path):
        """A normal request + /redownload for one id share the per-media lock
        (evict now runs inside it) and must not deadlock; evict runs once."""
        cached = tmp_path / "dQw4w9WgXcQ.m4a"
        cached.write_bytes(b"audio")

        stored = {"dQw4w9WgXcQ"}
        cache = spy_cache()
        cache.exists = AsyncMock(side_effect=lambda vid: vid in stored)
        cache.get = AsyncMock(return_value=cached)
        cache.get_file_id = AsyncMock(return_value=None)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()
        cache.put = AsyncMock(return_value=cached)

        async def evict(vid):
            stored.discard(vid)

        cache.evict = AsyncMock(side_effect=evict)

        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[make_download_result()])

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(message_id=1, audio=MagicMock(file_id="fid"))
        )

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"x")),
            patch("src.bot.delivery._extract_thumbnail", return_value=None),
        ):
            await asyncio.gather(
                handle_url(make_update(), context),
                handle_redownload(
                    make_update(text="/redownload https://youtu.be/dQw4w9WgXcQ"),
                    context,
                ),
            )

        cache.evict.assert_awaited_once()


# ---------------------------------------------------------------------------
# /refresh command — metadata-only refresh
# ---------------------------------------------------------------------------


class TestHandleRefresh:
    async def test_refresh_not_cached_falls_through_to_download(self, tmp_path):
        """Cache miss: /refresh behaves like a normal URL send (full download)."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        update = make_update(text="/refresh https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=False)
        cache.evict = AsyncMock()
        cache.put = AsyncMock(return_value=audio_file)
        cache.get = AsyncMock(return_value=None)
        cache.get_file_id = AsyncMock(return_value=None)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        result = DownloadResult(
            file_path=audio_file,
            video_id="dQw4w9WgXcQ",
            title="Test",
            artist=None,
            duration_seconds=1,
            thumbnail_url=None,
            file_size_bytes=5,
        )
        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[result])
        downloader.fetch_metadata = AsyncMock()

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="fid"))
        )

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"audio")),
        ):
            await handle_refresh(update, context)

        # No metadata-only path taken; full download happens instead.
        downloader.fetch_metadata.assert_not_called()
        downloader.download.assert_called_once()

    async def test_refresh_cached_unchanged_chapters_resends_without_storing(
        self, tmp_path
    ):
        """Cached, chapters unchanged: no store_chapters, still resends audio."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        old_chapters = ((0, "Intro"), (60, "Chorus"))

        update = make_update(text="/refresh https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=audio_file)
        cache.get_file_id = AsyncMock(return_value="AgACAg_cached_fid")
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=old_chapters)
        cache.store_chapters = AsyncMock()

        downloader = MagicMock()
        downloader.download = AsyncMock()
        downloader.fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Test",
                chapters=old_chapters,
            )
        )

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="AgACAg_cached_fid"))
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_refresh(update, context)

        downloader.fetch_metadata.assert_called_once()
        downloader.download.assert_not_called()
        cache.store_chapters.assert_not_called()
        context.bot.send_audio.assert_called_once()

    async def test_refresh_cached_metadata_progress_does_not_look_like_download(
        self, tmp_path
    ):
        """Cached refresh shows metadata fetch as processing, not audio download."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        update = make_update(text="/refresh https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=audio_file)
        cache.get_file_id = AsyncMock(return_value="AgACAg_cached_fid")
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        downloader = MagicMock()
        downloader.download = AsyncMock()
        downloader.fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Test",
                chapters=((0, "Intro"),),
            )
        )

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="AgACAg_cached_fid"))
        )

        set_step_calls = []
        original_set_step = None

        async def capture_set_step(step, status, detail=""):
            set_step_calls.append((step, status, detail))
            await original_set_step(step, status, detail)

        from src.bot.progress import ProgressManager, Step, StepStatus

        original_create = ProgressManager.create

        async def patched_create(self):
            nonlocal original_set_step
            original_set_step = self.set_step
            self.set_step = lambda step, status, detail="": capture_set_step(
                step, status, detail
            )
            return await original_create(self)

        with (
            patch.object(ProgressManager, "create", patched_create),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await handle_refresh(update, context)

        assert (
            Step.DOWNLOADING,
            StepStatus.ACTIVE,
            "Fetching metadata…",
        ) not in set_step_calls
        assert (
            Step.DOWNLOADING,
            StepStatus.DONE,
            "Found in cache",
        ) in set_step_calls
        assert (
            Step.PROCESSING,
            StepStatus.ACTIVE,
            "Fetching metadata…",
        ) in set_step_calls

    async def test_refresh_cached_new_chapters_stored_and_resent(self, tmp_path):
        """Cached, new chapters: store_chapters called with new tuple; audio resent."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        new_chapters = (
            (0, "Intro"),
            (60, "Verse 1"),
            (120, "Chorus"),
            (180, "Verse 2"),
        )

        update = make_update(text="/refresh https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=audio_file)
        cache.get_file_id = AsyncMock(return_value="AgACAg_cached_fid")
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)  # none cached before
        cache.store_chapters = AsyncMock()

        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Test",
                chapters=new_chapters,
            )
        )

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="AgACAg_cached_fid"))
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_refresh(update, context)

        cache.store_chapters.assert_called_once_with("dQw4w9WgXcQ", new_chapters)
        context.bot.send_audio.assert_called_once()
        # Caption must contain at least one of the new chapter names
        call_kwargs = context.bot.send_audio.call_args
        caption = call_kwargs.kwargs.get("caption", "")
        assert "Intro" in caption or "Verse 1" in caption

    async def test_refresh_preserves_old_chapters_when_fresh_is_none(self, tmp_path):
        """Transient extractor miss (chapters=None): keep old, still resend."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        old_chapters = ((0, "Old Intro"), (60, "Old Chorus"))

        update = make_update(text="/refresh https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=audio_file)
        cache.get_file_id = AsyncMock(return_value="AgACAg_cached_fid")
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=old_chapters)
        cache.store_chapters = AsyncMock()

        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Test",
                chapters=None,
            )
        )

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="AgACAg_cached_fid"))
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await handle_refresh(update, context)

        cache.store_chapters.assert_not_called()  # do not wipe good data
        context.bot.send_audio.assert_called_once()
        caption = context.bot.send_audio.call_args.kwargs.get("caption", "")
        assert "Old Intro" in caption or "Old Chorus" in caption

    async def test_refresh_video_unavailable_tells_user(self, tmp_path):
        """VideoUnavailableError from fetch_metadata: user gets a friendly message."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio")

        update = make_update(text="/refresh https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get_chapters = AsyncMock(return_value=None)
        cache.get_file_id = AsyncMock(return_value=None)
        cache.get = AsyncMock(return_value=audio_file)

        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock(
            side_effect=VideoUnavailableError("removed")
        )

        context = make_context(cache=cache, downloader=downloader)

        await handle_refresh(update, context)

        context.bot.send_audio.assert_not_called()
        context.bot.edit_message_text.assert_called()

    async def test_refresh_no_url_replies_usage(self):
        """/refresh without a URL returns a usage hint."""
        update = make_update(text="/refresh")
        context = make_context()

        await handle_refresh(update, context)

        update.message.reply_text.assert_called_once()
        msg = update.message.reply_text.call_args.args[0]
        assert "/refresh" in msg.lower() or "url" in msg.lower()

    async def test_refresh_playlist_not_supported(self):
        """/refresh rejects playlist URLs — metadata refresh is per-video."""
        update = make_update(
            text=(
                "/refresh "
                "https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"
            )
        )
        cache = spy_cache()
        cache.exists = AsyncMock()
        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock()
        context = make_context(cache=cache, downloader=downloader)

        await handle_refresh(update, context)

        update.message.reply_text.assert_called_once()
        downloader.fetch_metadata.assert_not_called()
        cache.exists.assert_not_called()

    async def test_refresh_disallowed_user_ignored(self):
        """Unauthorized users get no effect."""
        update = make_update(
            user_id=99999, text="/refresh https://youtu.be/dQw4w9WgXcQ"
        )
        context = make_context(allowed_users=[11111])

        await handle_refresh(update, context)

        context.bot_data["downloader"].fetch_metadata.assert_not_called() if hasattr(
            context.bot_data["downloader"], "fetch_metadata"
        ) else None

    async def test_refresh_rate_limited(self):
        """Rate-limited /refresh does not fetch metadata."""
        user_id = 88888
        now = time.monotonic()
        _user_request_times[user_id] = [now - i for i in range(5)]

        update = make_update(
            user_id=user_id, text="/refresh https://youtu.be/dQw4w9WgXcQ"
        )
        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock()
        context = make_context(downloader=downloader, rate_limit=5)

        await handle_refresh(update, context)

        update.message.reply_text.assert_called_once()
        downloader.fetch_metadata.assert_not_called()

    async def test_refresh_file_id_resend_fallback_to_upload(self, tmp_path):
        """When file_id resend fails, fall back to uploading from cache."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"audio bytes")

        new_chapters = ((0, "New"), (30, "Fresh"))

        update = make_update(text="/refresh https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=audio_file)
        cache.get_file_id = AsyncMock(return_value="AgACAg_stale_fid")
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()

        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Test",
                chapters=new_chapters,
            )
        )

        # First send_audio call (file_id path) raises; second (upload path) succeeds
        call_count = 0

        async def send_audio_side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("file_id rejected by Telegram")
            return MagicMock(audio=MagicMock(file_id="new_fid"))

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(side_effect=send_audio_side_effect)

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"audio bytes")),
        ):
            await handle_refresh(update, context)

        # send_audio called twice: once via file_id, once via upload
        assert context.bot.send_audio.call_count == 2

    async def test_refresh_stale_cache_falls_through_to_download(self, tmp_path):
        """exists()=True but get()=None (stale cache) → fresh download, no error."""
        audio_file = tmp_path / "dQw4w9WgXcQ.m4a"
        audio_file.write_bytes(b"fresh audio")

        update = make_update(text="/refresh https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        # Stale-cache state: metadata says hit, but file retrieval fails.
        cache.exists = AsyncMock(return_value=True)
        cache.get = AsyncMock(return_value=None)
        cache.get_file_id = AsyncMock(return_value=None)
        cache.store_file_id = AsyncMock()
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()
        cache.evict = AsyncMock()
        # Fresh download lands here.
        cache.put = AsyncMock(return_value=audio_file)

        fresh_result = DownloadResult(
            file_path=audio_file,
            video_id="dQw4w9WgXcQ",
            title="Fresh",
            artist=None,
            duration_seconds=1,
            thumbnail_url=None,
            file_size_bytes=11,
        )
        downloader = MagicMock()
        downloader.download = AsyncMock(return_value=[fresh_result])
        downloader.fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Fresh",
                chapters=None,
            )
        )

        context = make_context(cache=cache, downloader=downloader)
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="new_fid"))
        )

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("pathlib.Path.open", mock_open(read_data=b"fresh audio")),
        ):
            await handle_refresh(update, context)

        # Must NOT surface "Cached audio file is missing" to the user.
        error_edits = [
            call
            for call in context.bot.edit_message_text.call_args_list
            if "missing" in (call.kwargs.get("text") or "").lower()
        ]
        assert error_edits == [], (
            "Stale cache must fall through to download, not surface an error"
        )
        downloader.download.assert_called_once()
        context.bot.send_audio.assert_called()


# ---------------------------------------------------------------------------
# /chapters command — experimental paginated captions
# ---------------------------------------------------------------------------


class TestHandleChapters:
    def test_chapter_pages_use_dash_after_timestamp(self):
        pages = _build_chapter_pages(
            "Full Track Title",
            ((0, "Intro"), (65, "Main part")),
        )

        assert pages
        assert pages[0].caption.startswith("🎵 Full Track Title\n1/1")
        assert "0:00 - Intro" in pages[0].caption
        assert "1:05 - Main part" in pages[0].caption

    def test_chapter_pages_keep_entries_atomic(self):
        long_name = "A" * 960
        pages = _build_chapter_pages("Full Track Title", ((0, long_name), (60, "Next")))

        assert len(pages) == 2
        assert long_name in pages[0].caption
        assert "1:00 - Next" in pages[1].caption
        assert long_name not in pages[1].caption
        assert all(len(page.caption) <= captions_module._CAPTION_MAX for page in pages)

    def test_chapter_pages_reject_single_entry_that_cannot_fit(self):
        too_long_name = "A" * 970

        pages = _build_chapter_pages("Full Track Title", ((0, too_long_name),))

        assert pages == ()

    async def test_chapters_disabled_replies_without_work(self):
        update = make_update(text="/chapters https://youtu.be/dQw4w9WgXcQ")
        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock()
        downloader.download = AsyncMock()
        context = make_context(downloader=downloader)

        await handle_chapters(update, context)

        update.message.reply_text.assert_called_once()
        downloader.fetch_metadata.assert_not_called()
        downloader.download.assert_not_called()
        context.bot.send_audio.assert_not_called()

    async def test_chapters_cache_miss_does_not_download(self):
        update = make_update(text="/chapters https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=False)
        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock()
        downloader.download = AsyncMock()
        context = make_context(cache=cache, downloader=downloader)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True

        await handle_chapters(update, context)

        update.message.reply_text.assert_called_once()
        downloader.fetch_metadata.assert_not_called()
        downloader.download.assert_not_called()
        context.bot.send_audio.assert_not_called()

    async def test_chapters_cached_file_id_sends_paginated_caption(self):
        chapters = tuple((i * 60, f"Chapter {i}") for i in range(80))

        update = make_update(text="/chapters https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get_chapters = AsyncMock(return_value=chapters)
        cache.get = AsyncMock(return_value=Path("/tmp/dQw4w9WgXcQ.m4a"))
        cache.get_file_id = AsyncMock(return_value="AgACAg_cached_fid")
        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock()
        downloader.download = AsyncMock()

        context = make_context(cache=cache, downloader=downloader)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="AgACAg_cached_fid"))
        )

        with patch(
            "src.bot.handlers._extract_audio_metadata",
            return_value=("Test Song", "Test Artist"),
        ):
            await handle_chapters(update, context)

        downloader.download.assert_not_called()
        downloader.fetch_metadata.assert_not_called()
        context.bot.send_audio.assert_called_once()
        kwargs = context.bot.send_audio.call_args.kwargs
        assert kwargs["audio"] == "AgACAg_cached_fid"
        assert kwargs["caption"].startswith("🎵 Test Song\n1/")
        assert "1/" in kwargs["caption"]
        assert kwargs["reply_markup"] is not None
        buttons = [
            button for row in kwargs["reply_markup"].inline_keyboard for button in row
        ]
        assert len(buttons) > 1
        assert buttons[0].callback_data == "cp:dQw4w9WgXcQ:0"

    async def test_chapters_cached_file_id_rejects_url_tag_title(self):
        chapters = tuple((i * 60, f"Chapter {i}") for i in range(80))

        update = make_update(text="/chapters https://youtu.be/dQw4w9WgXcQ")
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get_chapters = AsyncMock(return_value=chapters)
        cache.get = AsyncMock(return_value=Path("/tmp/dQw4w9WgXcQ.m4a"))
        cache.get_file_id = AsyncMock(return_value="AgACAg_cached_fid")
        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Actual Track Name",
                chapters=chapters,
            )
        )
        downloader.download = AsyncMock()

        context = make_context(cache=cache, downloader=downloader)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="AgACAg_cached_fid"))
        )

        with patch(
            "src.bot.handlers._extract_audio_metadata",
            return_value=("https://youtu.be/dQw4w9WgXcQ", "Test Artist"),
        ):
            await handle_chapters(update, context)

        downloader.fetch_metadata.assert_called_once()
        kwargs = context.bot.send_audio.call_args.kwargs
        assert kwargs["caption"].startswith("🎵 Actual Track Name\n1/")
        assert "youtu.be" not in kwargs["caption"]

    async def test_chapters_cached_without_chapters_fetches_metadata_only(self):
        new_chapters = ((0, "Intro"), (60, "Part 2"))

        update = make_update(text="/chapters https://youtu.be/dQw4w9WgXcQ")
        status = MagicMock()
        status.edit_text = AsyncMock()
        status.delete = AsyncMock()
        update.message.reply_text = AsyncMock(return_value=status)

        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.get_chapters = AsyncMock(return_value=None)
        cache.store_chapters = AsyncMock()
        cache.get = AsyncMock(return_value=None)
        cache.get_file_id = AsyncMock(return_value="AgACAg_cached_fid")
        downloader = MagicMock()
        downloader.fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Test",
                chapters=new_chapters,
            )
        )
        downloader.download = AsyncMock()

        context = make_context(cache=cache, downloader=downloader)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot.send_audio = AsyncMock(
            return_value=MagicMock(audio=MagicMock(file_id="AgACAg_cached_fid"))
        )

        await handle_chapters(update, context)

        downloader.fetch_metadata.assert_called_once()
        downloader.download.assert_not_called()
        cache.store_chapters.assert_called_once_with("dQw4w9WgXcQ", new_chapters)
        context.bot.send_audio.assert_called_once()


class TestHandleChapterPageCallback:
    async def test_callback_edits_caption_from_cached_chapters(self):
        chapters = tuple((i * 60, f"Chapter {i}") for i in range(80))

        update = MagicMock()
        update.effective_user = MagicMock(id=12345)
        query = MagicMock()
        query.data = "cp:dQw4w9WgXcQ:1"
        query.answer = AsyncMock()
        query.edit_message_caption = AsyncMock()
        query.message = MagicMock(
            caption="🎵 Full Track Title\n1/2 · 01-60\n0:00 - Intro"
        )
        update.callback_query = query

        cache = spy_cache()
        cache.get_chapters = AsyncMock(return_value=chapters)
        context = make_context(cache=cache)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True

        await handle_chapter_page_callback(update, context)

        query.edit_message_caption.assert_called_once()
        kwargs = query.edit_message_caption.call_args.kwargs
        assert kwargs["caption"].startswith("🎵 Full Track Title\n2/")
        assert kwargs["reply_markup"] is not None
        query.answer.assert_called_once()

    async def test_callback_answers_before_editing_caption(self):
        chapters = tuple((i * 60, f"Chapter {i}") for i in range(80))

        update = MagicMock()
        update.effective_user = MagicMock(id=12345)
        query = MagicMock()
        query.data = "cp:dQw4w9WgXcQ:1"
        query.answer = AsyncMock()
        query.message = MagicMock(
            chat_id=999,
            message_id=42,
            caption="🎵 Full Track Title\n1/2 · 01-60\n0:00 - Intro",
        )

        async def edit_caption(**_kwargs):
            assert query.answer.await_count == 1

        query.edit_message_caption = AsyncMock(side_effect=edit_caption)
        update.callback_query = query

        cache = spy_cache()
        cache.get_chapters = AsyncMock(return_value=chapters)
        context = make_context(cache=cache)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True

        await handle_chapter_page_callback(update, context)

        query.answer.assert_called_once()
        query.edit_message_caption.assert_called_once()
        assert handlers_module._chapter_page_edit_locks == {}

    async def test_callback_drops_click_when_message_edit_in_flight(self):
        update = MagicMock()
        update.effective_user = MagicMock(id=12345)
        query = MagicMock()
        query.data = "cp:dQw4w9WgXcQ:1"
        query.answer = AsyncMock()
        query.edit_message_caption = AsyncMock()
        query.message = MagicMock(chat_id=999, message_id=42)
        update.callback_query = query

        lock = asyncio.Lock()
        await lock.acquire()
        handlers_module._chapter_page_edit_locks[(999, 42)] = lock

        cache = spy_cache()
        cache.get_chapters = AsyncMock()
        context = make_context(cache=cache)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True

        await handle_chapter_page_callback(update, context)

        query.answer.assert_called_once()
        query.edit_message_caption.assert_not_called()
        cache.get_chapters.assert_not_called()
        lock.release()

    async def test_callback_ignores_message_not_modified(self):
        chapters = tuple((i * 60, f"Chapter {i}") for i in range(80))

        update = MagicMock()
        update.effective_user = MagicMock(id=12345)
        query = MagicMock()
        query.data = "cp:dQw4w9WgXcQ:1"
        query.answer = AsyncMock()
        query.edit_message_caption = AsyncMock(
            side_effect=BadRequest("Message is not modified")
        )
        query.message = MagicMock(
            chat_id=999,
            message_id=42,
            caption="🎵 Full Track Title\n1/2 · 01-60\n0:00 - Intro",
        )
        update.callback_query = query

        cache = spy_cache()
        cache.get_chapters = AsyncMock(return_value=chapters)
        context = make_context(cache=cache)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True

        await handle_chapter_page_callback(update, context)

        query.answer.assert_called_once()
        query.edit_message_caption.assert_called_once()
        assert handlers_module._chapter_page_edit_locks == {}


# ---------------------------------------------------------------------------
# Existing tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# /timestamps — hand-entered chapters
# ---------------------------------------------------------------------------

_TS_URL = "https://youtu.be/dQw4w9WgXcQ"
_TS_BODY = "0:00 Intro\n3:45 Second\n1:02:10 Closer"
_TS_CHAPTERS = ((0, "Intro"), (225, "Second"), (3730, "Closer"))
_EDITOR_ID = 4242


def make_timestamps_context(cached=True, duration=7200):
    context = make_context()
    context.bot_data["cache"].find_by_file_id = AsyncMock(return_value=None)
    context.bot_data["settings"].TIMESTAMP_EDITOR_IDS = [_EDITOR_ID]
    context.bot_data["cache"].exists = AsyncMock(return_value=cached)
    context.bot_data["cache"].get_file_id = AsyncMock(return_value="FILEID")
    context.bot_data["downloader"].fetch_metadata = AsyncMock(
        return_value=TrackMetadata(
            video_id="dQw4w9WgXcQ",
            title="Long Mix",
            chapters=None,
            duration_seconds=duration,
        )
    )
    return context


class TestHandleTimestamps:
    async def test_editor_can_store_and_track_is_resent(self):
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}\n{_TS_BODY}"
        )
        context = make_timestamps_context()

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_awaited_once_with(
            "dQw4w9WgXcQ", _TS_CHAPTERS
        )
        # Resent from the cached file_id rather than downloading again.
        context.bot.send_audio.assert_awaited_once()
        assert context.bot.send_audio.await_args.kwargs["audio"] == "FILEID"
        context.bot_data["downloader"].download.assert_not_called()

    async def test_non_editor_is_refused_and_nothing_is_stored(self):
        update = make_update(user_id=999, text=f"/timestamps {_TS_URL}\n{_TS_BODY}")
        context = make_timestamps_context()

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "not allowed" in update.message.reply_text.await_args.args[0]

    async def test_empty_editor_list_locks_everyone_out(self):
        """Fail-closed, unlike ALLOWED_USER_IDS where empty means everyone."""
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}\n{_TS_BODY}"
        )
        context = make_timestamps_context()
        context.bot_data["settings"].TIMESTAMP_EDITOR_IDS = []

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()

    async def test_parse_error_is_reported_and_nothing_is_stored(self):
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}\n5:00 Later\n1:00 Earlier"
        )
        context = make_timestamps_context()

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "is not after" in update.message.reply_text.await_args.args[0]

    async def test_timestamps_past_duration_are_rejected(self):
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}\n0:00 A\n99:00 B"
        )
        context = make_timestamps_context(duration=600)

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "past the end" in update.message.reply_text.await_args.args[0]

    async def test_metadata_failure_still_stores_without_duration_bound(self):
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}\n{_TS_BODY}"
        )
        context = make_timestamps_context()
        context.bot_data["downloader"].fetch_metadata = AsyncMock(
            side_effect=DownloadError("boom")
        )

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_awaited_once_with(
            "dQw4w9WgXcQ", _TS_CHAPTERS
        )

    async def test_uncached_track_stores_without_resending(self):
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}\n{_TS_BODY}"
        )
        context = make_timestamps_context(cached=False)

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_awaited_once()
        context.bot.send_audio.assert_not_called()
        assert "Saved 3 timestamps" in update.message.reply_text.await_args.args[0]

    async def test_clear_removes_stored_timestamps(self):
        update = make_update(user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL} clear")
        context = make_timestamps_context()
        context.bot_data["cache"].delete_manual_chapters = AsyncMock(return_value=True)

        await handle_timestamps(update, context)

        context.bot_data["cache"].delete_manual_chapters.assert_awaited_once_with(
            "dQw4w9WgXcQ"
        )
        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "Removed" in update.message.reply_text.await_args.args[0]

    async def test_body_only_command_shows_usage(self):
        update = make_update(user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}")
        context = make_timestamps_context()

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "Usage:" in update.message.reply_text.await_args.args[0]

    async def test_playlist_url_is_rejected(self):
        playlist = (
            "https://www.youtube.com/playlist?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI"
        )
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {playlist}\n{_TS_BODY}"
        )
        context = make_timestamps_context()

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "single tracks only" in update.message.reply_text.await_args.args[0]

    async def test_storage_failure_is_reported(self):
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}\n{_TS_BODY}"
        )
        context = make_timestamps_context()
        context.bot_data["cache"].store_manual_chapters = AsyncMock(
            side_effect=OSError("disk full")
        )

        await handle_timestamps(update, context)

        context.bot.send_audio.assert_not_called()
        assert "Could not save" in update.message.reply_text.await_args.args[0]


class TestManualChaptersPrecedence:
    async def test_refresh_does_not_undo_manual_chapters(self):
        """Upstream chapters are still stored, but the manual set is displayed."""
        update = make_update(text=f"/refresh {_TS_URL}")
        context = make_context()
        cache = context.bot_data["cache"]
        cache.exists = AsyncMock(return_value=True)
        cache.get_file_id = AsyncMock(return_value="FILEID")
        cache.get_chapters = AsyncMock(return_value=((0, "Upstream"),))
        cache.get_manual_chapters = AsyncMock(return_value=_TS_CHAPTERS)
        context.bot_data["downloader"].fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id="dQw4w9WgXcQ",
                title="Long Mix",
                chapters=((0, "Upstream"), (60, "Also upstream")),
                duration_seconds=7200,
            )
        )

        await handle_refresh(update, context)

        # The fresh upstream chapters are persisted...
        cache.store_chapters.assert_awaited_once_with(
            "dQw4w9WgXcQ", ((0, "Upstream"), (60, "Also upstream"))
        )
        # ...but the caption shows the hand-entered ones.
        caption = context.bot.send_audio.await_args.kwargs["caption"]
        assert "Closer" in caption
        assert "Upstream" not in caption


class TestTimestampsByReply:
    """Replying to an audio message the bot already sent, with no URL."""

    @staticmethod
    def _reply_update(body=_TS_BODY, file_id="FILEID", duration=7200, title="Long Mix"):
        update = make_update(user_id=_EDITOR_ID, text=f"/timestamps\n{body}")
        replied = MagicMock()
        replied.chat_id = 999
        replied.message_id = 55
        replied.caption = "🎵 Long Mix"
        replied.audio = MagicMock()
        replied.audio.file_id = file_id
        replied.audio.duration = duration
        replied.audio.title = title
        update.message.reply_to_message = replied
        return update, replied

    async def test_chapters_are_added_to_the_existing_message(self):
        update, replied = self._reply_update()
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )
        context.bot.edit_message_caption = AsyncMock()

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_awaited_once_with(
            "dQw4w9WgXcQ", _TS_CHAPTERS
        )
        # Edited in place — no new audio message, no re-upload.
        edit = context.bot.edit_message_caption.await_args.kwargs
        assert edit["chat_id"] == 999
        assert edit["message_id"] == 55
        assert "Intro" in edit["caption"]
        context.bot.send_audio.assert_not_called()

    async def test_no_url_lookup_is_needed(self):
        """The reply carries duration and title, so yt-dlp is never called."""
        update, _ = self._reply_update()
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )
        context.bot.edit_message_caption = AsyncMock()

        await handle_timestamps(update, context)

        context.bot_data["downloader"].fetch_metadata.assert_not_called()

    async def test_duration_from_the_audio_message_bounds_the_list(self):
        update, _ = self._reply_update(body="0:00 A\n99:00 B", duration=600)
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "past the end" in update.message.reply_text.await_args.args[0]

    async def test_unknown_file_id_asks_for_the_url(self):
        update, _ = self._reply_update(file_id="STALEID")
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(return_value=None)

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "track URL instead" in update.message.reply_text.await_args.args[0]

    async def test_failed_edit_still_reports_the_save(self):
        update, _ = self._reply_update()
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )
        context.bot.edit_message_caption = AsyncMock(side_effect=BadRequest("too old"))

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_awaited_once()
        assert "could not be edited" in update.message.reply_text.await_args.args[0]

    async def test_clear_works_by_reply(self):
        update, _ = self._reply_update()
        update.message.text = "/timestamps clear"
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )
        context.bot_data["cache"].delete_manual_chapters = AsyncMock(return_value=True)

        await handle_timestamps(update, context)

        context.bot_data["cache"].delete_manual_chapters.assert_awaited_once_with(
            "dQw4w9WgXcQ"
        )

    async def test_clear_rewrites_the_message_it_replied_to(self):
        """Otherwise the message keeps showing the list that was just deleted."""
        update, _ = self._reply_update()
        update.message.text = "/timestamps clear"
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )
        context.bot_data["cache"].delete_manual_chapters = AsyncMock(return_value=True)
        # Nothing upstream to fall back to.
        context.bot_data["cache"].get_chapters = AsyncMock(return_value=None)

        await handle_timestamps(update, context)

        caption = context.bot.edit_message_caption.await_args.kwargs["caption"]
        assert "Intro" not in caption
        assert "Long Mix" in caption

    async def test_clear_falls_back_to_upstream_chapters(self):
        update, _ = self._reply_update()
        update.message.text = "/timestamps clear"
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )
        context.bot_data["cache"].delete_manual_chapters = AsyncMock(return_value=True)
        context.bot_data["cache"].get_chapters = AsyncMock(
            return_value=((0, "Uploader chapter"),)
        )

        await handle_timestamps(update, context)

        caption = context.bot.edit_message_caption.await_args.kwargs["caption"]
        assert "Uploader chapter" in caption

    async def test_network_error_on_edit_is_reported_not_raised(self):
        from telegram.error import NetworkError

        update, _ = self._reply_update()
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )
        context.bot.edit_message_caption = AsyncMock(side_effect=NetworkError("down"))

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_awaited_once()
        assert "could not be edited" in update.message.reply_text.await_args.args[0]

    async def test_non_editor_cannot_edit_by_reply(self):
        update, _ = self._reply_update()
        update.effective_user.id = 999
        context = make_timestamps_context()
        context.bot_data["cache"].find_by_file_id = AsyncMock(
            return_value="dQw4w9WgXcQ"
        )
        context.bot.edit_message_caption = AsyncMock()

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        context.bot.edit_message_caption.assert_not_called()

    async def test_reply_to_a_non_audio_message_shows_usage(self):
        update, replied = self._reply_update()
        replied.audio = None
        context = make_timestamps_context()

        await handle_timestamps(update, context)

        context.bot_data["cache"].store_manual_chapters.assert_not_called()
        assert "Usage:" in update.message.reply_text.await_args.args[0]


class TestHelpTextScoping:
    async def test_editors_are_told_about_timestamps(self):
        update = make_update(user_id=_EDITOR_ID, text="/help")
        context = make_context()
        context.bot_data["settings"].TIMESTAMP_EDITOR_IDS = [_EDITOR_ID]

        await handle_help(update, context)

        assert "/timestamps" in update.message.reply_text.await_args.args[0]

    async def test_everyone_else_is_not(self):
        """The command menu hides it from non-editors; help must agree."""
        update = make_update(user_id=999, text="/help")
        context = make_context()
        context.bot_data["settings"].TIMESTAMP_EDITOR_IDS = [_EDITOR_ID]

        await handle_help(update, context)

        text = update.message.reply_text.await_args.args[0]
        assert "/timestamps" not in text
        assert "/refresh" in text


# ---------------------------------------------------------------------------
# Paths the delivery refactor changed on purpose
# ---------------------------------------------------------------------------

_VID = "dQw4w9WgXcQ"


async def _seeded_cache(tmp_path: Path, *, audio=True, file_id=None, chapters=None):
    cache = spy_cache()
    if audio:
        path = tmp_path / f"{_VID}.m4a"
        path.write_bytes(b"cached audio")
        await cache.put(_VID, path)
    if file_id is not None:
        await cache.store_file_id(_VID, file_id)
    if chapters is not None:
        await cache.store_chapters(_VID, chapters)
    return cache


def _uploaded(file_id: str = "FRESH_FILE_ID") -> MagicMock:
    sent = MagicMock(message_id=5)
    sent.audio.file_id = file_id
    return sent


class TestChaptersFileIdFallback:
    """/chapters used to raise when its file_id send failed; now it uploads."""

    async def test_a_failed_file_id_send_falls_back_to_an_upload(self, tmp_path):
        from telegram.error import NetworkError

        cache = await _seeded_cache(
            tmp_path, file_id="STALE", chapters=((0, "Intro"), (60, "Main"))
        )
        context = make_context(cache=cache)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot.send_audio = AsyncMock(side_effect=[NetworkError("x"), _uploaded()])

        with (
            patch("src.bot.delivery._extract_thumbnail", return_value=None),
            patch(
                "src.bot.handlers._extract_audio_metadata",
                return_value=("Song", "Artist"),
            ),
        ):
            await handle_chapters(make_update(text=f"/chapters {_TS_URL}"), context)

        assert context.bot.send_audio.await_count == 2
        upload = context.bot.send_audio.await_args_list[1].kwargs
        assert upload["title"] == "Song"
        assert upload["caption"].startswith("🎵 Song")
        assert await cache.get_file_id(_VID) == "FRESH_FILE_ID"

    async def test_no_file_after_a_failed_file_id_send_says_so(self, tmp_path):
        from telegram.error import NetworkError

        cache = await _seeded_cache(
            tmp_path, audio=False, file_id="STALE", chapters=((0, "Intro"),)
        )
        cache.exists = AsyncMock(return_value=True)  # the sidecars outlived the audio
        context = make_context(cache=cache)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot_data["downloader"].fetch_metadata = AsyncMock(
            return_value=TrackMetadata(video_id=_VID, title="Song", chapters=None)
        )
        context.bot.send_audio = AsyncMock(side_effect=NetworkError("x"))
        update = make_update(text=f"/chapters {_TS_URL}")

        await handle_chapters(update, context)

        # The stored file_id was tried first, as before the refactor.
        context.bot.send_audio.assert_awaited_once()
        assert context.bot.send_audio.await_args.kwargs["audio"] == "STALE"
        update.message.reply_text.assert_awaited_with("Cached audio file is missing.")


class TestCacheHitTitle:
    """Every cache-hit send titles the track by the same rule."""

    @pytest.mark.parametrize(
        "tag_title",
        [None, "https://www.youtube.com/watch?v=dQw4w9WgXcQ"],
        ids=["no-title-tag", "url-shaped-tag"],
    )
    async def test_unusable_title_tag_falls_back_to_the_video_id(
        self, tmp_path, tag_title
    ):
        cache = await _seeded_cache(tmp_path)
        context = make_context(cache=cache)
        context.bot.send_audio = AsyncMock(return_value=_uploaded())

        with (
            patch("src.bot.delivery._extract_thumbnail", return_value=None),
            patch(
                "src.bot.handlers._extract_audio_metadata",
                return_value=(tag_title, None),
            ),
        ):
            await handle_url(make_update(text=_TS_URL), context)

        sent = context.bot.send_audio.await_args.kwargs
        assert sent["title"] == _VID
        assert sent["caption"].startswith(f"🎵 {_VID}")
        assert "Unknown Title" not in sent["caption"]


class TestCacheHitReadFailure:
    async def test_a_failed_cache_read_still_resends_the_file_id(self, tmp_path):
        """A transient read error must not cost a file_id send that works."""
        cache = await _seeded_cache(tmp_path, file_id="GOOD_FILE_ID")
        cache.get = AsyncMock(side_effect=OSError("utime failed"))
        context = make_context(cache=cache)
        context.bot.send_audio = AsyncMock(return_value=_uploaded())

        await handle_url(make_update(text=_TS_URL), context)

        context.bot.send_audio.assert_awaited_once()
        assert context.bot.send_audio.await_args.kwargs["audio"] == "GOOD_FILE_ID"


class TestTimestampsStaleCacheFallsBackToDownload:
    """The per-media lock is reentrant, so the download fallback is reachable.

    While it was not, /timestamps held the lock and had to pass
    allow_download_fallback=False, so a stale cache entry ended in an error
    telling the user to send the link again.
    """

    async def test_a_stale_cache_entry_is_redownloaded(self):
        cache = spy_cache()
        # exists() says yes, but there is no audio and no file_id behind it.
        cache.exists = AsyncMock(return_value=True)
        context = make_timestamps_context()
        context.bot_data["cache"] = cache
        cache.find_by_file_id = AsyncMock(return_value=None)
        downloader = context.bot_data["downloader"]
        downloader.download = AsyncMock(return_value=[make_download_result()])
        update = make_update(
            user_id=_EDITOR_ID, text=f"/timestamps {_TS_URL}\n{_TS_BODY}"
        )

        with patch("src.bot.delivery._extract_thumbnail", return_value=None):
            await handle_timestamps(update, context)

        # The timestamps were saved, and the track was fetched rather than refused.
        cache.store_manual_chapters.assert_awaited_once_with(
            "dQw4w9WgXcQ", _TS_CHAPTERS
        )
        downloader.download.assert_awaited_once()
        context.bot.send_audio.assert_awaited()

    async def test_the_reply_form_still_cannot_download(self):
        """A reply to an audio message carries no URL, so there is nothing to fetch."""
        cache = spy_cache()
        cache.exists = AsyncMock(return_value=True)
        cache.find_by_file_id = AsyncMock(return_value="dQw4w9WgXcQ")
        context = make_timestamps_context()
        context.bot_data["cache"] = cache
        downloader = context.bot_data["downloader"]
        downloader.download = AsyncMock()

        update = make_update(user_id=_EDITOR_ID, text=f"/timestamps\n{_TS_BODY}")
        replied = MagicMock()
        replied.audio.file_id = "FILEID"
        replied.audio.title = "Long Mix"
        replied.audio.duration = 7200
        replied.caption = "🎵 Long Mix"
        update.message.reply_to_message = replied

        await handle_timestamps(update, context)

        cache.store_manual_chapters.assert_awaited_once()
        downloader.download.assert_not_called()


class TestPlaylistReportsTracksThatFailedToSend:
    """A playlist used to report success for a track the user never got.

    Each track was marked handled before its upload ran, the real downloader
    swallows an exception from that callback so one bad track does not stop
    the rest, and the final loop skipped the handled id.
    """

    @staticmethod
    def _downloader_like_the_real_one(results):
        async def download(
            parsed_url,
            *,
            progress_callback=None,
            max_tracks=50,
            track_start_callback=None,
            track_ready_callback=None,
        ):
            for i, result in enumerate(results, start=1):
                if track_start_callback is not None:
                    await track_start_callback(i, len(results), result.title)
                if track_ready_callback is not None:
                    # AudioDownloader logs a callback's exception and carries on.
                    with contextlib.suppress(Exception):
                        await track_ready_callback(result)
            return results

        downloader = MagicMock()
        downloader.download = AsyncMock(side_effect=download)
        return downloader

    async def test_a_failed_track_is_reported_and_the_rest_still_go(self):
        from telegram.error import NetworkError

        results = [
            make_download_result(video_id=f"vid{i:09d}", title=f"Track {i}")
            for i in range(3)
        ]
        context = make_context(downloader=self._downloader_like_the_real_one(results))
        sent = MagicMock(message_id=9)
        sent.audio.file_id = "FID"
        context.bot.send_audio = AsyncMock(side_effect=[sent, NetworkError("x"), sent])
        update = make_update(
            text="https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"
        )

        with patch("src.bot.delivery._extract_thumbnail", return_value=None):
            await handle_url(update, context)

        # Every track was attempted, the failure did not stop the playlist...
        assert context.bot.send_audio.await_count == 3
        # ...the user is told, and the message stays up instead of vanishing.
        last = context.bot.edit_message_text.await_args.kwargs["text"]
        assert "1 of 3 tracks could not be sent" in last
        context.bot.delete_message.assert_not_called()

    async def test_a_playlist_that_fully_succeeds_still_finishes_cleanly(self):
        results = [
            make_download_result(video_id=f"vid{i:09d}", title=f"Track {i}")
            for i in range(2)
        ]
        context = make_context(downloader=self._downloader_like_the_real_one(results))
        sent = MagicMock(message_id=9)
        sent.audio.file_id = "FID"
        context.bot.send_audio = AsyncMock(return_value=sent)
        update = make_update(
            text="https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"
        )

        with patch("src.bot.delivery._extract_thumbnail", return_value=None):
            await handle_url(update, context)

        # Streamed once each; the final loop must not send them a second time.
        assert context.bot.send_audio.await_count == 2
        context.bot.delete_message.assert_awaited_once()


class TestChaptersRespectsAnEmptyOverride:
    """An editor's empty set means "no chapters"; /chapters used to ignore it."""

    async def test_it_does_not_fetch_or_show_the_hidden_upstream_list(self, tmp_path):
        cache = await _seeded_cache(
            tmp_path, chapters=((0, "Upstream"), (60, "Hidden"))
        )
        await cache.store_manual_chapters(_VID, ())
        context = make_context(cache=cache)
        context.bot_data["settings"].CHAPTER_PAGES_ENABLED = True
        context.bot_data["downloader"].fetch_metadata = AsyncMock(
            return_value=TrackMetadata(
                video_id=_VID, title="Song", chapters=((0, "Fetched"),)
            )
        )
        update = make_update(text=f"/chapters {_TS_URL}")

        await handle_chapters(update, context)

        update.message.reply_text.assert_awaited_with(
            "No chapters found for this track."
        )
        context.bot_data["downloader"].fetch_metadata.assert_not_called()
        context.bot.send_audio.assert_not_called()
        # The upstream sidecar was not overwritten either.
        assert await cache.get_chapters(_VID) == ((0, "Upstream"), (60, "Hidden"))


class TestPlaylistCountsANoneSendAsAFailure:
    async def test_a_track_with_nothing_to_send_is_reported(self):
        """send_track returns None when the cache evicted the file it stored."""
        results = [
            make_download_result(video_id=f"vid{i:09d}", title=f"Track {i}")
            for i in range(2)
        ]
        context = make_context(
            downloader=TestPlaylistReportsTracksThatFailedToSend._downloader_like_the_real_one(
                results
            )
        )
        sent = MagicMock(message_id=9)
        sent.audio.file_id = "FID"
        context.bot.send_audio = AsyncMock(return_value=sent)
        update = make_update(
            text="https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"
        )
        real_send_track = handlers_module.send_track
        calls = 0

        async def nothing_the_second_time(*args, **kwargs):
            nonlocal calls
            calls += 1
            return None if calls == 2 else await real_send_track(*args, **kwargs)

        with (
            patch("src.bot.delivery._extract_thumbnail", return_value=None),
            patch.object(
                handlers_module, "send_track", side_effect=nothing_the_second_time
            ),
        ):
            await handle_url(update, context)

        last = context.bot.edit_message_text.await_args.kwargs["text"]
        assert "1 of 2 tracks could not be sent" in last

    async def test_a_playlist_listing_a_video_twice_sends_it_twice(self):
        twice = make_download_result(video_id="vidrepeated1", title="Again")
        results = [twice, twice]
        context = make_context(
            downloader=TestPlaylistReportsTracksThatFailedToSend._downloader_like_the_real_one(
                results
            )
        )
        sent = MagicMock(message_id=9)
        sent.audio.file_id = "FID"
        context.bot.send_audio = AsyncMock(return_value=sent)
        update = make_update(
            text="https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"
        )

        with patch("src.bot.delivery._extract_thumbnail", return_value=None):
            await handle_url(update, context)

        # As before the fix: each streamed callback uploads.
        assert context.bot.send_audio.await_count == 2
