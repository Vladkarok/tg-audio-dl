"""Getting a track into a chat: file_id or upload, index follow-ups, finish."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import NetworkError

from src.bot.captions import AudioMessage, build_audio_message
from src.bot.delivery import Track, finish, send_downloaded_track, send_track
from src.bot.media import AudioTags
from src.bot.progress import ProgressManager, Step, StepStatus
from src.cache.base import EntryTooLargeError
from src.cache.memory import InMemoryCache
from src.downloader.client import DownloadResult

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
        patch(
            "src.bot.delivery.read_tags",
            return_value=AudioTags("Tag Title", "Tag Artist"),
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
        assert Path(uploaded["audio"]).name == "Song.m4a"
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

    @pytest.mark.parametrize(("mib", "seconds"), [(1, 300), (481, 301), (2000, 1060)])
    async def test_upload_timeout(self, tmp_path: Path, mib: int, seconds: int) -> None:
        # PTB uploads use a separate 20 s media write timeout unless the call
        # passes its own; long tracks need the 300 s.
        path = _audio(tmp_path)
        with path.open("r+b") as audio:
            audio.truncate(mib * 1024 * 1024)
        bot = _bot()
        await send_track(
            bot,
            InMemoryCache(),
            chat_id=1,
            track=Track(VID, title="Song", path=path),
            message=AudioMessage(caption="Song"),
            progress=None,
        )
        assert bot.send_audio.await_args.kwargs["read_timeout"] == seconds
        assert bot.send_audio.await_args.kwargs["write_timeout"] == 300


class TestWhichFileIsUploaded:
    async def test_a_file_evicted_since_lookup_is_fetched_again(
        self, tmp_path: Path
    ) -> None:
        # LRU can evict the file while a stale file_id send times out.
        cache = InMemoryCache()
        current = tmp_path / "current" / f"{VID}.m4a"
        current.parent.mkdir()
        current.write_bytes(b"re-cached")
        await cache.put(VID, current)
        await cache.store_file_id(VID, "STALE")  # after put, which drops it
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
        sent = bot.send_audio.await_args_list[1].kwargs["audio"]
        assert Path(sent).name == "Song.m4a"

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
        message = build_audio_message("My Podcast", OVERFLOW, VID, paginate=False)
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
        message = build_audio_message(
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
        message = build_audio_message("My Podcast", OVERFLOW, VID, paginate=False)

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
        message = build_audio_message("Podcast", MANY, VID, paginate=False)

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
        message = build_audio_message("My Podcast", OVERFLOW, VID, paginate=False)

        await send_track(
            bot,
            cache,
            chat_id=999,
            track=Track(VID, title="My Podcast"),
            message=message,
            progress=_progress(),
        )

        assert bot.send_message.await_args.kwargs["reply_to_message_id"] == 7


class TestSendDownloadedTrack:
    NEW = tuple((i * 60, f"New {i} {'x' * 40}") for i in range(60))
    OLD = ((0, "Old"),)

    def _result(self, tmp_path: Path, chapters=NEW) -> DownloadResult:
        path = tmp_path / "download" / f"{VID}.token.m4a"
        path.parent.mkdir()
        path.write_bytes(b"new audio")
        return DownloadResult(
            file_path=path,
            video_id=VID,
            title="Song",
            artist="Artist",
            duration_seconds=3600,
            thumbnail_url=None,
            file_size_bytes=9,
            chapters=chapters,
        )

    async def _cached_before(self, tmp_path: Path, manual=None) -> InMemoryCache:
        """A cache holding an older copy of the track, with its sidecars."""
        cache = InMemoryCache()
        await cache.put(VID, _audio(tmp_path))
        await cache.store_file_id(VID, "OLD_FILE_ID")
        await cache.store_chapters(VID, self.OLD)
        if manual is not None:
            await cache.store_manual_chapters(VID, manual)
        return cache

    @staticmethod
    def _refuses_to_store(cache: InMemoryCache) -> InMemoryCache:
        cache.put = AsyncMock(side_effect=EntryTooLargeError(9, 1))  # type: ignore[method-assign]
        return cache

    async def test_it_is_cached_with_its_chapters_and_file_id(
        self, tmp_path: Path
    ) -> None:
        cache = await self._cached_before(tmp_path)
        result = self._result(tmp_path)
        bot = _bot()

        assert await send_downloaded_track(
            bot, cache, chat_id=1, result=result, paginate=True
        )

        bot.send_audio.assert_awaited_once()  # the old file_id was not tried
        sent = bot.send_audio.await_args.kwargs
        assert sent["title"] == "Song"
        assert sent["performer"] == "Artist"
        assert sent["duration"] == 3600
        assert "New 0" in sent["caption"]
        assert sent["reply_markup"] is not None
        assert await cache.get(VID) == result.file_path
        assert await cache.get_chapters(VID) == self.NEW
        assert await cache.get_file_id(VID) == "NEW_FILE_ID"

    async def test_an_uncached_upload_leaves_the_older_entry_alone(
        self, tmp_path: Path
    ) -> None:
        cache = self._refuses_to_store(await self._cached_before(tmp_path))
        bot = _bot()
        uploaded: list[bytes] = []

        async def send_audio(**kwargs):
            uploaded.append(Path(kwargs["audio"]).read_bytes())
            return MagicMock(message_id=42, audio=MagicMock(file_id="NEW_FILE_ID"))

        bot.send_audio = AsyncMock(side_effect=send_audio)

        result = self._result(tmp_path)
        assert await send_downloaded_track(
            bot, cache, chat_id=1, result=result, paginate=True
        )

        assert not result.file_path.exists(), "uncached temp file must be cleaned up"
        assert uploaded == [b"new audio"]
        # The new list is not stored, so it goes out without page buttons.
        assert bot.send_audio.await_args.kwargs["reply_markup"] is None
        assert "New 59" in bot.send_message.await_args.kwargs["text"]
        # What is stored still describes the audio that is stored.
        old = await cache.get(VID)
        assert old is not None and old.read_bytes() == b"fake audio"
        assert await cache.get_file_id(VID) == "OLD_FILE_ID"
        assert await cache.get_chapters(VID) == self.OLD

    async def test_an_uncached_upload_cleans_up_even_when_send_fails(
        self, tmp_path: Path
    ) -> None:
        cache = self._refuses_to_store(await self._cached_before(tmp_path))
        bot = _bot()
        bot.send_audio = AsyncMock(side_effect=RuntimeError("upload failed"))
        result = self._result(tmp_path)

        with pytest.raises(RuntimeError, match="upload failed"):
            await send_downloaded_track(
                bot, cache, chat_id=1, result=result, paginate=True
            )

        assert not result.file_path.exists()

    async def test_an_uncached_upload_still_shows_the_manual_set(
        self, tmp_path: Path
    ) -> None:
        manual = tuple((i * 60, f"Curated {i} {'x' * 40}") for i in range(60))
        cache = self._refuses_to_store(await self._cached_before(tmp_path, manual))
        bot = _bot()

        await send_downloaded_track(
            bot, cache, chat_id=1, result=self._result(tmp_path), paginate=True
        )

        sent = bot.send_audio.await_args.kwargs
        assert "Curated 0" in sent["caption"]
        assert sent["reply_markup"] is not None  # its pages are stored

    async def test_a_failed_upload_leaves_nothing_of_the_replaced_audio(
        self, tmp_path: Path
    ) -> None:
        """The next request must not resend the old file or caption."""
        cache = await self._cached_before(tmp_path)
        bot = _bot()
        bot.send_audio = AsyncMock(side_effect=NetworkError("boom"))

        with pytest.raises(NetworkError):
            await send_downloaded_track(
                bot,
                cache,
                chat_id=1,
                result=self._result(tmp_path, chapters=None),
                paginate=True,
            )

        stored = await cache.get(VID)
        assert stored is not None and stored.read_bytes() == b"new audio"
        assert await cache.get_file_id(VID) is None
        assert await cache.get_chapters(VID) is None

    async def test_a_file_that_is_gone_is_reported_not_raised(
        self, tmp_path: Path
    ) -> None:
        result = self._result(tmp_path)
        result.file_path.unlink()
        bot = _bot()

        assert not await send_downloaded_track(
            bot, InMemoryCache(), chat_id=1, result=result, paginate=True
        )
        bot.send_audio.assert_not_called()


class TestFinish:
    async def test_marks_done_then_deletes(self) -> None:
        progress = _progress()
        await finish(progress)
        progress.set_step.assert_awaited_once_with(Step.UPLOADING, StepStatus.DONE)
        progress.delete.assert_awaited_once()


class TestTheUploadDoesNotReadTheFileIntoMemory:
    """python-telegram-bot reads an open handle fully into memory.

    MAX_FILE_SIZE_MB defaults to 2000 and the container is capped at 512 MB,
    so a long track was an OOM kill. Sending a path lets the local Bot API
    server read the file itself.
    """

    async def test_a_path_is_sent_not_an_open_handle(self, tmp_path: Path) -> None:
        bot = _bot()
        await send_track(
            bot,
            InMemoryCache(),
            chat_id=1,
            track=Track(VID, title="Song", path=_audio(tmp_path)),
            message=AudioMessage(caption="Song"),
            progress=None,
        )
        sent = bot.send_audio.await_args.kwargs["audio"]
        assert isinstance(sent, Path), f"sent {type(sent).__name__}, not a path"
        assert not hasattr(sent, "read")

    async def test_the_sent_path_carries_the_download_filename(
        self, tmp_path: Path
    ) -> None:
        # The name the user gets when saving is the basename of what we send.
        bot = _bot()
        seen: list[tuple[str, bytes]] = []

        async def capture(**kw):
            path = Path(kw["audio"])
            # Read during the send: the link is removed once it returns.
            seen.append((path.name, path.read_bytes()))
            return MagicMock(message_id=1, audio=MagicMock(file_id="F"))

        bot.send_audio = AsyncMock(side_effect=capture)
        await send_track(
            bot,
            InMemoryCache(),
            chat_id=1,
            track=Track(
                VID,
                title="Rick Astley - Never Gonna Give You Up",
                path=_audio(tmp_path),
            ),
            message=AudioMessage(caption="x"),
            progress=None,
        )
        # Same bytes as the cached file, reached under the track's name.
        assert seen == [("Rick Astley - Never Gonna Give You Up.m4a", b"fake audio")]

    async def test_the_link_is_removed_after_the_send(self, tmp_path: Path) -> None:
        bot = _bot()
        sent_path: list[Path] = []
        bot.send_audio = AsyncMock(
            side_effect=lambda **kw: (
                sent_path.append(Path(kw["audio"]))
                or MagicMock(message_id=1, audio=MagicMock(file_id="F"))
            )
        )
        await send_track(
            bot,
            InMemoryCache(),
            chat_id=1,
            track=Track(VID, title="Song", path=_audio(tmp_path)),
            message=AudioMessage(caption="Song"),
            progress=None,
        )
        assert sent_path and not sent_path[0].exists()
        assert not list(tmp_path.glob(".uploads/*/*"))

    async def test_the_link_is_removed_even_when_the_send_fails(
        self, tmp_path: Path
    ) -> None:
        bot = _bot()
        bot.send_audio = AsyncMock(side_effect=NetworkError("boom"))
        with pytest.raises(NetworkError):
            await send_track(
                bot,
                InMemoryCache(),
                chat_id=1,
                track=Track(VID, title="Song", path=_audio(tmp_path)),
                message=AudioMessage(caption="Song"),
                progress=None,
            )
        assert not list(tmp_path.glob(".uploads/*/*"))

    async def test_a_track_still_goes_out_when_linking_fails(
        self, tmp_path: Path
    ) -> None:
        bot = _bot()
        audio = _audio(tmp_path)
        with patch.object(Path, "hardlink_to", side_effect=OSError("cross-device")):
            await send_track(
                bot,
                InMemoryCache(),
                chat_id=1,
                track=Track(VID, title="Song", path=audio),
                message=AudioMessage(caption="Song"),
                progress=None,
            )
        # Falls back to the cached file's own name rather than failing.
        assert Path(bot.send_audio.await_args.kwargs["audio"]) == audio


def test_delivery_links_where_the_startup_sweep_looks(tmp_path: Path) -> None:
    """delivery makes upload links in <cache>/.uploads; post_init sweeps
    Settings.upload_links_dir at startup. If the names drift, crash leftovers
    are never swept."""
    from src.bot import delivery
    from src.config import Settings

    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",  # noqa: S106 — a dummy token
        CACHE_DIR=tmp_path,
    )
    assert settings.upload_links_dir == tmp_path / delivery._UPLOAD_LINK_DIR
