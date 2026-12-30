"""A CacheBackend kept in memory.

``create_cache`` never returns this. It is the adapter tests put behind the
CacheBackend seam instead of a hand-built mock, so a handler test runs against
something that really satisfies the interface: a method the test did not think
about behaves like an empty cache rather than like a bare ``MagicMock``.
``tests/test_cache_contract.py`` runs the same checks against it and DiskCache.
"""

from __future__ import annotations

from pathlib import Path

from src.cache.base import CacheBackend, Eviction
from src.chapter_types import Chapters
from src.utils.media_files import validate_audio_file, validate_cache_key


class InMemoryCache(CacheBackend):
    """Audio paths and sidecars in dicts. The audio files stay where they are."""

    def __init__(self) -> None:
        self._audio: dict[str, Path] = {}
        self._file_ids: dict[str, str] = {}
        self._chapters: dict[str, Chapters] = {}
        self._manual: dict[str, Chapters] = {}

    async def get(self, video_id: str) -> Path | None:
        validate_cache_key(video_id)
        path = self._audio.get(video_id)
        return path if path is not None and path.exists() else None

    async def put(self, video_id: str, file_path: Path) -> Path:
        """Record *file_path* as fresh audio, dropping the old one's sidecars.

        A missing file raises, like DiskCache's move.
        """
        validate_cache_key(video_id)
        validate_audio_file(file_path)
        if not file_path.exists():
            raise FileNotFoundError(file_path)
        self._audio[video_id] = file_path
        self._file_ids.pop(video_id, None)
        self._chapters.pop(video_id, None)
        return file_path

    async def exists(self, video_id: str) -> bool:
        validate_cache_key(video_id)
        path = self._audio.get(video_id)
        return path is not None and path.exists()

    async def probe(self) -> None:
        """Nothing to check."""

    async def evict(self, video_id: str) -> Eviction:
        """Drop the audio and every sidecar, like DiskCache's clean reset."""
        validate_cache_key(video_id)
        self._audio.pop(video_id, None)
        self._file_ids.pop(video_id, None)
        self._chapters.pop(video_id, None)
        self._manual.pop(video_id, None)
        return Eviction.COMPLETE

    async def total_size_bytes(self) -> int:
        return sum(p.stat().st_size for p in self._audio.values() if p.exists())

    async def get_file_id(self, video_id: str) -> str | None:
        validate_cache_key(video_id)
        return self._file_ids.get(video_id)

    async def store_file_id(self, video_id: str, file_id: str) -> None:
        validate_cache_key(video_id)
        self._file_ids[video_id] = file_id

    async def find_by_file_id(self, file_id: str) -> str | None:
        matches = [vid for vid, fid in self._file_ids.items() if fid == file_id]
        return matches[0] if len(matches) == 1 else None

    async def get_chapters(self, video_id: str) -> Chapters | None:
        validate_cache_key(video_id)
        return self._chapters.get(video_id)

    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        validate_cache_key(video_id)
        self._chapters[video_id] = tuple(chapters)

    async def get_manual_chapters(self, video_id: str) -> Chapters | None:
        validate_cache_key(video_id)
        return self._manual.get(video_id)

    async def store_manual_chapters(self, video_id: str, chapters: Chapters) -> None:
        validate_cache_key(video_id)
        self._manual[video_id] = tuple(chapters)

    async def delete_manual_chapters(self, video_id: str) -> bool:
        validate_cache_key(video_id)
        return self._manual.pop(video_id, None) is not None
