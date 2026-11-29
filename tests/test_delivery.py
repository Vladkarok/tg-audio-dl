"""Getting a track into a chat: file_id or upload, index follow-ups, finish."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import NetworkError

from src.bot.captions import AudioMessage, _build_audio_message
from src.bot.delivery import Track, finish, send_track
from src.bot.progress import ProgressManager, Step, StepStatus
from src.cache.memory import InMemoryCache

VID = "abc123defgh"
OVERFLOW = tuple((i * 60, "A" * 80) for i in range(15))  # tier 2: index follow-up
MANY = tuple((i * 60, f"Chapter {'X' * 100} {i}") for i in range(90))  # tier 4


def _bot(sent_id: int = 42, file_id: str = "NEW_FILE_ID") -> MagicMock:
    bot = MagicMock()
    sent = MagicMock(message_id=sent_id)
    sent.audio.file_id = file_id
    bot.send_audio = AsyncMock(return_value=sent)
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=sent_id + 1))
    return bot


def _progress() -> MagicMock:
    progress = MagicMock(spec=ProgressManager)
    for name in (
        "set_step",
        "start_animation",
        "start_upload_animation",
        "delete",
    ):
        setattr(progress, name, AsyncMock())
    return progress


def _audio(tmp_path: Path) -> Path:
    path = tmp_path / f"{VID}.m4a"
    path.write_bytes(b"fake audio")
    return path


@pytest.fixture(autouse=True)
def _no_media_parsing():
    with (
        patch("src.bot.delivery._extract_thumbnail", return_value=None),
        patch(
            "src.bot.delivery._extract_audio_metadata",
            return_value=("Tag Title", "Tag Artist"),
        ),
    ):
        yield


class TestFileIdOrUpload:
    async def test_a_stored_file_id_is_resent_without_an_upload(self) -> None:
        cache = InMemoryCache()
        await cache.store_file_id(VID, "OLD_FILE_ID")
        bot = _bot()

        sent = await send_track(
            bot,
            cache,
            chat_id=1,
            track=Track(VID, title="Song"),
            message=AudioMessage(caption="Song"),
            progress=_progress(),
        )

        assert sent is bot.send_audio.return_value
        assert bot.send_audio.await_args.kwargs["audio"] == "OLD_FILE_ID"
        assert await cache.get_file_id(VID) == "OLD_FILE_ID"

    async def test_a_failed_file_id_send_falls_back_to_an_upload(
        self, tmp_path: Path
    ) -> None:
        cache = InMemoryCache()
        await cache.put(VID, _audio(tmp_path))
        await cache.store_file_id(VID, "STALE_FILE_ID")
        bot = _bot(file_id="FRESH_FILE_ID")
        upload_result = bot.send_audio.return_value
        bot.send_audio = AsyncMock(side_effect=[NetworkError("gone"), upload_result])

        sent = await send_track(
            bot,
            cache,
            chat_id=1,
            track=Track(VID, title="Song"),
            message=AudioMessage(caption="Song"),
            progress=_progress(),
        )

        assert sent is upload_result
        uploaded = bot.send_audio.await_args_list[1].kwargs
        assert uploaded["title"] == "Song"
        assert uploaded["performer"] == "Tag Artist"  # read from the file's tags
        assert uploaded["filename"] == "Song.m4a"
        assert await cache.get_file_id(VID) == "FRESH_FILE_ID"

    async def test_a_fresh_download_never_reuses_a_stored_file_id(
        self, tmp_path: Path
    ) -> None:
        cache = InMemoryCache()
        await cache.store_file_id(VID, "OLD_FILE_ID")
        bot = _bot()

        await send_track(
            bot,
            cache,
            chat_id=1,
            track=Track(VID, title="Song", artist="Artist", path=_audio(tmp_path)),
            message=AudioMessage(caption="Song"),
            progress=_progress(),
            use_file_id=False,
        )

        assert bot.send_audio.await_count == 1
        assert bot.send_audio.await_args.kwargs["audio"] != "OLD_FILE_ID"
        assert bot.send_audio.await_args.kwargs["performer"] == "Artist"

    async def test_nothing_to_send_returns_none(self) -> None:
        bot = _bot()
        sent = await send_track(
            bot,
            InMemoryCache(),
            chat_id=1,
            track=Track(VID, title="Song"),
            message=AudioMessage(caption="Song"),
            progress=_progress(),
        )
        assert sent is None
        bot.send_audio.assert_not_called()

    async def test_uploads_keep_the_long_write_timeout(self, tmp_path: Path) -> None:
        # PTB uploads use a separate 20 s media write timeout unless the call
        # passes its own; long tracks need the 300 s.
        bot = _bot()
        await send_track(
            bot,
            InMemoryCache(),
            chat_id=1,
            track=Track(VID, title="Song", path=_audio(tmp_path)),
            message=AudioMessage(caption="Song"),
            progress=None,
        )
        assert bot.send_audio.await_args.kwargs["write_timeout"] == 300


class TestWhichFileIsUploaded:
    async def test_a_file_evicted_since_lookup_is_fetched_again(
        self, tmp_path: Path
    ) -> None:
        # LRU can evict the file while a stale file_id send times out.
        cache = InMemoryCache()
        await cache.store_file_id(VID, "STALE")
        current = tmp_path / "current" / f"{VID}.m4a"
        current.parent.mkdir()
        current.write_bytes(b"re-cached")
        await cache.put(VID, current)
        bot = _bot()
        upload_result = bot.send_audio.return_value
        bot.send_audio = AsyncMock(side_effect=[NetworkError("gone"), upload_result])

        sent = await send_track(
            bot,
            cache,
            chat_id=1,
            track=Track(
                VID,
                title="Song",
                path=tmp_path / "evicted.m4a",
                path_looked_up=True,
            ),
            message=AudioMessage(caption="Song"),
            progress=_progress(),
        )

        assert sent is upload_result
        assert bot.send_audio.await_args_list[1].kwargs["filename"] == "Song.m4a"

    async def test_an_evicted_file_with_nothing_cached_returns_none(
        self, tmp_path: Path
    ) -> None:
        sent = await send_track(
            _bot(),
            InMemoryCache(),
            chat_id=1,
            track=Track(
                VID,
                title="Song",
                path=tmp_path / "evicted.m4a",
                path_looked_up=True,
            ),
            message=AudioMessage(caption="Song"),
            progress=_progress(),
        )
        assert sent is None

    async def test_a_lookup_that_found_nothing_is_not_repeated(self) -> None:
        cache = InMemoryCache()
        cache.get = AsyncMock(return_value=None)  # type: ignore[method-assign]

        sent = await send_track(
            _bot(),
            cache,
            chat_id=1,
            track=Track(VID, title="Song", path=None, path_looked_up=True),
            message=AudioMessage(caption="Song"),
            progress=_progress(),
        )

        assert sent is None
        cache.get.assert_not_called()


class TestChapterIndexFollowUps:
    async def test_overflow_sends_the_index_as_a_reply(self, tmp_path: Path) -> None:
        bot = _bot(sent_id=42)
        message = _build_audio_message("My Podcast", OVERFLOW, VID, paginate=False)
        assert message.index_messages  # sanity: this set overflows the caption

        await send_track(
            bot,
            InMemoryCache(),
            chat_id=999,
            track=Track(VID, title="My Podcast", path=_audio(tmp_path)),
            message=message,
            progress=_progress(),
        )

        assert bot.send_message.await_args.kwargs["reply_to_message_id"] == 42

    async def test_a_caption_that_fits_sends_no_index(self, tmp_path: Path) -> None:
        bot = _bot()
        message = _build_audio_message(
            "Song", ((0, "A"), (60, "B")), VID, paginate=False
        )

        await send_track(
            bot,
            InMemoryCache(),
            chat_id=999,
            track=Track(VID, title="Song", path=_audio(tmp_path)),
            message=message,
            progress=_progress(),
        )

        bot.send_message.assert_not_called()

    async def test_an_index_failure_does_not_fail_the_send(
        self, tmp_path: Path
    ) -> None:
        bot = _bot()
        bot.send_message = AsyncMock(side_effect=NetworkError("timeout"))
        message = _build_audio_message("My Podcast", OVERFLOW, VID, paginate=False)

        sent = await send_track(
            bot,
            InMemoryCache(),
            chat_id=999,
            track=Track(VID, title="My Podcast", path=_audio(tmp_path)),
            message=message,
            progress=_progress(),
        )

        assert sent is bot.send_audio.return_value

    async def test_each_index_chunk_is_tried_after_a_failure(
        self, tmp_path: Path
    ) -> None:
        bot = _bot()
        calls = 0

        async def fail_first(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise NetworkError("timeout")
            return MagicMock(message_id=100 + calls)

        bot.send_message = AsyncMock(side_effect=fail_first)
        message = _build_audio_message("Podcast", MANY, VID, paginate=False)

        await send_track(
            bot,
            InMemoryCache(),
            chat_id=999,
            track=Track(VID, title="Podcast", path=_audio(tmp_path)),
            message=message,
            progress=_progress(),
        )

        assert bot.send_message.await_count > 1

    async def test_the_index_follows_a_file_id_resend_too(self) -> None:
        cache = InMemoryCache()
        await cache.store_file_id(VID, "OLD_FILE_ID")
        bot = _bot(sent_id=7)
        message = _build_audio_message("My Podcast", OVERFLOW, VID, paginate=False)

        await send_track(
            bot,
            cache,
            chat_id=999,
            track=Track(VID, title="My Podcast"),
            message=message,
            progress=_progress(),
        )

        assert bot.send_message.await_args.kwargs["reply_to_message_id"] == 7


class TestFinish:
    async def test_marks_done_then_deletes(self) -> None:
        progress = _progress()
        await finish(progress)
        progress.set_step.assert_awaited_once_with(Step.UPLOADING, StepStatus.DONE)
        progress.delete.assert_awaited_once()
