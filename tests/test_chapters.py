"""Which chapters a track shows, tested against a real in-memory cache."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src.bot.chapters import ChapterView, TrackChapters
from src.cache.memory import InMemoryCache

VID = "dQw4w9WgXcQ"
UPSTREAM = ((0, "Upstream"), (60, "Also upstream"))
OLD = ((0, "Old"),)
MANUAL = ((0, "Opener"), (300, "Closer"))

NOTHING = ChapterView(None, pageable=False)
SUPPRESSED = ChapterView(None, pageable=False, suppressed=True)
SHOWS_MANUAL = ChapterView(MANUAL, pageable=True)
SHOWS_UPSTREAM = ChapterView(UPSTREAM, pageable=True)
UPSTREAM_WITHOUT_BUTTONS = ChapterView(UPSTREAM, pageable=False)


async def _with(
    upstream=None, manual=None, *, store_fails=False
) -> tuple[TrackChapters, InMemoryCache]:
    cache = InMemoryCache()
    if upstream is not None:
        await cache.store_chapters(VID, upstream)
    if manual is not None:
        await cache.store_manual_chapters(VID, manual)
    if store_fails:
        cache.store_chapters = AsyncMock(side_effect=OSError("disk full"))  # type: ignore[method-assign]
    return TrackChapters(cache), cache


class TestLookup:
    @pytest.mark.parametrize(
        ("upstream", "manual", "shown"),
        [
            (None, None, NOTHING),
            (UPSTREAM, None, SHOWS_UPSTREAM),
            (UPSTREAM, MANUAL, SHOWS_MANUAL),
            (None, MANUAL, SHOWS_MANUAL),
            (UPSTREAM, (), SUPPRESSED),
            (None, (), SUPPRESSED),
        ],
    )
    async def test_a_manual_set_wins_and_an_empty_one_suppresses(
        self, upstream, manual, shown
    ) -> None:
        chapters, _ = await _with(upstream, manual)
        assert await chapters.lookup(VID) == shown

    async def test_a_manual_read_failure_falls_back_to_upstream(self) -> None:
        chapters, cache = await _with(UPSTREAM)
        cache.get_manual_chapters = AsyncMock(side_effect=OSError("gone"))  # type: ignore[method-assign]
        assert await chapters.lookup(VID) == SHOWS_UPSTREAM


class TestRecordDownload:
    @pytest.mark.parametrize(
        ("reported", "manual", "shown"),
        [
            (UPSTREAM, None, SHOWS_UPSTREAM),
            (None, None, NOTHING),
            (UPSTREAM, MANUAL, SHOWS_MANUAL),
            (None, MANUAL, SHOWS_MANUAL),
            (UPSTREAM, (), SUPPRESSED),
        ],
    )
    async def test_upstream_is_stored_whatever_is_shown(
        self, reported, manual, shown
    ) -> None:
        chapters, cache = await _with(manual=manual)
        assert await chapters.record_download(VID, reported) == shown
        assert await cache.get_chapters(VID) == reported

    @pytest.mark.parametrize(
        ("manual", "shown"),
        [
            (None, UPSTREAM_WITHOUT_BUTTONS),
            # The manual set has its own store, so its pages can be rebuilt.
            (MANUAL, SHOWS_MANUAL),
            ((), SUPPRESSED),
        ],
    )
    async def test_a_failed_store_forbids_pages_of_that_set(
        self, manual, shown
    ) -> None:
        chapters, _ = await _with(manual=manual, store_fails=True)
        assert await chapters.record_download(VID, UPSTREAM) == shown


class TestRefresh:
    @pytest.mark.parametrize(
        ("manual", "shown"),
        [(None, SHOWS_UPSTREAM), (MANUAL, SHOWS_MANUAL), ((), SUPPRESSED)],
    )
    async def test_a_new_set_is_stored_under_a_manual_one_too(
        self, manual, shown
    ) -> None:
        chapters, cache = await _with(OLD, manual)
        assert await chapters.refresh(VID, UPSTREAM) == shown
        assert await cache.get_chapters(VID) == UPSTREAM
        assert await cache.get_manual_chapters(VID) == manual

    async def test_an_extractor_miss_keeps_the_stored_set(self) -> None:
        chapters, cache = await _with(UPSTREAM)
        assert await chapters.refresh(VID, None) == SHOWS_UPSTREAM
        assert await cache.get_chapters(VID) == UPSTREAM

    async def test_an_extractor_miss_with_nothing_stored(self) -> None:
        chapters, _ = await _with()
        assert await chapters.refresh(VID, None) == NOTHING

    async def test_the_same_set_is_not_written_again(self) -> None:
        chapters, cache = await _with(UPSTREAM, store_fails=True)
        respaced = tuple((start, f"  {title} ") for start, title in UPSTREAM)

        assert await chapters.refresh(VID, respaced) == SHOWS_UPSTREAM

        cache.store_chapters.assert_not_called()

    @pytest.mark.parametrize(
        ("manual", "shown"),
        [
            (None, UPSTREAM_WITHOUT_BUTTONS),
            (MANUAL, SHOWS_MANUAL),
            ((), SUPPRESSED),
        ],
    )
    async def test_a_failed_store_forbids_pages_of_that_set(
        self, manual, shown
    ) -> None:
        # The cache still holds the old set, so the buttons would page through
        # a different list than the caption shows.
        chapters, cache = await _with(OLD, manual, store_fails=True)
        assert await chapters.refresh(VID, UPSTREAM) == shown
        assert await cache.get_chapters(VID) == OLD


class TestUncached:
    @pytest.mark.parametrize(
        ("reported", "manual", "shown"),
        [
            (UPSTREAM, None, UPSTREAM_WITHOUT_BUTTONS),
            (None, None, NOTHING),
            (UPSTREAM, MANUAL, SHOWS_MANUAL),
            (UPSTREAM, (), SUPPRESSED),
        ],
    )
    async def test_the_older_copy_s_set_is_neither_shown_nor_replaced(
        self, reported, manual, shown
    ) -> None:
        chapters, cache = await _with(OLD, manual)
        assert await chapters.uncached(VID, reported) == shown
        assert await cache.get_chapters(VID) == OLD


class TestManualSet:
    async def test_set_then_clear(self) -> None:
        chapters, _ = await _with(UPSTREAM)
        assert await chapters.set_manual(VID, MANUAL) == SHOWS_MANUAL
        assert await chapters.lookup(VID) == SHOWS_MANUAL
        assert await chapters.upstream(VID) == UPSTREAM
        assert await chapters.clear_manual(VID) is True
        assert await chapters.clear_manual(VID) is False
        assert await chapters.lookup(VID) == SHOWS_UPSTREAM

    async def test_an_empty_set_suppresses(self) -> None:
        chapters, _ = await _with(UPSTREAM)
        assert await chapters.set_manual(VID, ()) == SUPPRESSED

    async def test_a_failed_store_raises(self) -> None:
        chapters, cache = await _with()
        cache.store_manual_chapters = AsyncMock(side_effect=OSError("disk full"))  # type: ignore[method-assign]
        with pytest.raises(OSError):
            await chapters.set_manual(VID, MANUAL)
