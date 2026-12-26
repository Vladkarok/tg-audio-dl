"""Tests for src/cache/disk.py — Phase 3."""

import asyncio
import contextlib
import errno
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.cache import disk as disk_module
from src.cache.base import EntryTooLargeError
from src.cache.disk import DiskCache
from src.utils.media_files import InvalidCacheKeyError


@pytest.fixture
def cache_dir(tmp_path: Path) -> Path:
    return tmp_path / "cache"


@pytest.fixture
def source_file(tmp_path: Path) -> Path:
    """A small fake .m4a source file to put into cache."""
    f = tmp_path / "source.m4a"
    f.write_bytes(b"audio_data_1234")
    return f


@pytest.fixture
def disk_cache(cache_dir: Path) -> DiskCache:
    return DiskCache(cache_dir=cache_dir, max_size_bytes=10 * 1024 * 1024)


# ---------------------------------------------------------------------------
# put / get / exists / evict
# ---------------------------------------------------------------------------


class TestDiskCachePutGetExistsEvict:
    async def test_disk_put_creates_file(
        self, disk_cache: DiskCache, source_file: Path
    ) -> None:
        result = await disk_cache.put("dQw4w9WgXcQ", source_file)
        assert result.exists()
        assert result.parent == disk_cache.cache_dir
        assert result.name == "dQw4w9WgXcQ.m4a"

    async def test_disk_get_returns_path(
        self, disk_cache: DiskCache, source_file: Path
    ) -> None:
        await disk_cache.put("dQw4w9WgXcQ", source_file)
        result = await disk_cache.get("dQw4w9WgXcQ")
        assert result is not None
        assert result.exists()

    async def test_disk_get_returns_none_for_missing(
        self, disk_cache: DiskCache
    ) -> None:
        result = await disk_cache.get("missingVidX")
        assert result is None

    async def test_disk_exists_true(
        self, disk_cache: DiskCache, source_file: Path
    ) -> None:
        await disk_cache.put("dQw4w9WgXcQ", source_file)
        assert await disk_cache.exists("dQw4w9WgXcQ") is True

    async def test_disk_exists_false(self, disk_cache: DiskCache) -> None:
        assert await disk_cache.exists("missingVidX") is False

    async def test_disk_evict_removes_file(
        self, disk_cache: DiskCache, source_file: Path
    ) -> None:
        await disk_cache.put("dQw4w9WgXcQ", source_file)
        await disk_cache.evict("dQw4w9WgXcQ")
        assert await disk_cache.exists("dQw4w9WgXcQ") is False

    async def test_disk_evict_nonexistent_is_safe(self, disk_cache: DiskCache) -> None:
        # Must not raise
        await disk_cache.evict("missingVidX")

    async def test_disk_total_size(self, disk_cache: DiskCache, tmp_path: Path) -> None:
        f1 = tmp_path / "a.m4a"
        f2 = tmp_path / "b.m4a"
        f1.write_bytes(b"A" * 100)
        f2.write_bytes(b"B" * 200)
        await disk_cache.put("AAAAAAAAAAA", f1)
        await disk_cache.put("BBBBBBBBBBB", f2)
        total = await disk_cache.total_size_bytes()
        assert total == 300

    async def test_disk_total_size_empty_dir(self, tmp_path: Path) -> None:
        """total_size_bytes() returns 0 when cache directory does not exist."""
        cache = DiskCache(cache_dir=tmp_path / "nonexistent_cache", max_size_bytes=1024)
        assert await cache.total_size_bytes() == 0


# ---------------------------------------------------------------------------
# Directory creation
# ---------------------------------------------------------------------------


class TestDiskCacheDirCreation:
    async def test_disk_creates_cache_dir_if_missing(self, tmp_path: Path) -> None:
        new_dir = tmp_path / "deep" / "nested" / "cache"
        assert not new_dir.exists()
        cache = DiskCache(cache_dir=new_dir, max_size_bytes=1024)
        source = tmp_path / "src.m4a"
        source.write_bytes(b"x")
        await cache.put("dQw4w9WgXcQ", source)
        assert new_dir.exists()


# ---------------------------------------------------------------------------
# LRU eviction
# ---------------------------------------------------------------------------


class TestDiskCacheLRUEviction:
    async def test_disk_lru_eviction_on_overflow(self, tmp_path: Path) -> None:
        """Put three 100-byte files into a 250-byte cache.
        The oldest-accessed file should be evicted to make room."""
        cache_dir = tmp_path / "lru_cache"
        cache = DiskCache(cache_dir=cache_dir, max_size_bytes=250)

        files = []
        for _i, vid in enumerate(["AAAAAAAAAAA", "BBBBBBBBBBB", "CCCCCCCCCCC"]):
            f = tmp_path / f"{vid}.m4a"
            f.write_bytes(b"X" * 100)
            files.append((vid, f))

        # Put first two — total 200 bytes, within limit
        await cache.put(files[0][0], files[0][1])
        # Small sleep so access times differ even on fast filesystems
        await asyncio.sleep(0.01)
        await cache.put(files[1][0], files[1][1])
        await asyncio.sleep(0.01)

        # Access first file to make it more-recently-used than the second
        await cache.get(files[0][0])
        await asyncio.sleep(0.01)

        # Put third file — total would be 300 > 250, so LRU (second) must go
        await cache.put(files[2][0], files[2][1])

        remaining = list(cache_dir.glob("*.m4a"))
        remaining_names = {p.stem for p in remaining}

        assert "BBBBBBBBBBB" not in remaining_names, (
            "LRU file (BBBBBBBBBBB) should have been evicted"
        )
        assert "AAAAAAAAAAA" in remaining_names
        assert "CCCCCCCCCCC" in remaining_names

    async def test_disk_get_updates_access_time(
        self, disk_cache: DiskCache, source_file: Path
    ) -> None:
        """get() must update the file's access time so LRU ordering works."""
        await disk_cache.put("dQw4w9WgXcQ", source_file)
        cached_path = disk_cache.cache_dir / "dQw4w9WgXcQ.m4a"

        before = cached_path.stat().st_atime
        await asyncio.sleep(0.05)
        await disk_cache.get("dQw4w9WgXcQ")
        after = cached_path.stat().st_atime

        assert after >= before, "access time should be updated after get()"


class TestPutNeverReturnsAMissingPath:
    """put's caller sends the path it gets back, so it must still exist (#55)."""

    async def test_a_file_larger_than_the_budget_is_refused_up_front(
        self, tmp_path: Path
    ) -> None:
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=100)
        kept = tmp_path / "AAAAAAAAAAA.m4a"
        kept.write_bytes(b"K" * 50)
        await cache.put("AAAAAAAAAAA", kept)
        big = tmp_path / "big.m4a"
        big.write_bytes(b"B" * 101)

        with pytest.raises(EntryTooLargeError):
            await cache.put("BBBBBBBBBBB", big)

        assert big.exists(), "the caller can still send the file uncached"
        assert await cache.exists("BBBBBBBBBBB") is False
        assert await cache.exists("AAAAAAAAAAA") is True, "nothing evicted for it"

    async def test_a_file_exactly_the_budget_is_stored(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=100)
        src = tmp_path / "src.m4a"
        src.write_bytes(b"X" * 100)

        stored = await cache.put("AAAAAAAAAAA", src)

        assert stored.exists()

    async def test_a_failing_eviction_still_returns_the_stored_file(
        self, tmp_path: Path, source_file: Path
    ) -> None:
        """The file has moved by then, so raising would leave the caller's
        fallback pointing at a source path that is gone."""
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)

        with patch.object(cache, "evict_lru_if_needed", side_effect=OSError("io")):
            stored = await cache.put("dQw4w9WgXcQ", source_file)

        assert stored.exists()
        assert not source_file.exists()

    async def test_the_new_file_outlives_entries_read_while_it_downloaded(
        self, tmp_path: Path
    ) -> None:
        """A long download keeps the atime it was created with. It must not be
        the victim of the eviction its own put triggers."""
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=150)
        recent = tmp_path / "AAAAAAAAAAA.m4a"
        recent.write_bytes(b"A" * 100)
        await cache.put("AAAAAAAAAAA", recent)
        await cache.get("AAAAAAAAAAA")
        slow = tmp_path / "BBBBBBBBBBB.m4a"
        slow.write_bytes(b"B" * 100)
        hour_ago = time.time() - 3600
        os.utime(slow, (hour_ago, hour_ago))

        stored = await cache.put("BBBBBBBBBBB", slow)

        assert stored.exists()
        assert await cache.exists("AAAAAAAAAAA") is False


# ---------------------------------------------------------------------------
# Security: video_id validation
# ---------------------------------------------------------------------------


class TestDiskCacheVideoIdValidation:
    @pytest.mark.parametrize(
        "bad_id",
        [
            "../etc/passwd",
            "../../secret",
            "has space   ",
            "has/slash!!",
            "",
            "a" * 65,  # exceeds 64-char limit
        ],
    )
    async def test_put_rejects_invalid_video_id(
        self, disk_cache: DiskCache, source_file: Path, bad_id: str
    ) -> None:
        with pytest.raises(InvalidCacheKeyError):
            await disk_cache.put(bad_id, source_file)

    @pytest.mark.parametrize(
        "bad_id",
        [
            "../etc/passwd",
            "has/slash!!",
            "a" * 65,
        ],
    )
    async def test_get_rejects_invalid_video_id(
        self, disk_cache: DiskCache, bad_id: str
    ) -> None:
        with pytest.raises(InvalidCacheKeyError):
            await disk_cache.get(bad_id)

    @pytest.mark.parametrize(
        "valid_id",
        [
            "dQw4w9WgXcQ",  # YouTube 11-char ID
            "sc_artist_track-name",  # SoundCloud slug
            "a" * 64,  # max length
        ],
    )
    async def test_put_accepts_valid_video_id(
        self, disk_cache: DiskCache, source_file: Path, valid_id: str
    ) -> None:
        result = await disk_cache.put(valid_id, source_file)
        assert result.exists()


# ---------------------------------------------------------------------------
# Race-condition defensive branches
# ---------------------------------------------------------------------------


def _place_file_directly(cache: DiskCache, video_id: str, data: bytes) -> Path:
    """Write a file directly into cache dir without triggering put/eviction."""
    cache.cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache.cache_dir / f"{video_id}.m4a"
    dest.write_bytes(data)
    return dest


class TestDiskCacheFileId:
    async def test_get_file_id_returns_none_when_not_stored(
        self, tmp_path: Path
    ) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        result = await cache.get_file_id("dQw4w9WgXcQ")
        assert result is None

    async def test_store_and_get_file_id(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        await cache.store_file_id("dQw4w9WgXcQ", "AgACAgIA_test_file_id")
        result = await cache.get_file_id("dQw4w9WgXcQ")
        assert result == "AgACAgIA_test_file_id"

    async def test_evict_removes_fid_file(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        # Create fake .m4a and .fid
        (tmp_path / "dQw4w9WgXcQ.m4a").write_bytes(b"fake")
        await cache.store_file_id("dQw4w9WgXcQ", "some_file_id")
        await cache.evict("dQw4w9WgXcQ")
        assert await cache.get_file_id("dQw4w9WgXcQ") is None

    async def test_get_file_id_rejects_invalid_video_id(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        with pytest.raises(InvalidCacheKeyError):
            await cache.get_file_id("../evil")

    async def test_store_file_id_rejects_invalid_video_id(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        with pytest.raises(InvalidCacheKeyError):
            await cache.store_file_id("../evil", "some_id")

    async def test_total_size_excludes_fid_files(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        (tmp_path / "dQw4w9WgXcQ.m4a").write_bytes(b"x" * 100)
        await cache.store_file_id("dQw4w9WgXcQ", "some_id")
        size = await cache.total_size_bytes()
        assert size == 100  # .fid not counted


class TestDiskCacheRaceConditions:
    async def test_total_size_tolerates_vanished_file(self, tmp_path: Path) -> None:
        """total_size_bytes() silently ignores a file that disappears mid-scan
        (covers the FileNotFoundError branch in total_size_bytes)."""
        cache = DiskCache(cache_dir=tmp_path / "race_cache", max_size_bytes=1024)
        _place_file_directly(cache, "dQw4w9WgXcQ", b"X" * 50)
        target_name = "dQw4w9WgXcQ.m4a"

        path_type = type(cache.cache_dir / "dQw4w9WgXcQ.m4a")
        original_stat = path_type.stat
        call_count = 0

        def _patched(self, *args, **kwargs):
            nonlocal call_count
            if self.name == target_name:
                call_count += 1
            if self.name == target_name and call_count == 1:
                raise FileNotFoundError("vanished during total_size scan")
            return original_stat(self, *args, **kwargs)

        with patch.object(path_type, "stat", _patched):
            total = await cache.total_size_bytes()

        assert total == 0

    async def test_evict_lru_tolerates_vanished_file_during_stat(
        self, tmp_path: Path
    ) -> None:
        """evict_lru_if_needed() skips files that vanish during stat collection
        (covers FileNotFoundError in the LRU gather-stats loop).

        Call order when one oversize file is present:
          1: stat in total_size_bytes  → succeeds (total > limit)
          2: stat in LRU gather loop   → raise FileNotFoundError
        """
        cache = DiskCache(cache_dir=tmp_path / "lru_race1", max_size_bytes=50)
        _place_file_directly(cache, "dQw4w9WgXcQ", b"X" * 100)
        target_name = "dQw4w9WgXcQ.m4a"

        path_type = type(cache.cache_dir / "dQw4w9WgXcQ.m4a")
        original_stat = path_type.stat
        call_count = 0

        def _patched(self, *args, **kwargs):
            nonlocal call_count
            if self.name == target_name:
                call_count += 1
            if self.name == target_name and call_count == 2:
                raise FileNotFoundError("gone during LRU stat collection")
            return original_stat(self, *args, **kwargs)

        with patch.object(path_type, "stat", _patched):
            await cache.evict_lru_if_needed()  # must not raise

    async def test_evict_lru_tolerates_vanished_file_during_unlink(
        self, tmp_path: Path
    ) -> None:
        """evict_lru_if_needed() skips files that vanish just before unlink
        (covers FileNotFoundError in the eviction inner loop).

        Call order when one oversize file is present:
          1: stat in total_size_bytes  → succeeds (total > limit)
          2: stat in LRU gather loop   → succeeds (file added to stats list)
          3: stat before unlink        → raise FileNotFoundError
        """
        cache = DiskCache(cache_dir=tmp_path / "lru_race2", max_size_bytes=50)
        _place_file_directly(cache, "dQw4w9WgXcQ", b"X" * 100)
        target_name = "dQw4w9WgXcQ.m4a"

        path_type = type(cache.cache_dir / "dQw4w9WgXcQ.m4a")
        original_stat = path_type.stat
        call_count = 0

        def _patched(self, *args, **kwargs):
            nonlocal call_count
            if self.name == target_name:
                call_count += 1
            if self.name == target_name and call_count == 3:
                raise FileNotFoundError("gone just before unlink")
            return original_stat(self, *args, **kwargs)

        with patch.object(path_type, "stat", _patched):
            await cache.evict_lru_if_needed()  # must not raise


class TestLruEvictsFidSidecar:
    async def test_lru_eviction_removes_fid_sidecar(self, tmp_path):
        """When LRU evicts a .m4a, the corresponding .fid sidecar is also removed."""
        cache = DiskCache(cache_dir=tmp_path / "fid_cleanup", max_size_bytes=50)
        _place_file_directly(cache, "vid1", b"X" * 100)
        # Create a .fid sidecar
        fid_path = cache.cache_dir / "vid1.fid"
        fid_path.write_text("AgACAgIA_test_fid")

        await cache.evict_lru_if_needed()

        assert not (cache.cache_dir / "vid1.m4a").exists()
        assert not fid_path.exists()


class TestPutUsesRename:
    async def test_put_moves_file_on_same_fs(self, tmp_path):
        """put() should use rename (move) when source and dest are same filesystem."""
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)
        src_file = tmp_path / "source.m4a"
        src_file.write_bytes(b"audio data")

        result = await cache.put("testvid123", src_file)

        assert result == cache.cache_dir / "testvid123.m4a"
        assert result.read_bytes() == b"audio data"
        # Source should be gone (renamed, not copied)
        assert not src_file.exists()


class TestStoreFileIdValidation:
    async def test_valid_file_id_stored(self, tmp_path):
        cache = DiskCache(cache_dir=tmp_path / "fid", max_size_bytes=10**9)
        cache._ensure_cache_dir()
        await cache.store_file_id("vid1", "AgACAgIA_valid_id")
        assert await cache.get_file_id("vid1") == "AgACAgIA_valid_id"

    async def test_invalid_file_id_rejected(self, tmp_path):
        cache = DiskCache(cache_dir=tmp_path / "fid", max_size_bytes=10**9)
        cache._ensure_cache_dir()
        await cache.store_file_id("vid1", "../../etc/passwd")
        # Should not be stored
        assert await cache.get_file_id("vid1") is None


# ---------------------------------------------------------------------------
# Multi-format extension preservation
# ---------------------------------------------------------------------------


class TestDiskCacheExtensionPreservation:
    """Verify cache preserves the actual audio extension, not just .m4a."""

    @pytest.mark.parametrize("ext", [".opus", ".webm", ".mp3", ".ogg", ".m4a"])
    async def test_put_preserves_extension(self, tmp_path: Path, ext: str) -> None:
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)
        src = tmp_path / f"audio{ext}"
        src.write_bytes(b"fake audio data")
        result = await cache.put("testvid123", src)
        assert result.suffix == ext
        assert result.name == f"testvid123{ext}"

    async def test_get_finds_opus_file(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)
        src = tmp_path / "audio.opus"
        src.write_bytes(b"opus data")
        await cache.put("opusvid123", src)
        result = await cache.get("opusvid123")
        assert result is not None
        assert result.suffix == ".opus"

    async def test_exists_finds_webm_file(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)
        src = tmp_path / "audio.webm"
        src.write_bytes(b"webm data")
        await cache.put("webmvid123", src)
        assert await cache.exists("webmvid123") is True

    async def test_evict_removes_mp3_file(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)
        src = tmp_path / "audio.mp3"
        src.write_bytes(b"mp3 data")
        await cache.put("mp3vid1234", src)
        await cache.evict("mp3vid1234")
        assert await cache.exists("mp3vid1234") is False

    async def test_total_size_counts_all_extensions(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)
        for ext, vid in [
            (".m4a", "vid1vid1vid"),
            (".opus", "vid2vid2vid"),
            (".mp3", "vid3vid3vid"),
        ]:
            src = tmp_path / f"a{ext}"
            src.write_bytes(b"X" * 100)
            await cache.put(vid, src)
        total = await cache.total_size_bytes()
        assert total == 300

    async def test_lru_eviction_works_across_extensions(self, tmp_path: Path) -> None:
        """LRU eviction should consider files of all extensions."""
        cache = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=250)
        # Put two files of different formats
        for ext, vid in [(".opus", "AAAAAAAAAAA"), (".mp3", "BBBBBBBBBBB")]:
            src = tmp_path / f"a{ext}"
            src.write_bytes(b"X" * 100)
            await cache.put(vid, src)

        import asyncio

        await asyncio.sleep(0.01)
        await cache.get("AAAAAAAAAAA")  # touch first to make it MRU
        await asyncio.sleep(0.01)

        # Third file pushes over limit
        src = tmp_path / "a.m4a"
        src.write_bytes(b"X" * 100)
        await cache.put("CCCCCCCCCCC", src)

        assert not await cache.exists("BBBBBBBBBBB")
        assert await cache.exists("AAAAAAAAAAA")
        assert await cache.exists("CCCCCCCCCCC")


# ---------------------------------------------------------------------------
# cleanup_stale_tmp
# ---------------------------------------------------------------------------


class TestCleanupStaleTmp:
    async def test_removes_old_files(self, tmp_path: Path) -> None:
        from src.cache.disk import cleanup_stale_tmp

        old_file = tmp_path / "old.m4a"
        old_file.write_bytes(b"old")
        # Set mtime to 2 hours ago
        import os
        import time

        old_time = time.time() - 7200
        os.utime(old_file, (old_time, old_time))

        new_file = tmp_path / "new.m4a"
        new_file.write_bytes(b"new")

        count = await cleanup_stale_tmp(tmp_path, max_age_seconds=3600)
        assert count == 1
        assert not old_file.exists()
        assert new_file.exists()

    async def test_returns_zero_for_nonexistent_dir(self) -> None:
        from pathlib import Path

        from src.cache.disk import cleanup_stale_tmp

        count = await cleanup_stale_tmp(Path("/nonexistent/dir"), max_age_seconds=3600)
        assert count == 0

    async def test_removes_stale_download_dirs(self, tmp_path: Path) -> None:
        """Orphaned per-download ``.dl-*`` dirs are reaped by age (H2)."""
        import os
        import time

        from src.cache.disk import cleanup_stale_tmp

        old_time = time.time() - 7200

        # A truly orphaned isolation dir: both the dir and the partial file the
        # dead worker left behind are old.
        old_dir = tmp_path / ".dl-deadbeef"
        old_dir.mkdir()
        part = old_dir / "dQw4w9WgXcQ.m4a.part"
        part.write_bytes(b"partial")
        os.utime(part, (old_time, old_time))
        os.utime(old_dir, (old_time, old_time))

        # A fresh isolation dir (download still in flight) must be kept.
        fresh_dir = tmp_path / ".dl-cafebabe"
        fresh_dir.mkdir()
        (fresh_dir / "abc.m4a").write_bytes(b"x")

        count = await cleanup_stale_tmp(tmp_path, max_age_seconds=3600)

        assert count == 1
        assert not old_dir.exists()
        assert fresh_dir.exists()

    async def test_keeps_dir_with_recently_written_child(self, tmp_path: Path) -> None:
        """A dir whose own mtime is old but with a freshly-written child is kept.

        Appending to a long-lived ``.part`` doesn't bump the parent dir's mtime,
        so reaping must consider the newest descendant — otherwise an in-flight
        download could be deleted mid-write.
        """
        import os
        import time

        from src.cache.disk import cleanup_stale_tmp

        old_time = time.time() - 7200
        active_dir = tmp_path / ".dl-stillwriting"
        active_dir.mkdir()
        # Child written just now; only the directory's own mtime is stale.
        (active_dir / "vid.m4a.part").write_bytes(b"streaming")
        os.utime(active_dir, (old_time, old_time))

        count = await cleanup_stale_tmp(tmp_path, max_age_seconds=3600)

        assert count == 0
        assert active_dir.exists()


class TestPutRemovesStaleExtension:
    """put() should remove old variant when extension changes."""

    async def test_old_m4a_removed_when_mp3_cached(
        self, disk_cache: DiskCache, cache_dir: Path, tmp_path: Path
    ) -> None:
        vid = "sameid12345a"
        # Cache as .m4a first
        m4a = tmp_path / "first.m4a"
        m4a.write_bytes(b"m4a_data")
        await disk_cache.put(vid, m4a)
        assert (cache_dir / f"{vid}.m4a").exists()

        # Now cache as .mp3
        mp3 = tmp_path / "second.mp3"
        mp3.write_bytes(b"mp3_data")
        await disk_cache.put(vid, mp3)

        # Old .m4a should be gone, new .mp3 should exist
        assert not (cache_dir / f"{vid}.m4a").exists()
        assert (cache_dir / f"{vid}.mp3").exists()

        # get() should return the .mp3
        result = await disk_cache.get(vid)
        assert result is not None
        assert result.suffix == ".mp3"

    async def test_same_extension_not_removed(
        self, disk_cache: DiskCache, cache_dir: Path, tmp_path: Path
    ) -> None:
        vid = "sameid12345b"
        m4a_1 = tmp_path / "v1.m4a"
        m4a_1.write_bytes(b"v1_data")
        await disk_cache.put(vid, m4a_1)

        m4a_2 = tmp_path / "v2.m4a"
        m4a_2.write_bytes(b"v2_data")
        await disk_cache.put(vid, m4a_2)

        # File should exist (overwritten, not deleted)
        assert (cache_dir / f"{vid}.m4a").exists()


# ---------------------------------------------------------------------------
# Manual (hand-entered) chapters sidecar
# ---------------------------------------------------------------------------


class TestPutAcrossFilesystems:
    """os.replace cannot cross devices, so put falls back to a copy."""

    VID = "AAAAAAAAAAA"
    CHAPTERS = ((0, "Old"),)

    @pytest.fixture
    async def cache(self, cache_dir: Path, tmp_path: Path, monkeypatch) -> DiskCache:
        """A cache holding audio with every sidecar, on "another device"."""
        cache = DiskCache(cache_dir, max_size_bytes=10**9)
        old = tmp_path / "old.m4a"
        old.write_bytes(b"old audio")
        await cache.put(self.VID, old)
        await cache.store_file_id(self.VID, "OLD_FILE_ID")
        await cache.store_chapters(self.VID, self.CHAPTERS)
        await cache.store_manual_chapters(self.VID, ())

        real_replace = os.replace

        def replace(src, dest):
            if Path(src).parent != cache_dir:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real_replace(src, dest)

        monkeypatch.setattr("src.cache.disk.os.replace", replace)
        monkeypatch.setattr("src.cache.disk.CHUNK_SIZE", 4)
        return cache

    @staticmethod
    def _interrupt_the_second_write(monkeypatch, interrupt) -> None:
        """Run *interrupt* instead of writing the copy's second chunk."""
        real_open = disk_module.aiofiles.open

        @contextlib.asynccontextmanager
        async def interrupted_open(path, mode):
            async with real_open(path, mode) as f:
                if mode == "wb":
                    real_write, writes = f.write, 0

                    async def write(chunk):
                        nonlocal writes
                        writes += 1
                        if writes == 2:
                            await interrupt()
                        return await real_write(chunk)

                    f = SimpleNamespace(write=write)
                yield f

        monkeypatch.setattr("src.cache.disk.aiofiles.open", interrupted_open)

    async def _assert_the_old_entry_is_whole(self, cache: DiskCache) -> None:
        got = await cache.get(self.VID)
        assert got is not None and got.read_bytes() == b"old audio"
        assert await cache.get_file_id(self.VID) == "OLD_FILE_ID"
        assert await cache.get_chapters(self.VID) == self.CHAPTERS
        assert await cache.get_manual_chapters(self.VID) == ()
        assert not list(cache.cache_dir.glob(".tmp-*"))

    @pytest.mark.parametrize("ext", [".m4a", ".opus"])
    async def test_the_copy_replaces_the_audio_and_its_sidecars(
        self, cache: DiskCache, tmp_path: Path, ext: str
    ) -> None:
        src = tmp_path / f"new{ext}"
        src.write_bytes(b"new audio, several chunks")

        stored = await cache.put(self.VID, src)

        assert stored == cache.cache_dir / f"{self.VID}{ext}"
        assert stored.read_bytes() == b"new audio, several chunks"
        assert not src.exists()
        assert await cache.get_file_id(self.VID) is None
        assert await cache.get_chapters(self.VID) is None
        assert await cache.get_manual_chapters(self.VID) == ()
        audio = {p for p in cache.cache_dir.iterdir() if p.suffix != ".json"}
        assert audio == {stored}  # no temp copy, no old variant

    async def test_a_copy_that_fails_midway_leaves_the_old_entry(
        self, cache: DiskCache, tmp_path: Path, monkeypatch
    ) -> None:
        async def disk_full():
            raise OSError(errno.ENOSPC, "No space left on device")

        self._interrupt_the_second_write(monkeypatch, disk_full)
        src = tmp_path / "new.m4a"
        src.write_bytes(b"new audio")

        with pytest.raises(OSError, match="No space left"):
            await cache.put(self.VID, src)

        assert src.read_bytes() == b"new audio", "the caller can still send it"
        await self._assert_the_old_entry_is_whole(cache)

    async def test_a_cancelled_copy_leaves_the_old_entry(
        self, cache: DiskCache, tmp_path: Path, monkeypatch
    ) -> None:
        copying = asyncio.Event()

        async def hang():
            copying.set()
            await asyncio.Event().wait()

        self._interrupt_the_second_write(monkeypatch, hang)
        src = tmp_path / "new.m4a"
        src.write_bytes(b"new audio")

        task = asyncio.create_task(cache.put(self.VID, src))
        await copying.wait()
        assert list(cache.cache_dir.glob(".tmp-*"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert src.read_bytes() == b"new audio"
        await self._assert_the_old_entry_is_whole(cache)

    async def test_lru_does_not_delete_an_active_cross_device_copy(
        self, cache: DiskCache, tmp_path: Path, monkeypatch
    ) -> None:
        """An in-flight EXDEV staging file must not be counted or evicted by LRU."""
        cache.max_size_bytes = 12
        copying = asyncio.Event()
        proceed = asyncio.Event()

        async def pause():
            copying.set()
            await proceed.wait()

        self._interrupt_the_second_write(monkeypatch, pause)
        src = tmp_path / "new.m4a"
        src.write_bytes(b"0123456789")

        task = asyncio.create_task(cache.put(self.VID, src))
        await copying.wait()
        # Flush bytes to the staging file on disk so LRU would exceed the
        # 12-byte budget (8 + 8 > 12) if active staging files were not excluded.
        [staging] = cache.cache_dir.glob(".tmp-*")
        staging.write_bytes(b"01234567")

        other = cache.cache_dir / "other_src.m4a"
        other.write_bytes(b"abcdefgh")
        await cache.put("BBBBBBBBBBB", other)

        proceed.set()
        stored = await task
        assert stored.read_bytes() == b"0123456789"


class TestSidecarsWhenAudioIsStored:
    VID = "AAAAAAAAAAA"

    async def test_restore_keeps_them(self, tmp_path: Path) -> None:
        """A backfill brings back the audio the sidecars already describe."""
        cache = DiskCache(tmp_path / "cache", max_size_bytes=10**9)
        await cache.store_file_id(self.VID, "FILE_ID")
        await cache.store_chapters(self.VID, ((0, "Intro"),))
        src = tmp_path / "from_s3.m4a"
        src.write_bytes(b"audio")

        stored = await cache.restore(self.VID, src)

        assert stored.read_bytes() == b"audio"
        assert await cache.get_file_id(self.VID) == "FILE_ID"
        assert await cache.get_chapters(self.VID) == ((0, "Intro"),)

    async def test_one_that_cannot_be_deleted_does_not_fail_the_put(
        self, tmp_path: Path, caplog
    ) -> None:
        """The audio has moved already: raising would lose it for the caller."""
        cache = DiskCache(tmp_path / "cache", max_size_bytes=10**9)
        await cache.store_file_id(self.VID, "FILE_ID")
        await cache.store_chapters(self.VID, ((0, "Intro"),))
        src = tmp_path / "new.m4a"
        src.write_bytes(b"audio")
        real_unlink = Path.unlink

        def unlink(path: Path, missing_ok: bool = False) -> None:
            if path.suffix == ".fid":
                raise PermissionError(path)
            real_unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", unlink):
            stored = await cache.put(self.VID, src)

        assert stored.read_bytes() == b"audio"
        assert await cache.get_chapters(self.VID) is None, "the other one is gone"
        assert "could not drop the old sidecars" in caplog.text


class TestManualChapters:
    _CHAPTERS = ((0, "Intro"), (225, "Second"))

    async def test_round_trip(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        await cache.store_manual_chapters("AAAAAAAAAAA", self._CHAPTERS)
        assert await cache.get_manual_chapters("AAAAAAAAAAA") == self._CHAPTERS

    async def test_missing_returns_none(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        assert await cache.get_manual_chapters("AAAAAAAAAAA") is None

    async def test_stored_separately_from_upstream_chapters(
        self, tmp_path: Path
    ) -> None:
        """The two sets must never overwrite each other."""
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        await cache.store_chapters("AAAAAAAAAAA", ((0, "Upstream"),))
        await cache.store_manual_chapters("AAAAAAAAAAA", self._CHAPTERS)

        assert await cache.get_chapters("AAAAAAAAAAA") == ((0, "Upstream"),)
        assert await cache.get_manual_chapters("AAAAAAAAAAA") == self._CHAPTERS

    async def test_store_replaces_previous_set(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        await cache.store_manual_chapters("AAAAAAAAAAA", self._CHAPTERS)
        await cache.store_manual_chapters("AAAAAAAAAAA", ((0, "Only one"),))
        assert await cache.get_manual_chapters("AAAAAAAAAAA") == ((0, "Only one"),)

    async def test_delete_reports_whether_anything_was_stored(
        self, tmp_path: Path
    ) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        assert await cache.delete_manual_chapters("AAAAAAAAAAA") is False
        await cache.store_manual_chapters("AAAAAAAAAAA", self._CHAPTERS)
        assert await cache.delete_manual_chapters("AAAAAAAAAAA") is True
        assert await cache.get_manual_chapters("AAAAAAAAAAA") is None

    async def test_truncated_file_reads_as_none(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        (tmp_path / "AAAAAAAAAAA.chapters.manual.json").write_text('{"chapters": [[0,')
        assert await cache.get_manual_chapters("AAAAAAAAAAA") is None

    async def test_write_is_atomic(self, tmp_path: Path) -> None:
        """A failed write must not leave a half-written sidecar behind."""
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        await cache.store_manual_chapters("AAAAAAAAAAA", self._CHAPTERS)

        with (
            patch("src.cache.disk.os.replace", side_effect=OSError("no space")),
            pytest.raises(OSError),
        ):
            await cache.store_manual_chapters("AAAAAAAAAAA", ((0, "Replacement"),))

        # Previous content intact, no temp files left over.
        assert await cache.get_manual_chapters("AAAAAAAAAAA") == self._CHAPTERS
        assert not list(tmp_path.glob("*.tmp"))

    async def test_survives_lru_eviction_of_the_audio(self, tmp_path: Path) -> None:
        """Upstream chapters can be re-fetched; hand-entered ones cannot, so they
        outlive the audio and are reused when it is downloaded again."""
        cache_dir = tmp_path / "lru"
        cache = DiskCache(cache_dir=cache_dir, max_size_bytes=250)

        for vid in ("AAAAAAAAAAA", "BBBBBBBBBBB", "CCCCCCCCCCC"):
            src = tmp_path / f"{vid}.m4a"
            src.write_bytes(b"X" * 100)
            await cache.put(vid, src)
            await cache.store_chapters(vid, ((0, "Upstream"),))
            await cache.store_manual_chapters(vid, self._CHAPTERS)
            await asyncio.sleep(0.01)

        # The first file was evicted to stay under the limit.
        assert await cache.get("AAAAAAAAAAA") is None
        assert await cache.get_chapters("AAAAAAAAAAA") is None
        assert await cache.get_manual_chapters("AAAAAAAAAAA") == self._CHAPTERS

    async def test_explicit_evict_removes_them(self, tmp_path: Path) -> None:
        """/redownload is a clean reset: the upstream audio may be a different
        edit now, so old hand-entered timestamps must not carry over."""
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        src = tmp_path / "src.m4a"
        src.write_bytes(b"X" * 10)
        await cache.put("AAAAAAAAAAA", src)
        await cache.store_manual_chapters("AAAAAAAAAAA", self._CHAPTERS)

        await cache.evict("AAAAAAAAAAA")

        assert await cache.get_manual_chapters("AAAAAAAAAAA") is None


class TestFindByFileId:
    async def test_finds_the_video_id_that_owns_a_file_id(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        await cache.store_file_id("AAAAAAAAAAA", "FILEID_A")
        await cache.store_file_id("BBBBBBBBBBB", "FILEID_B")

        assert await cache.find_by_file_id("FILEID_B") == "BBBBBBBBBBB"

    async def test_unknown_file_id_returns_none(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        await cache.store_file_id("AAAAAAAAAAA", "FILEID_A")
        assert await cache.find_by_file_id("SOMETHING_ELSE") is None

    async def test_malformed_file_id_is_rejected_without_scanning(
        self, tmp_path: Path
    ) -> None:
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        assert await cache.find_by_file_id("../../etc/passwd") is None

    async def test_missing_cache_dir_is_safe(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path / "nope", max_size_bytes=10**9)
        assert await cache.find_by_file_id("FILEID_A") is None

    async def test_duplicate_file_ids_refuse_to_guess(self, tmp_path: Path) -> None:
        """Two tracks claiming one file_id means the sidecars disagree with
        Telegram; picking one would write chapters onto the wrong track."""
        cache = DiskCache(tmp_path, max_size_bytes=10**9)
        await cache.store_file_id("AAAAAAAAAAA", "SHARED")
        await cache.store_file_id("BBBBBBBBBBB", "SHARED")

        assert await cache.find_by_file_id("SHARED") is None


class TestUploadLinksAreInvisibleToTheCache:
    """delivery hardlinks a track under its title to give the download a name.

    Those links live in a .uploads/ subdirectory. If the cache counted them
    they would double every cached track's size and trigger LRU eviction of
    real entries.
    """

    async def test_a_link_does_not_count_towards_the_cache_size(self, tmp_path):
        cache = DiskCache(cache_dir=tmp_path, max_size_bytes=10**9)
        src = tmp_path / "incoming.m4a"
        src.write_bytes(b"x" * 1000)
        await cache.put("dQw4w9WgXcQ", src)
        size_before = await cache.total_size_bytes()

        link_dir = tmp_path / ".uploads" / "token"
        link_dir.mkdir(parents=True)
        (link_dir / "Pretty Name.m4a").hardlink_to(tmp_path / "dQw4w9WgXcQ.m4a")

        assert await cache.total_size_bytes() == size_before

    async def test_a_link_is_not_mistaken_for_a_cached_track(self, tmp_path):
        """Even when the title happens to look like a cache key."""
        cache = DiskCache(cache_dir=tmp_path, max_size_bytes=10**9)
        link_dir = tmp_path / ".uploads" / "token"
        link_dir.mkdir(parents=True)
        (link_dir / "LooksLikeAnId.m4a").write_bytes(b"x")

        assert await cache.exists("LooksLikeAnId") is False
        assert await cache.get("LooksLikeAnId") is None


class TestAnUploadLinkSurvivesTheSweep:
    """A hardlink shares the original file's inode, and so its mtime.

    A track cached a week ago therefore produces a link whose own mtime is a
    week old. If the sweep judged by that, it would delete the link out from
    under a long upload. What saves it is the fresh directory the link is
    wrapped in, which _newest_mtime starts from. Putting the link directly in
    .uploads/ would break long uploads silently, so pin the behaviour.
    """

    async def test_a_fresh_link_to_an_old_file_is_not_swept(self, tmp_path):
        import os

        from src.cache.disk import cleanup_stale_tmp

        cached = tmp_path / "dQw4w9WgXcQ.m4a"
        cached.write_bytes(b"audio")
        week_ago = time.time() - 7 * 24 * 3600
        os.utime(cached, (week_ago, week_ago))

        uploads = tmp_path / ".uploads"
        link_dir = uploads / "token"
        link_dir.mkdir(parents=True)
        link = link_dir / "Pretty Name.m4a"
        link.hardlink_to(cached)
        assert time.time() - link.stat().st_mtime > 3600  # the inode is old

        removed = await cleanup_stale_tmp(uploads, max_age_seconds=3600)

        assert removed == 0
        assert link.exists(), "the sweep deleted a link an upload is using"

    async def test_a_link_left_by_a_crash_is_swept(self, tmp_path):
        import os

        from src.cache.disk import cleanup_stale_tmp

        uploads = tmp_path / ".uploads"
        link_dir = uploads / "token"
        link_dir.mkdir(parents=True)
        (link_dir / "Pretty Name.m4a").write_bytes(b"audio")
        old = time.time() - 7200
        os.utime(link_dir / "Pretty Name.m4a", (old, old))
        os.utime(link_dir, (old, old))

        assert await cleanup_stale_tmp(uploads, max_age_seconds=3600) == 1
        assert not link_dir.exists()
