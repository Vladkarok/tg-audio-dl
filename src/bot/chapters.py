"""Which chapters a track shows, and where each set comes from.

A track can have two chapter sets, both stored next to its audio in the cache:

- **upstream** chapters, the ones yt-dlp reported for the video;
- **manual** chapters, the ones an editor entered with /timestamps.

The display rule: a manual set wins over upstream, and an empty manual set is
a deliberate "this track has no chapters", not an absent value. Handlers ask
this module instead of reading the cache's chapter methods, so the rule lives
in one place. /refresh compares upstream against upstream, so it gets
:meth:`TrackChapters.refresh_upstream` rather than the display rule.

Manual chapters outlive the audio: LRU eviction keeps them, so a track that is
downloaded again still shows the curated list. Only a /redownload reset (an
explicit ``evict``) drops them, since the new audio may be a different edit.
"""

from __future__ import annotations

import logging

from src.bot.captions import _normalize_chapters
from src.cache.base import CacheBackend

logger = logging.getLogger(__name__)

Chapters = tuple[tuple[int, str], ...]


class TrackChapters:
    """The chapter sets of cached tracks, read and written through one cache."""

    def __init__(self, cache: CacheBackend) -> None:
        self._cache = cache

    async def displayed(
        self, video_id: str, upstream: Chapters | None = None
    ) -> Chapters | None:
        """Return the chapters to show for *video_id*, or None for none.

        *upstream* is an already-known yt-dlp set; when omitted, the stored
        upstream set is read.
        """
        manual = await self.manual(video_id)
        if manual is not None:
            return manual or None
        if upstream is not None:
            return upstream
        return await self._cache.get_chapters(video_id)

    async def is_suppressed(self, video_id: str) -> bool:
        """True when an editor stored an empty set: "this track has no chapters".

        displayed() returns None both for that and for "nothing stored", and a
        caller that goes looking for chapters on None must not do so here: it
        would show the upstream list the editor deliberately hid.
        """
        return await self.manual(video_id) == ()

    async def upstream(self, video_id: str) -> Chapters | None:
        """Return the stored upstream set, ignoring any manual override."""
        return await self._cache.get_chapters(video_id)

    async def manual(self, video_id: str) -> Chapters | None:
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

    async def store_upstream(self, video_id: str, chapters: Chapters) -> bool:
        """Store an upstream set. Returns False (and logs) if the store failed."""
        try:
            await self._cache.store_chapters(video_id, chapters)
        except Exception:
            logger.warning("Failed to store chapters for %s", video_id, exc_info=True)
            return False
        return True

    async def refresh_upstream(
        self, video_id: str, reported: Chapters | None
    ) -> Chapters | None:
        """Bring the stored upstream set up to date with what yt-dlp reported.

        None from yt-dlp is a transient extractor miss, so the stored set is
        kept. A set that differs from the stored one (after normalising) is
        stored. Returns the upstream set to use from now on.
        """
        stored = await self.upstream(video_id)
        if reported is None:
            return stored
        if _normalize_chapters(reported) == _normalize_chapters(stored or ()):
            return stored
        await self.store_upstream(video_id, reported)
        return reported

    async def record_download(
        self, video_id: str, reported: Chapters | None
    ) -> tuple[Chapters | None, bool]:
        """Store a fresh download's upstream set and decide what to show.

        Returns ``(chapters to display, pageable)``. *pageable* is True only
        when the displayed set is stored, because the chapter-page buttons
        rebuild their pages from the cache: a button whose callback finds no
        chapters must never be sent.
        """
        stored = bool(reported) and await self.store_upstream(video_id, reported or ())
        manual = await self.manual(video_id)
        if manual is not None:
            # The override has its own store, so pages can be rebuilt from it
            # whether or not the upstream store succeeded.
            return manual or None, True
        return reported, stored

    async def set_manual(self, video_id: str, chapters: Chapters) -> None:
        """Store a manual set, replacing any previous one. Raises on failure."""
        await self._cache.store_manual_chapters(video_id, chapters)

    async def clear_manual(self, video_id: str) -> bool:
        """Remove the manual set. Returns True if one was stored."""
        return await self._cache.delete_manual_chapters(video_id)
