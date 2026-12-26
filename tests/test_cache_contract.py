"""Behaviour every CacheBackend adapter that callers see must share.

DiskCache and CompositeCache are the production adapters; InMemoryCache stands
in for them in the handler tests. Running one set of checks against all three
keeps the stand-in honest. CompositeCache runs with a FakeRemoteTier behind it.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from src.cache import CompositeCache
from src.cache.base import CacheBackend, EntryTooLargeError, Eviction
from src.cache.disk import DiskCache
from src.cache.memory import InMemoryCache
from src.chapter_types import Chapters
from src.utils.media_files import (
    AUDIO_EXTENSIONS,
    InvalidCacheKeyError,
    UnsupportedAudioError,
)
from tests.fakes import FakeRemoteTier

VID = "dQw4w9WgXcQ"
CHAPTERS = ((0, "Intro"), (90, "Verse"))
MANUAL = ((0, "Curated"),)
FILE_ID = "AgADBAADq-file_id"


def _disk(tmp_path: Path) -> CacheBackend:
    return DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)


def _memory(tmp_path: Path) -> CacheBackend:
    return InMemoryCache()


def _composite(tmp_path: Path) -> CacheBackend:
    disk = DiskCache(cache_dir=tmp_path / "cache", max_size_bytes=10**9)
    return CompositeCache(disk=disk, s3=FakeRemoteTier(tmp_path / "remote_tmp"))


@pytest.fixture(
    params=[_disk, _memory, _composite], ids=["disk", "memory", "composite"]
)
def cache(request: pytest.FixtureRequest, tmp_path: Path) -> CacheBackend:
    factory: Callable[[Path], CacheBackend] = request.param
    return factory(tmp_path)


def _audio(tmp_path: Path, data: bytes = b"audio", ext: str = ".m4a") -> Path:
    src = tmp_path / "incoming" / f"{VID}{ext}"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    return src


async def _store_with_sidecars(
    cache: CacheBackend, tmp_path: Path, manual: Chapters
) -> None:
    await cache.put(VID, _audio(tmp_path, b"old"))
    await cache.store_file_id(VID, FILE_ID)
    await cache.store_chapters(VID, CHAPTERS)
    await cache.store_manual_chapters(VID, manual)


async def test_empty_cache_has_nothing(cache: CacheBackend) -> None:
    assert await cache.exists(VID) is False
    assert await cache.get(VID) is None
    assert await cache.get_file_id(VID) is None
    assert await cache.get_chapters(VID) is None
    assert await cache.get_manual_chapters(VID) is None
    assert await cache.delete_manual_chapters(VID) is False


async def test_put_then_get_returns_the_audio(
    cache: CacheBackend, tmp_path: Path
) -> None:
    stored = await cache.put(VID, _audio(tmp_path, b"bytes"))
    assert await cache.exists(VID) is True
    got = await cache.get(VID)
    assert got is not None
    assert got.read_bytes() == b"bytes"
    assert stored.read_bytes() == b"bytes"


async def test_file_id_round_trip_and_reverse_lookup(cache: CacheBackend) -> None:
    await cache.store_file_id(VID, "AgADBAADq-file_id")
    assert await cache.get_file_id(VID) == "AgADBAADq-file_id"
    assert await cache.find_by_file_id("AgADBAADq-file_id") == VID
    assert await cache.find_by_file_id("unknown") is None


async def test_chapters_round_trip(cache: CacheBackend) -> None:
    await cache.store_chapters(VID, CHAPTERS)
    assert await cache.get_chapters(VID) == CHAPTERS


async def test_manual_chapters_round_trip_and_delete(cache: CacheBackend) -> None:
    await cache.store_manual_chapters(VID, CHAPTERS)
    assert await cache.get_manual_chapters(VID) == CHAPTERS
    assert await cache.delete_manual_chapters(VID) is True
    assert await cache.get_manual_chapters(VID) is None


async def test_an_empty_manual_set_is_stored_not_absent(cache: CacheBackend) -> None:
    await cache.store_manual_chapters(VID, ())
    assert await cache.get_manual_chapters(VID) == ()


async def test_evict_clears_audio_and_every_sidecar(
    cache: CacheBackend, tmp_path: Path
) -> None:
    await cache.put(VID, _audio(tmp_path))
    await cache.store_file_id(VID, "AgADBAADq-file_id")
    await cache.store_chapters(VID, CHAPTERS)
    await cache.store_manual_chapters(VID, CHAPTERS)

    assert await cache.evict(VID) is Eviction.COMPLETE

    assert await cache.exists(VID) is False
    assert await cache.get_file_id(VID) is None
    assert await cache.get_chapters(VID) is None
    assert await cache.get_manual_chapters(VID) is None


async def test_probe_passes_when_the_cache_is_usable(cache: CacheBackend) -> None:
    await cache.probe()


async def test_rejects_an_invalid_video_id(cache: CacheBackend) -> None:
    with pytest.raises(InvalidCacheKeyError):
        await cache.exists("../etc/passwd")


async def test_a_failed_put_keeps_the_existing_entry(
    cache: CacheBackend, tmp_path: Path
) -> None:
    await cache.put(VID, _audio(tmp_path, b"good"))
    with pytest.raises(OSError):
        await cache.put(VID, tmp_path / "missing" / f"{VID}.m4a")
    got = await cache.get(VID)
    assert got is not None and got.read_bytes() == b"good"


@pytest.mark.parametrize("manual", [MANUAL, ()], ids=["set", "empty override"])
@pytest.mark.parametrize("ext", [".m4a", ".opus"])
async def test_fresh_audio_drops_the_sidecars_of_the_old(
    cache: CacheBackend, tmp_path: Path, ext: str, manual: Chapters
) -> None:
    """The file_id and upstream chapters describe the audio they came with."""
    await _store_with_sidecars(cache, tmp_path, manual)

    await cache.put(VID, _audio(tmp_path, b"new", ext))

    got = await cache.get(VID)
    assert got is not None and got.read_bytes() == b"new"
    assert await cache.get_file_id(VID) is None
    assert await cache.find_by_file_id(FILE_ID) is None
    assert await cache.get_chapters(VID) is None
    assert await cache.get_manual_chapters(VID) == manual


@pytest.mark.parametrize("manual", [MANUAL, ()], ids=["set", "empty override"])
@pytest.mark.parametrize("failure", ["missing", "container", "too large"])
async def test_a_refused_put_changes_nothing(
    cache: CacheBackend, tmp_path: Path, failure: str, manual: Chapters
) -> None:
    await _store_with_sidecars(cache, tmp_path, manual)
    if failure == "missing":
        src, error = tmp_path / "missing" / f"{VID}.m4a", FileNotFoundError
    elif failure == "container":
        src, error = _audio(tmp_path, b"new", ".wav"), UnsupportedAudioError
    else:
        disk = cache.disk if isinstance(cache, CompositeCache) else cache
        if not isinstance(disk, DiskCache):
            pytest.skip("no size budget")
        disk.max_size_bytes = 2
        src, error = _audio(tmp_path, b"new"), EntryTooLargeError

    with pytest.raises(error):
        await cache.put(VID, src)

    got = await cache.get(VID)
    assert got is not None and got.read_bytes() == b"old"
    assert await cache.get_file_id(VID) == FILE_ID
    assert await cache.get_chapters(VID) == CHAPTERS
    assert await cache.get_manual_chapters(VID) == manual


@pytest.mark.parametrize("ext", AUDIO_EXTENSIONS)
async def test_finds_audio_in_every_container_it_stores(
    cache: CacheBackend, tmp_path: Path, ext: str
) -> None:
    """When put and the lookups kept separate lists, a file in a container only
    one side knew was stored and then never found again (#30)."""
    await cache.put(VID, _audio(tmp_path, b"bytes", ext))
    assert await cache.exists(VID) is True
    got = await cache.get(VID)
    assert got is not None and got.suffix == ext
    assert await cache.total_size_bytes() == len(b"bytes")


async def test_refuses_a_container_no_lookup_would_find(
    cache: CacheBackend, tmp_path: Path
) -> None:
    """Storing it would succeed and every later lookup would miss it."""
    src = _audio(tmp_path, ext=".wav")
    with pytest.raises(UnsupportedAudioError):
        await cache.put(VID, src)
    assert await cache.exists(VID) is False
    assert src.exists(), "the caller keeps the file, so it can still be sent"
