"""Which chapters a track shows, tested against a real in-memory cache."""

from __future__ import annotations

from unittest.mock import AsyncMock

from src.bot.chapters import TrackChapters
from src.cache.memory import InMemoryCache

VID = "dQw4w9WgXcQ"
UPSTREAM = ((0, "Upstream"), (60, "Also upstream"))
MANUAL = ((0, "Opener"), (300, "Closer"))


async def _with(upstream=None, manual=None) -> tuple[TrackChapters, InMemoryCache]:
    cache = InMemoryCache()
    if upstream is not None:
        await cache.store_chapters(VID, upstream)
    if manual is not None:
        await cache.store_manual_chapters(VID, manual)
    return TrackChapters(cache), cache


class TestDisplayed:
    async def test_manual_wins_over_upstream(self) -> None:
        chapters, _ = await _with(upstream=UPSTREAM, manual=MANUAL)
        assert await chapters.displayed(VID) == MANUAL

    async def test_an_empty_manual_set_means_no_chapters(self) -> None:
        chapters, _ = await _with(upstream=UPSTREAM, manual=())
        assert await chapters.displayed(VID) is None

    async def test_stored_upstream_when_no_manual_set(self) -> None:
        chapters, _ = await _with(upstream=UPSTREAM)
        assert await chapters.displayed(VID) == UPSTREAM

    async def test_a_given_upstream_set_is_used_instead_of_the_stored_one(self) -> None:
        chapters, _ = await _with(upstream=((0, "Old"),))
        assert await chapters.displayed(VID, UPSTREAM) == UPSTREAM

    async def test_a_manual_read_failure_falls_back_to_upstream(self) -> None:
        chapters, cache = await _with(upstream=UPSTREAM)
        cache.get_manual_chapters = AsyncMock(side_effect=OSError("gone"))  # type: ignore[method-assign]
        assert await chapters.displayed(VID) == UPSTREAM


class TestRefreshUpstream:
    async def test_a_new_set_is_stored(self) -> None:
        chapters, cache = await _with(upstream=((0, "Old"),))
        assert await chapters.refresh_upstream(VID, UPSTREAM) == UPSTREAM
        assert await cache.get_chapters(VID) == UPSTREAM

    async def test_an_extractor_miss_keeps_the_stored_set(self) -> None:
        chapters, cache = await _with(upstream=UPSTREAM)
        assert await chapters.refresh_upstream(VID, None) == UPSTREAM
        assert await cache.get_chapters(VID) == UPSTREAM

    async def test_the_same_set_is_not_written_again(self) -> None:
        chapters, cache = await _with(upstream=UPSTREAM)
        cache.store_chapters = AsyncMock()  # type: ignore[method-assign]
        await chapters.refresh_upstream(VID, UPSTREAM)
        cache.store_chapters.assert_not_called()

    async def test_refresh_never_touches_the_manual_set(self) -> None:
        chapters, cache = await _with(upstream=((0, "Old"),), manual=MANUAL)
        await chapters.refresh_upstream(VID, UPSTREAM)
        assert await cache.get_manual_chapters(VID) == MANUAL


class TestRecordDownload:
    async def test_stores_upstream_and_allows_pages(self) -> None:
        chapters, cache = await _with()
        assert await chapters.record_download(VID, UPSTREAM) == (UPSTREAM, True)
        assert await cache.get_chapters(VID) == UPSTREAM

    async def test_a_failed_store_forbids_pages(self) -> None:
        # Page buttons rebuild from the cache; nothing stored, no buttons.
        chapters, cache = await _with()
        cache.store_chapters = AsyncMock(side_effect=OSError("disk full"))  # type: ignore[method-assign]
        assert await chapters.record_download(VID, UPSTREAM) == (UPSTREAM, False)

    async def test_a_manual_set_is_shown_and_pageable_even_if_upstream_fails(
        self,
    ) -> None:
        chapters, cache = await _with(manual=MANUAL)
        cache.store_chapters = AsyncMock(side_effect=OSError("disk full"))  # type: ignore[method-assign]
        assert await chapters.record_download(VID, UPSTREAM) == (MANUAL, True)

    async def test_no_chapters_reported_means_nothing_to_page(self) -> None:
        chapters, _ = await _with()
        assert await chapters.record_download(VID, None) == (None, False)


class TestManualSet:
    async def test_set_then_clear(self) -> None:
        chapters, _ = await _with()
        await chapters.set_manual(VID, MANUAL)
        assert await chapters.manual(VID) == MANUAL
        assert await chapters.clear_manual(VID) is True
        assert await chapters.clear_manual(VID) is False


class TestSuppressed:
    async def test_an_empty_manual_set_is_suppression(self) -> None:
        chapters, _ = await _with(upstream=UPSTREAM, manual=())
        assert await chapters.is_suppressed(VID) is True

    async def test_nothing_stored_is_not_suppression(self) -> None:
        chapters, _ = await _with(upstream=UPSTREAM)
        assert await chapters.is_suppressed(VID) is False

    async def test_a_real_manual_set_is_not_suppression(self) -> None:
        chapters, _ = await _with(manual=MANUAL)
        assert await chapters.is_suppressed(VID) is False
