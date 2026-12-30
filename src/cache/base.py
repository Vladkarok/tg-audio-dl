"""The cache interface callers see, and the one its remote tier satisfies.

``CacheBackend`` is what ``create_cache`` returns and what handlers use.
``RemoteTier`` is the much smaller thing CompositeCache keeps behind the disk:
the audio and its upstream chapters. A file_id belongs to one bot instance, so
it is never shared through a remote store, and hand-entered chapters stay on
disk (see CompositeCache).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import Enum
from pathlib import Path
from typing import Protocol

from src.chapter_types import Chapters


class EntryTooLargeError(Exception):
    """A file is larger than the whole cache budget, so it cannot be cached.

    Storing it anyway would make LRU eviction delete it on the spot and leave
    the caller holding a path to nothing. It is raised before the file is
    moved, so the caller still has it and can send it uncached.
    """

    def __init__(self, size_bytes: int, max_size_bytes: int) -> None:
        super().__init__(
            f"{size_bytes} bytes is larger than the cache budget of "
            f"{max_size_bytes} bytes"
        )
        self.size_bytes = size_bytes
        self.max_size_bytes = max_size_bytes


class Eviction(Enum):
    """What an explicit evict managed to remove.

    A reset is only clean when no copy of the audio survives anywhere. When a
    remote copy might, the hand-entered chapters are kept: they cannot be
    re-fetched, and the surviving audio would come back without them.
    """

    COMPLETE = "complete"
    """The audio and every sidecar are gone, hand-entered chapters too."""

    PARTIAL = "partial"
    """The local copy is gone, a remote one may not be; hand-entered chapters
    were kept."""


class CacheBackend(ABC):
    """Audio files by cache key, and the small sidecars stored next to them."""

    @abstractmethod
    async def probe(self) -> None:
        """Check the cache can be used at all. Raises if it cannot.

        Called once at startup, so a misconfigured remote tier fails the boot
        instead of degrading silently on the first request hours later.
        """

    @abstractmethod
    async def get(self, video_id: str) -> Path | None:
        """Return path to cached file or None if not cached."""

    @abstractmethod
    async def put(self, video_id: str, file_path: Path) -> Path:
        """Store freshly downloaded audio, return its final cached path.

        It replaces any audio stored for *video_id*, and drops the sidecars
        that described the old audio: its file_id and upstream chapters.
        Hand-entered chapters are kept, an empty override included.

        The returned path exists when put returns. If put raises, the file is
        still at *file_path*, unless it was lost while being stored. A failure
        before the new audio is in place leaves the old audio and its sidecars
        as they were.
        """

    @abstractmethod
    async def exists(self, video_id: str) -> bool:
        """Check if video_id is in cache."""

    @abstractmethod
    async def evict(self, video_id: str) -> Eviction:
        """Remove the audio and its sidecars; report whether that was clean.

        This is the /redownload reset, not LRU: it also drops hand-entered
        chapters, unless a copy of the audio may survive (Eviction.PARTIAL).
        """

    @abstractmethod
    async def total_size_bytes(self) -> int:
        """Return total size of all cached files in bytes."""

    @abstractmethod
    async def get_file_id(self, video_id: str) -> str | None:
        """Return stored Telegram file_id or None if not stored."""

    @abstractmethod
    async def store_file_id(self, video_id: str, file_id: str) -> None:
        """Persist a Telegram file_id for the given video_id."""

    @abstractmethod
    async def find_by_file_id(self, file_id: str) -> str | None:
        """Return the video_id a stored Telegram file_id belongs to.

        Lets a reply to an audio message the bot already sent be traced back to
        its cache key. None when no single track owns it.
        """

    @abstractmethod
    async def get_chapters(self, video_id: str) -> Chapters | None:
        """Return the stored upstream chapters, or None."""

    @abstractmethod
    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        """Persist upstream chapters for a video_id."""

    async def sync_chapters(self, video_id: str) -> None:
        """Repair a remote copy on refresh. Local-only caches have nothing to do."""
        return None

    @abstractmethod
    async def get_manual_chapters(self, video_id: str) -> Chapters | None:
        """Return hand-entered chapters, or None when none are stored.

        These override upstream chapters at display time. An empty tuple is a
        stored "no chapters" override, distinct from None.
        """

    @abstractmethod
    async def store_manual_chapters(self, video_id: str, chapters: Chapters) -> None:
        """Persist hand-entered chapters, replacing any previous set."""

    @abstractmethod
    async def delete_manual_chapters(self, video_id: str) -> bool:
        """Remove hand-entered chapters. Returns True if any were stored."""


class RemoteTier(Protocol):
    """The slow, durable store CompositeCache keeps behind the disk.

    Narrower than CacheBackend on purpose: CompositeCache is the only caller,
    and it needs a delete that can tell "gone" from "could not reach the
    store", which CacheBackend.exists cannot. Upstream chapters are here
    because LRU drops the disk sidecar with the audio, and audio restored from
    the tier would otherwise come back without them.
    """

    async def probe(self) -> None:
        """Raise unless the store is reachable and the bot may use it."""
        ...

    async def get(self, video_id: str) -> Path | None:
        """Fetch the audio into a local temp file the caller then owns."""
        ...

    async def exists(self, video_id: str) -> bool:
        """Whether the audio is stored. False on an outage, too."""
        ...

    async def put(self, video_id: str, file_path: Path) -> None:
        """Upload a copy of *file_path*, best effort. The file is not moved.

        New audio drops the chapters stored for the old one.
        """
        ...

    async def delete(self, video_id: str) -> bool:
        """Delete the audio and its chapters. True only when *definitely* gone."""
        ...

    async def get_chapters(self, video_id: str) -> Chapters | None:
        """Return None on a miss. Raise on outages so a restore can retry."""
        ...

    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        """Store upstream chapters next to the audio, best effort."""
        ...
