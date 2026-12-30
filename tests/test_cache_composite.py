"""Tests for src/cache/__init__.py — CompositeCache + create_cache factory.

Phase 3.
"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.chapters import TrackChapters
from src.cache import CompositeCache, create_cache, request_files
from src.cache.base import Eviction
from src.cache.disk import DiskCache
from src.cache.s3 import S3Cache
from tests.fakes import FakeRemoteTier


@pytest.fixture
def source_file(tmp_path: Path) -> Path:
    f = tmp_path / "source.m4a"
    f.write_bytes(b"composite_audio_data")
    return f


@pytest.fixture
def cached_disk_path(tmp_path: Path) -> Path:
    """A file that simulates an already-cached disk file."""
    p = tmp_path / "disk_cached.m4a"
    p.write_bytes(b"disk_cached_data")
    return p


def _make_mock_disk(
    *,
    get_return=None,
    exists_return=False,
    put_return=None,
    restore_return=None,
) -> AsyncMock:
    disk = AsyncMock(spec=DiskCache)
    disk.get.return_value = get_return
    disk.exists.return_value = exists_return
    disk.put.return_value = put_return
    disk.restore.return_value = restore_return
    return disk


def _make_mock_s3(
    *,
    get_return=None,
    exists_return=False,
    put_return=None,
) -> AsyncMock:
    s3 = AsyncMock(spec=S3Cache)
    s3.get.return_value = get_return
    s3.exists.return_value = exists_return
    s3.put.return_value = put_return
    s3.delete.return_value = True
    return s3


# ---------------------------------------------------------------------------
# get()
# ---------------------------------------------------------------------------


class TestCompositeCacheGet:
    async def test_composite_get_disk_hit(self, cached_disk_path: Path) -> None:
        """Disk hit: returns disk path immediately, S3 never queried."""
        disk = _make_mock_disk(get_return=cached_disk_path)
        s3 = _make_mock_s3()
        cache = CompositeCache(disk=disk, s3=s3)

        result = await cache.get("dQw4w9WgXcQ")

        assert result == cached_disk_path
        disk.get.assert_called_once_with("dQw4w9WgXcQ")
        s3.get.assert_not_called()

    async def test_composite_get_s3_fallback(
        self, tmp_path: Path, cached_disk_path: Path
    ) -> None:
        """Disk miss → S3 hit → backfills disk → returns S3-downloaded path."""
        s3_downloaded = tmp_path / "s3_download.m4a"
        s3_downloaded.write_bytes(b"s3_data")

        disk = _make_mock_disk(get_return=None, restore_return=cached_disk_path)
        s3 = _make_mock_s3(get_return=s3_downloaded)
        cache = CompositeCache(disk=disk, s3=s3)

        result = await cache.get("dQw4w9WgXcQ")

        assert result is not None
        s3.get.assert_called_once_with("dQw4w9WgXcQ")
        # A backfill is not fresh audio: restore keeps the sidecars, put does not.
        disk.restore.assert_called_once_with("dQw4w9WgXcQ", s3_downloaded)
        disk.put.assert_not_called()

    async def test_a_backfill_the_disk_refuses_returns_the_s3_copy(
        self, tmp_path: Path
    ) -> None:
        """Too large for the disk budget: send the downloaded copy instead (#55)."""
        s3_downloaded = tmp_path / "s3_download.m4a"
        s3_downloaded.write_bytes(b"X" * 200)
        disk = DiskCache(tmp_path / "disk", max_size_bytes=100)
        s3 = _make_mock_s3(get_return=s3_downloaded)
        cache = CompositeCache(disk=disk, s3=s3)

        result = await cache.get("dQw4w9WgXcQ")

        assert result == s3_downloaded
        assert result.exists()

    async def test_composite_get_full_miss(self) -> None:
        """Both disk and S3 miss → returns None."""
        disk = _make_mock_disk(get_return=None)
        s3 = _make_mock_s3(get_return=None)
        cache = CompositeCache(disk=disk, s3=s3)

        result = await cache.get("dQw4w9WgXcQ")

        assert result is None


# ---------------------------------------------------------------------------
# put()
# ---------------------------------------------------------------------------


class TestCompositeCachePut:
    async def test_composite_put_writes_both(
        self, source_file: Path, cached_disk_path: Path
    ) -> None:
        disk = _make_mock_disk(put_return=cached_disk_path)
        s3 = _make_mock_s3()
        cache = CompositeCache(disk=disk, s3=s3)

        result = await cache.put("dQw4w9WgXcQ", source_file)

        disk.put.assert_called_once_with("dQw4w9WgXcQ", source_file)
        # S3 receives disk_path (not original file_path) because disk.put may rename
        s3.put.assert_called_once_with("dQw4w9WgXcQ", cached_disk_path)
        # Returns the disk path
        assert result == cached_disk_path

    async def test_composite_put_s3_failure_nonfatal(
        self, source_file: Path, cached_disk_path: Path
    ) -> None:
        """S3 put raises → disk write still succeeds, no exception propagated."""
        disk = _make_mock_disk(put_return=cached_disk_path)
        s3 = _make_mock_s3()
        s3.put.side_effect = Exception("S3 is down")
        cache = CompositeCache(disk=disk, s3=s3)

        result = await cache.put("dQw4w9WgXcQ", source_file)

        disk.put.assert_called_once()
        assert result == cached_disk_path


# ---------------------------------------------------------------------------
# exists()
# ---------------------------------------------------------------------------


class TestCompositeCacheExists:
    async def test_composite_exists_disk_first_true(self) -> None:
        disk = _make_mock_disk(exists_return=True)
        s3 = _make_mock_s3(exists_return=False)
        cache = CompositeCache(disk=disk, s3=s3)

        assert await cache.exists("dQw4w9WgXcQ") is True
        disk.exists.assert_called_once_with("dQw4w9WgXcQ")
        s3.exists.assert_not_called()

    async def test_composite_exists_s3_fallback(self) -> None:
        disk = _make_mock_disk(exists_return=False)
        s3 = _make_mock_s3(exists_return=True)
        cache = CompositeCache(disk=disk, s3=s3)

        assert await cache.exists("dQw4w9WgXcQ") is True
        s3.exists.assert_called_once_with("dQw4w9WgXcQ")

    async def test_composite_exists_both_miss(self) -> None:
        disk = _make_mock_disk(exists_return=False)
        s3 = _make_mock_s3(exists_return=False)
        cache = CompositeCache(disk=disk, s3=s3)

        assert await cache.exists("dQw4w9WgXcQ") is False


# ---------------------------------------------------------------------------
# evict()
# ---------------------------------------------------------------------------


class TestCompositeCacheEvict:
    async def test_composite_evict_calls_both(self) -> None:
        disk = _make_mock_disk()
        disk.evict.return_value = Eviction.COMPLETE
        s3 = _make_mock_s3()
        cache = CompositeCache(disk=disk, s3=s3)

        assert await cache.evict("dQw4w9WgXcQ") is Eviction.COMPLETE

        disk.evict.assert_called_once_with("dQw4w9WgXcQ")
        # delete both deletes and reports whether it really happened.
        s3.delete.assert_called_once_with("dQw4w9WgXcQ")


# ---------------------------------------------------------------------------
# probe() and total_size_bytes()
# ---------------------------------------------------------------------------


class TestCompositeCacheProbe:
    async def test_probe_is_the_remote_tiers(self, tmp_path: Path) -> None:
        """Callers probe the cache, not cache.s3, so they need no isinstance."""
        remote = FakeRemoteTier(tmp_path / "remote")
        cache = CompositeCache(disk=DiskCache(tmp_path, 10**9), s3=remote)
        await cache.probe()

        remote.reachable = False
        with pytest.raises(ConnectionError):
            await cache.probe()


class TestCompositeCacheTotalSize:
    async def test_composite_total_size_is_the_disk_tiers(self) -> None:
        """The budget LRU enforces is a disk budget; S3 has none."""
        disk = _make_mock_disk()
        disk.total_size_bytes = AsyncMock(return_value=500)
        s3 = _make_mock_s3()
        cache = CompositeCache(disk=disk, s3=s3)

        assert await cache.total_size_bytes() == 500


# ---------------------------------------------------------------------------
# create_cache() factory
# ---------------------------------------------------------------------------


class TestCreateCacheFactory:
    def _make_settings(self, *, s3_enabled: bool, s3_bucket: str | None = None):
        settings = MagicMock()
        settings.S3_ENABLED = s3_enabled
        settings.S3_BUCKET = s3_bucket or "my-bucket"
        settings.AWS_REGION = "us-east-1"
        settings.CACHE_DIR = Path("/nonexistent/placeholder")  # overridden by tests
        settings.CACHE_MAX_SIZE_GB = 5.0
        return settings

    def test_composite_factory_disk_only(self, tmp_path: Path) -> None:
        settings = self._make_settings(s3_enabled=False)
        settings.CACHE_DIR = tmp_path / "cache"
        cache = create_cache(settings)
        assert isinstance(cache, DiskCache)

    def test_composite_factory_composite(self, tmp_path: Path) -> None:
        settings = self._make_settings(s3_enabled=True, s3_bucket="my-bucket")
        settings.CACHE_DIR = tmp_path / "cache"
        cache = create_cache(settings)
        assert isinstance(cache, CompositeCache)


# ---------------------------------------------------------------------------
# file_id delegation
# ---------------------------------------------------------------------------


class TestCompositeCacheFileId:
    async def test_get_file_id_delegates_to_disk(self) -> None:
        """CompositeCache.get_file_id delegates to disk cache."""
        disk = _make_mock_disk()
        disk.get_file_id = AsyncMock(return_value="AgACtest_id")
        s3 = _make_mock_s3()
        cache = CompositeCache(disk=disk, s3=s3)

        result = await cache.get_file_id("dQw4w9WgXcQ")
        assert result == "AgACtest_id"
        disk.get_file_id.assert_called_once_with("dQw4w9WgXcQ")

    async def test_store_file_id_delegates_to_disk(self) -> None:
        """CompositeCache.store_file_id delegates to disk cache."""
        disk = _make_mock_disk()
        disk.store_file_id = AsyncMock()
        s3 = _make_mock_s3()
        cache = CompositeCache(disk=disk, s3=s3)

        await cache.store_file_id("dQw4w9WgXcQ", "AgACtest_id")
        disk.store_file_id.assert_called_once_with("dQw4w9WgXcQ", "AgACtest_id")


class TestCompositeManualChapterEviction:
    """Hand-entered chapters are irreplaceable, so a partial reset keeps them."""

    @staticmethod
    def _composite(tmp_path: Path):
        disk = DiskCache(tmp_path / "disk", max_size_bytes=10**9)
        remote = FakeRemoteTier(tmp_path / "remote")
        return CompositeCache(disk=disk, s3=remote), disk, remote

    async def test_clean_eviction_drops_them(self, tmp_path: Path) -> None:
        cache, disk, _remote = self._composite(tmp_path)
        await disk.store_manual_chapters("AAAAAAAAAAA", ((0, "Intro"),))

        assert await cache.evict("AAAAAAAAAAA") is Eviction.COMPLETE

        assert await disk.get_manual_chapters("AAAAAAAAAAA") is None

    async def test_unconfirmed_s3_eviction_keeps_them(self, tmp_path: Path) -> None:
        """A delete S3 did not acknowledge means the reset was not clean."""
        cache, disk, remote = self._composite(tmp_path)
        src = tmp_path / "src.m4a"
        src.write_bytes(b"audio")
        await cache.put("AAAAAAAAAAA", src)
        await cache.store_file_id("AAAAAAAAAAA", "FILEID")
        await disk.store_manual_chapters("AAAAAAAAAAA", ((0, "Intro"),))
        remote.reachable = False

        assert await cache.evict("AAAAAAAAAAA") is Eviction.PARTIAL

        assert await disk.get_manual_chapters("AAAAAAAAAAA") == ((0, "Intro"),)
        # The local copy and the sidecars that go with it are still dropped.
        assert await disk.exists("AAAAAAAAAAA") is False
        assert await disk.get_file_id("AAAAAAAAAAA") is None

    async def test_probe_failure_is_not_treated_as_deletion(
        self, tmp_path: Path
    ) -> None:
        """An S3 outage makes exists() answer 'no' too, so eviction must key off
        the delete result rather than a follow-up probe."""
        cache, disk, _remote = self._composite(tmp_path)
        s3 = MagicMock()
        s3.delete = AsyncMock(return_value=False)
        s3.exists = AsyncMock(return_value=False)
        cache = CompositeCache(disk=disk, s3=s3)
        await disk.store_manual_chapters("AAAAAAAAAAA", ((0, "Intro"),))

        await cache.evict("AAAAAAAAAAA")

        assert await disk.get_manual_chapters("AAAAAAAAAAA") == ((0, "Intro"),)
        s3.exists.assert_not_called()


class TestCompositeRestoresChapters:
    """Audio restored from S3 comes back with its upstream chapters (#31)."""

    CHAPTERS = ((0, "Intro"), (95, "Verse"))

    @staticmethod
    def _composite(tmp_path: Path, budget: int = 150):
        disk = DiskCache(tmp_path / "disk", max_size_bytes=budget)
        remote = FakeRemoteTier(tmp_path / "remote")
        return CompositeCache(disk=disk, s3=remote), disk, remote

    @staticmethod
    def _audio(tmp_path: Path, vid: str) -> Path:
        src = tmp_path / f"{vid}.m4a"
        src.write_bytes(b"X" * 100)
        return src

    async def test_refresh_wins_over_slow_remote_read(self, tmp_path):
        cache, disk, remote = self._composite(tmp_path)
        vid = "AAAAAAAAAAA"
        await remote.put(vid, self._audio(tmp_path, vid))
        await remote.store_chapters(vid, ((0, "Old"),))
        started, release = asyncio.Event(), asyncio.Event()
        fetch = remote.get_chapters

        async def slow_read(key):
            old = await fetch(key)
            started.set()
            await release.wait()
            return old

        remote.get_chapters = slow_read
        restore = asyncio.create_task(cache.get(vid))
        await asyncio.wait_for(started.wait(), 2)
        update = asyncio.create_task(cache.store_chapters(vid, self.CHAPTERS))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(restore, update)
        assert await disk.get_chapters(vid) == await fetch(vid) == self.CHAPTERS

    @pytest.mark.parametrize("replace", [False, True])
    async def test_retry_after_outage_only_for_the_same_audio(self, tmp_path, replace):
        cache, disk, remote = self._composite(tmp_path)
        vid = "AAAAAAAAAAA"
        await remote.put(vid, self._audio(tmp_path, vid))
        remote.get_chapters = AsyncMock(side_effect=[OSError(), self.CHAPTERS])
        assert await cache.get(vid)
        assert disk.pending_chapters(vid).exists()
        if replace:
            await cache.put(vid, self._audio(tmp_path, vid))
        # Even a process restart must preserve the restore decision.
        cache = CompositeCache(disk, remote)
        expected = None if replace else self.CHAPTERS
        assert await cache.get_chapters(vid) == expected
        assert await disk.get_chapters(vid) == expected
        assert not disk.pending_chapters(vid).exists()
        assert remote.get_chapters.await_count == (1 if replace else 2)

    async def test_refresh_replicates_unchanged_legacy_chapters(self, tmp_path):
        cache, disk, remote = self._composite(tmp_path)
        vid = "AAAAAAAAAAA"
        await cache.put(vid, self._audio(tmp_path, vid))
        await disk.store_chapters(vid, self.CHAPTERS)
        assert await remote.get_chapters(vid) is None
        await TrackChapters(cache).refresh(vid, self.CHAPTERS)
        assert await remote.get_chapters(vid) == self.CHAPTERS

    @pytest.mark.parametrize("error", [None, RuntimeError, asyncio.CancelledError])
    async def test_request_releases_only_the_temp_copy(self, tmp_path, error):
        cache, disk, remote = self._composite(tmp_path, budget=50)
        vid = "AAAAAAAAAAA"
        await remote.put(vid, self._audio(tmp_path, vid))
        try:
            async with request_files():
                path = await cache.get(vid)
                assert path and path.exists()
                if error:
                    raise error()
        except (RuntimeError, asyncio.CancelledError) as exc:
            assert type(exc) is error
        assert not path.exists()
        assert await remote.exists(vid)
        disk.max_size_bytes = 150
        async with request_files():
            cached = await cache.get(vid)
        assert cached and cached.exists()

    async def test_lru_then_restore_brings_the_chapters_back(
        self, tmp_path: Path
    ) -> None:
        cache, disk, _remote = self._composite(tmp_path)
        await cache.put("AAAAAAAAAAA", self._audio(tmp_path, "AAAAAAAAAAA"))
        await cache.store_chapters("AAAAAAAAAAA", self.CHAPTERS)
        # A second track pushes the first one out of the 150-byte disk budget.
        await cache.put("BBBBBBBBBBB", self._audio(tmp_path, "BBBBBBBBBBB"))
        assert await disk.exists("AAAAAAAAAAA") is False
        assert await disk.get_chapters("AAAAAAAAAAA") is None

        restored = await cache.get("AAAAAAAAAAA")

        assert restored is not None and restored.exists()
        assert await cache.get_chapters("AAAAAAAAAAA") == self.CHAPTERS

    async def test_audio_uploaded_before_this_change_restores_without_them(
        self, tmp_path: Path
    ) -> None:
        cache, _disk, remote = self._composite(tmp_path)
        await remote.put("AAAAAAAAAAA", self._audio(tmp_path, "AAAAAAAAAAA"))

        assert await cache.get("AAAAAAAAAAA") is not None
        assert await cache.get_chapters("AAAAAAAAAAA") is None

    async def test_a_disk_sidecar_that_survived_wins(self, tmp_path: Path) -> None:
        cache, disk, remote = self._composite(tmp_path)
        await remote.put("AAAAAAAAAAA", self._audio(tmp_path, "AAAAAAAAAAA"))
        await remote.store_chapters("AAAAAAAAAAA", ((0, "Old"),))
        await disk.store_chapters("AAAAAAAAAAA", self.CHAPTERS)

        await cache.get("AAAAAAAAAAA")

        assert await cache.get_chapters("AAAAAAAAAAA") == self.CHAPTERS

    async def test_a_failed_s3_chapters_store_is_not_fatal(
        self, tmp_path: Path
    ) -> None:
        disk = DiskCache(tmp_path / "disk", max_size_bytes=10**9)
        s3 = _make_mock_s3()
        s3.store_chapters.side_effect = Exception("S3 is down")
        cache = CompositeCache(disk=disk, s3=s3)

        await cache.store_chapters("AAAAAAAAAAA", self.CHAPTERS)

        assert await cache.get_chapters("AAAAAAAAAAA") == self.CHAPTERS

    async def test_a_failed_restore_still_returns_the_audio(
        self, tmp_path: Path
    ) -> None:
        s3_copy = tmp_path / "s3_copy.m4a"
        s3_copy.write_bytes(b"audio")
        disk = DiskCache(tmp_path / "disk", max_size_bytes=10**9)
        s3 = _make_mock_s3(get_return=s3_copy)
        s3.get_chapters.side_effect = Exception("S3 is down")
        cache = CompositeCache(disk=disk, s3=s3)

        restored = await cache.get("AAAAAAAAAAA")

        assert restored is not None and restored.exists()

    async def test_hand_entered_chapters_never_go_to_s3(self, tmp_path: Path) -> None:
        """LRU keeps them on disk; S3 only ever sees the upstream set."""
        disk = DiskCache(tmp_path / "disk", max_size_bytes=10**9)
        s3 = _make_mock_s3()
        cache = CompositeCache(disk=disk, s3=s3)

        await cache.store_manual_chapters("AAAAAAAAAAA", self.CHAPTERS)

        s3.store_chapters.assert_not_called()

    async def test_chapters_read_while_the_audio_is_only_in_s3(
        self, tmp_path: Path
    ) -> None:
        """/chapters and /refresh read chapters without fetching the audio."""
        cache, disk, remote = self._composite(tmp_path)
        await remote.put("AAAAAAAAAAA", self._audio(tmp_path, "AAAAAAAAAAA"))
        await remote.store_chapters("AAAAAAAAAAA", self.CHAPTERS)

        assert await cache.get_chapters("AAAAAAAAAAA") == self.CHAPTERS
        assert await disk.get_chapters("AAAAAAAAAAA") is None, "no orphan sidecar"

    async def test_s3_is_not_asked_when_the_audio_is_on_disk(
        self, tmp_path: Path
    ) -> None:
        """With the audio on disk, no sidecar means the track has no chapters."""
        disk = DiskCache(tmp_path / "disk", max_size_bytes=10**9)
        s3 = _make_mock_s3()
        cache = CompositeCache(disk=disk, s3=s3)
        await disk.put("AAAAAAAAAAA", self._audio(tmp_path, "AAAAAAAAAAA"))

        assert await cache.get_chapters("AAAAAAAAAAA") is None
        s3.get_chapters.assert_not_called()

    async def test_a_refused_backfill_leaves_no_orphan_sidecar(
        self, tmp_path: Path
    ) -> None:
        cache, disk, remote = self._composite(tmp_path, budget=50)
        await remote.put("AAAAAAAAAAA", self._audio(tmp_path, "AAAAAAAAAAA"))
        await remote.store_chapters("AAAAAAAAAAA", self.CHAPTERS)

        assert await cache.get("AAAAAAAAAAA") is not None  # too large: S3 copy

        assert not list((tmp_path / "disk").glob("*.chapters.json"))

    async def test_new_audio_drops_the_old_chapters_from_s3(
        self, tmp_path: Path
    ) -> None:
        """A /redownload whose S3 delete failed must not let the old edit's
        chapters come back with the new audio when it reports none."""
        cache, disk, remote = self._composite(tmp_path, budget=10**9)
        await cache.put("AAAAAAAAAAA", self._audio(tmp_path, "AAAAAAAAAAA"))
        await cache.store_chapters("AAAAAAAAAAA", ((0, "Old edit"),))
        remote.reachable = False
        assert await cache.evict("AAAAAAAAAAA") is Eviction.PARTIAL
        remote.reachable = True

        # The new download reports no chapters, so nothing is stored for it.
        await cache.put("AAAAAAAAAAA", self._audio(tmp_path, "AAAAAAAAAAA"))
        await disk.evict_audio("AAAAAAAAAAA")  # LRU, days later

        assert await cache.get("AAAAAAAAAAA") is not None
        assert await cache.get_chapters("AAAAAAAAAAA") is None


class TestCompositeBackfillNeverReturnsAMissingPath:
    async def test_a_restore_that_lost_the_file_returns_nothing(
        self, tmp_path: Path
    ) -> None:
        """disk.restore can fail after moving the S3 copy (another put's
        eviction). get must not hand back the old path (#55)."""
        s3_copy = tmp_path / "s3_copy.m4a"
        s3_copy.write_bytes(b"audio")
        disk = _make_mock_disk(get_return=None)

        async def restore_that_loses_the_file(video_id: str, path: Path) -> Path:
            path.unlink()
            raise FileNotFoundError("evicted while it was stored")

        disk.restore.side_effect = restore_that_loses_the_file
        cache = CompositeCache(disk=disk, s3=_make_mock_s3(get_return=s3_copy))

        assert await cache.get("dQw4w9WgXcQ") is None


class TestCompositeChangesOneTrackAtATime:
    """A backfill, a put and an evict of one track do not interleave."""

    VID = "AAAAAAAAAAA"

    @pytest.fixture
    async def slow_backfill(self, tmp_path: Path):
        """A get stuck after fetching the old audio from S3, and its release."""
        remote = FakeRemoteTier(tmp_path / "remote")
        disk = DiskCache(tmp_path / "disk", max_size_bytes=10**9)
        cache = CompositeCache(disk=disk, s3=remote)
        await remote.put(self.VID, self._audio(tmp_path, b"old"))
        await remote.store_chapters(self.VID, ((0, "Old"),))

        fetched, release = asyncio.Event(), asyncio.Event()
        fetch = remote.get

        async def slow_get(video_id: str) -> Path | None:
            path = await fetch(video_id)
            fetched.set()
            await release.wait()
            return path

        remote.get = slow_get
        backfill = asyncio.create_task(cache.get(self.VID))
        await fetched.wait()
        return cache, backfill, release

    @staticmethod
    def _audio(tmp_path: Path, data: bytes) -> Path:
        src = tmp_path / "src.m4a"
        src.write_bytes(data)
        return src

    @staticmethod
    async def _start(coroutine) -> asyncio.Task:
        """Start *coroutine* and let it run as far as it can get."""
        task = asyncio.create_task(coroutine)
        for _ in range(5):
            await asyncio.sleep(0)
        return task

    async def test_a_put_is_not_undone_by_a_backfill_already_running(
        self, tmp_path: Path, slow_backfill
    ) -> None:
        cache, backfill, release = slow_backfill
        put = await self._start(cache.put(self.VID, self._audio(tmp_path, b"new")))
        assert not put.done()

        release.set()
        await asyncio.gather(backfill, put)

        got = await cache.get(self.VID)
        assert got is not None and got.read_bytes() == b"new"
        assert await cache.get_chapters(self.VID) is None

    async def test_an_evict_is_not_undone_by_a_backfill_already_running(
        self, slow_backfill
    ) -> None:
        cache, backfill, release = slow_backfill
        evict = await self._start(cache.evict(self.VID))
        assert not evict.done()

        release.set()
        assert await evict is Eviction.COMPLETE
        await backfill

        assert await cache.exists(self.VID) is False
        assert await cache.get_chapters(self.VID) is None

    async def test_a_disk_hit_does_not_wait_for_a_put_s_s3_upload(
        self, tmp_path: Path
    ) -> None:
        remote = FakeRemoteTier(tmp_path / "remote")
        cache = CompositeCache(disk=DiskCache(tmp_path / "disk", 10**9), s3=remote)
        uploading, release = asyncio.Event(), asyncio.Event()

        async def slow_put(video_id: str, file_path: Path) -> None:
            uploading.set()
            await release.wait()

        remote.put = slow_put
        put = asyncio.create_task(cache.put(self.VID, self._audio(tmp_path, b"new")))
        await uploading.wait()

        got = await asyncio.wait_for(cache.get(self.VID), timeout=1)
        assert got is not None and got.read_bytes() == b"new"

        release.set()
        await put
