"""Shared test doubles."""

from __future__ import annotations

import itertools
from pathlib import Path
from unittest.mock import AsyncMock

from src.cache.base import CacheBackend
from src.cache.memory import InMemoryCache
from src.chapter_types import Chapters

_CACHE_METHODS = tuple(
    name
    for name, value in vars(CacheBackend).items()
    if callable(value) and not name.startswith("_")
)


def spy_cache(cache: InMemoryCache | None = None) -> InMemoryCache:
    """A real InMemoryCache whose interface methods are recording AsyncMocks.

    Each method still runs the real implementation (``wraps``), so a method a
    test did not stub behaves like an empty cache. Tests can still replace one
    method with their own AsyncMock, and assert on calls as before.
    """
    cache = cache if cache is not None else InMemoryCache()
    for name in _CACHE_METHODS:
        setattr(cache, name, AsyncMock(wraps=getattr(cache, name)))
    return cache


class FakeRemoteTier:
    """A RemoteTier holding objects in a dict, standing in for S3Cache.

    ``get`` writes a fresh temp copy each time, like S3Cache's download, so a
    test can tell the tier's copy from the one on disk. Set ``reachable`` to
    False to simulate an outage: reads miss, ``delete`` cannot confirm and
    ``probe`` raises.
    """

    def __init__(self, tmp_dir: Path) -> None:
        self._tmp_dir = tmp_dir
        self._objects: dict[str, tuple[str, bytes]] = {}
        self._chapters: dict[str, Chapters] = {}
        self._copies = itertools.count()
        self.reachable = True

    async def probe(self) -> None:
        if not self.reachable:
            raise ConnectionError("remote tier unreachable")

    async def get(self, video_id: str) -> Path | None:
        if not self.reachable or video_id not in self._objects:
            return None
        suffix, data = self._objects[video_id]
        self._tmp_dir.mkdir(parents=True, exist_ok=True)
        path = self._tmp_dir / f"{video_id}_{next(self._copies)}{suffix}"
        path.write_bytes(data)
        return path

    async def exists(self, video_id: str) -> bool:
        return self.reachable and video_id in self._objects

    async def put(self, video_id: str, file_path: Path) -> None:
        if self.reachable:
            self._objects[video_id] = (file_path.suffix, file_path.read_bytes())
            self._chapters.pop(video_id, None)

    async def delete(self, video_id: str) -> bool:
        if not self.reachable:
            return False
        self._objects.pop(video_id, None)
        self._chapters.pop(video_id, None)
        return True

    async def get_chapters(self, video_id: str) -> Chapters | None:
        return self._chapters.get(video_id) if self.reachable else None

    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        if self.reachable:
            self._chapters[video_id] = tuple(chapters)
