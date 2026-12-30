"""Which chapters a track shows, and where each set comes from.

A track can have two chapter sets, both stored next to its audio in the cache:

- **upstream** chapters, the ones yt-dlp reported for the video;
- **manual** chapters, the ones an editor entered with /timestamps.

The display rule: a manual set wins over upstream, and an empty manual set is
a deliberate "this track has no chapters", not an absent value. Lookups and
updates answer with a :class:`ChapterView`: what to show, and whether page
buttons may go with it. Handlers ask this module instead of reading the cache's
chapter methods, so both rules live in one place.

Manual chapters outlive the audio: LRU eviction keeps them, so a track that is
downloaded again still shows the curated list. Only a /redownload reset (an
explicit ``evict``) drops them, since the new audio may be a different edit.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from src.bot.captions import normalize_chapters
from src.cache.base import CacheBackend
from src.chapter_types import Chapters

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChapterView:
    """The chapters to show for a track, and what may be done with them."""

    # None when there is nothing to show.
    chapters: Chapters | None
    # Whether the shown set is stored. The chapter-page buttons rebuild their
    # pages from the cache, so a message may carry them only when it is: a
    # button whose callback finds no chapters must never be sent.
    pageable: bool
    # An editor said this track has none. Unlike "nothing stored", a caller
    # must not go looking for chapters: it would show the upstream list the
    # editor deliberately hid.
    suppressed: bool = False


def _manual_view(manual: Chapters) -> ChapterView:
    return ChapterView(manual or None, pageable=bool(manual), suppressed=not manual)


class TrackChapters:
    """The chapter sets of cached tracks, read and written through one cache."""

    def __init__(self, cache: CacheBackend) -> None:
        self._cache = cache

    async def lookup(self, video_id: str) -> ChapterView:
        """What to show for a cached track, from what is stored."""
        manual = await self._manual(video_id)
        if manual is not None:
            return _manual_view(manual)
        upstream = await self.upstream(video_id)
        return ChapterView(upstream or None, pageable=bool(upstream))

    async def record_download(
        self, video_id: str, reported: Chapters | None
    ) -> ChapterView:
        """Store a fresh download's upstream set and decide what to show."""
        stored = bool(reported) and await self._store_upstream(video_id, reported or ())
        return await self._view(video_id, reported, stored=stored)

    async def refresh(self, video_id: str, reported: Chapters | None) -> ChapterView:
        """Bring the stored upstream set up to date with what yt-dlp reported.

        None from yt-dlp is a transient extractor miss, so the stored set is
        kept. A set that differs from the stored one (after normalising) is
        stored, under a manual set too: that one still wins for display.
        """
        upstream = await self.upstream(video_id)
        stored = True
        if reported is not None and normalize_chapters(reported) != normalize_chapters(
            upstream or ()
        ):
            upstream = reported
            stored = await self._store_upstream(video_id, reported)
        elif upstream is not None and reported is not None:
            # Older audio can predate replication of its disk sidecar.
            await self._cache.sync_chapters(video_id)
        return await self._view(video_id, upstream, stored=stored)

    async def uncached(self, video_id: str, reported: Chapters | None) -> ChapterView:
        """What to show for audio the cache did not take. Stores nothing.

        The cache may still hold an older copy of the track, and its upstream
        set belongs to that one.
        """
        return await self._view(video_id, reported, stored=False)

    async def upstream(self, video_id: str) -> Chapters | None:
        """Return the stored upstream set, ignoring any manual override."""
        return await self._cache.get_chapters(video_id)

    async def set_manual(self, video_id: str, chapters: Chapters) -> ChapterView:
        """Store a manual set, replacing any previous one. Raises on failure."""
        await self._cache.store_manual_chapters(video_id, chapters)
        return _manual_view(chapters)

    async def clear_manual(self, video_id: str) -> bool:
        """Remove the manual set. Returns True if one was stored."""
        return await self._cache.delete_manual_chapters(video_id)

    async def _view(
        self, video_id: str, upstream: Chapters | None, *, stored: bool
    ) -> ChapterView:
        """Apply the display rule to *upstream*, which the cache holds if *stored*.

        A manual set has its own store, so its pages can be rebuilt whether or
        not the upstream one was stored.
        """
        manual = await self._manual(video_id)
        if manual is not None:
            return _manual_view(manual)
        return ChapterView(upstream or None, pageable=stored and bool(upstream))

    async def _manual(self, video_id: str) -> Chapters | None:
        """Return the manual set, treating a read failure as "none stored".

        None means nothing is stored; an empty tuple is a stored override.
        """
        try:
            return await self._cache.get_manual_chapters(video_id)
        except Exception:
            logger.warning(
                "Failed to read manual chapters for %s", video_id, exc_info=True
            )
            return None

    async def _store_upstream(self, video_id: str, chapters: Chapters) -> bool:
        """Store an upstream set. Returns False (and logs) if the store failed."""
        try:
            await self._cache.store_chapters(video_id, chapters)
        except Exception:
            logger.warning("Failed to store chapters for %s", video_id, exc_info=True)
            return False
        return True
