"""What an audio message says, tested through the captions interface.

Most checks here are invariants that hold whatever the layout: a caption fits
Telegram's 1024 characters, an index message fits 4096, and no chapter's
timestamp is ever dropped. Exact strings are asserted only where the exact
output is the contract: the timestamp format, the title line a page callback
reads back, and the tier boundaries, which are defined by caption length.
"""

from __future__ import annotations

import re

import pytest

from src.bot.captions import (
    CHAPTER_PAGE_CALLBACK_PATTERN,
    AudioMessage,
    build_audio_message,
    build_chapter_pages,
    build_chapter_pages_markup,
    caption_title,
    format_timestamp,
    normalize_chapters,
    parse_chapter_page_callback_data,
)
from src.chapter_types import Chapters

CAPTION_MAX = 1024
MESSAGE_MAX = 4096
VID = "dQw4w9WgXcQ"

# 15 × 80-char names: overflow the caption, and pack into more than one page.
OVERFLOW = tuple((i * 60, "A" * 80) for i in range(15))


def _tiered(title: str, chapters: Chapters | None) -> AudioMessage:
    """The four-tier rendering: pagination off."""
    return build_audio_message(title, chapters, VID, paginate=False)


def _tier(message: AudioMessage, title: str) -> int:
    """Which tier *message* is, read from what a user would see."""
    if not message.index_messages:
        return 1
    if message.caption == f"🎵 {title}":
        return 4
    if message.caption.startswith(f"🎵 {title}\n\n"):
        return 2
    return 3


def _assert_within_limits(message: AudioMessage) -> None:
    assert len(message.caption) <= CAPTION_MAX
    for text in message.index_messages:
        assert len(text) <= MESSAGE_MAX


def _assert_every_timestamp_shown(message: AudioMessage, chapters: Chapters) -> None:
    """Every chapter's start time is somewhere the user can read it."""
    shown = "\n".join((message.caption, *message.index_messages))
    for start, _ in normalize_chapters(chapters):
        # Delimited, so "1:00" is not found inside "11:00".
        stamp = re.escape(format_timestamp(start))
        assert re.search(rf"(?<![\d:]){stamp}(?![\d:])", shown), start


def _numbered_length(chapters: Chapters) -> int:
    """Length of the bare numbered-timestamp block (tiers 2 and 3)."""
    lines = [f"{format_timestamp(s)} {i}" for i, (s, _) in enumerate(chapters, 1)]
    return len("\n".join(lines))


def _chapters_with_numbered_length(target: int) -> Chapters:
    """Chapters whose numbered-timestamp block is exactly *target* long.

    Starts under ten minutes render as ``M:SS``; moving one past ten minutes
    adds a character, which tunes the total to the exact length.
    """
    n = 1
    while _numbered_length(tuple((s, "x") for s in range(n + 1))) <= target:
        n += 1
    starts = list(range(n))
    shortfall = target - _numbered_length(tuple((s, "x") for s in starts))
    for k in range(shortfall):
        starts[n - 1 - k] = 600 + n - k
    starts.sort()
    chapters = tuple((s, f"Chapter name {i}") for i, s in enumerate(starts))
    assert _numbered_length(chapters) == target
    return chapters


class TestFormatTimestamp:
    """The compact form Telegram turns into a clickable timestamp."""

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (0, "0:00"),
            (45, "0:45"),
            (125, "2:05"),
            (3661, "1:01:01"),
            (86399, "23:59:59"),
        ],
    )
    def test_format(self, seconds: int, expected: str) -> None:
        assert format_timestamp(seconds) == expected


class TestNormalizeChapters:
    def test_whitespace_is_collapsed(self) -> None:
        chapters = ((0, "  Intro  "), (60, "Verse\n2"))
        assert normalize_chapters(chapters) == ((0, "Intro"), (60, "Verse 2"))

    def test_empty_names_are_dropped(self) -> None:
        chapters = ((0, ""), (60, "   "), (120, "Chorus"))
        assert normalize_chapters(chapters) == ((120, "Chorus"),)

    def test_the_first_chapter_at_a_start_time_wins(self) -> None:
        chapters = ((0, "First"), (0, "Duplicate"), (60, "Second"))
        assert normalize_chapters(chapters) == ((0, "First"), (60, "Second"))

    def test_empty_input(self) -> None:
        assert normalize_chapters(()) == ()


class TestNoOverflow:
    @pytest.mark.parametrize("chapters", [None, (), ((0, "   "),)])
    def test_no_chapters_is_the_title_alone(self, chapters: Chapters | None) -> None:
        for paginate in (True, False):
            message = build_audio_message("My Song", chapters, VID, paginate=paginate)
            assert message == AudioMessage.plain("🎵 My Song")

    def test_a_list_that_fits_is_shown_in_full(self) -> None:
        """The inline layout is what the user reads; its exact text is the
        contract."""
        chapters = ((0, "Intro"), (60, "Verse"), (180, "Chorus"))
        for paginate in (True, False):
            message = build_audio_message("My Song", chapters, VID, paginate=paginate)
            assert message == AudioMessage.plain(
                "🎵 My Song\n\n0:00 Intro\n1:00 Verse\n3:00 Chorus"
            )


class TestTierBoundaries:
    """Each tier boundary is a caption length: 1024 stays, 1025 moves on."""

    def test_tier1_up_to_exactly_1024(self) -> None:
        base = len("🎵 \n\n0:00 Ch")
        title = "X" * (CAPTION_MAX - base)
        message = _tiered(title, ((0, "Ch"),))
        assert _tier(message, title) == 1
        assert len(message.caption) == CAPTION_MAX

    def test_tier2_from_1025(self) -> None:
        base = len("🎵 \n\n0:00 Ch")
        title = "X" * (CAPTION_MAX - base + 1)
        message = _tiered(title, ((0, "Ch"),))
        assert _tier(message, title) == 2

    def _tier2_or_3(self, extra: int) -> tuple[str, AudioMessage]:
        chapters = tuple((i * 60, "Chapter name") for i in range(10))
        overhead = len("🎵 ") + len("\n\n") + _numbered_length(chapters)
        title = "T" * (CAPTION_MAX - overhead + extra)
        return title, _tiered(title, chapters)

    def test_tier2_up_to_exactly_1024(self) -> None:
        title, message = self._tier2_or_3(0)
        assert _tier(message, title) == 2
        assert len(message.caption) == CAPTION_MAX

    def test_tier3_from_1025(self) -> None:
        title, message = self._tier2_or_3(1)
        assert _tier(message, title) == 3
        # The title left the caption, so the index carries it.
        assert title in message.index_messages[0]

    def test_tier3_up_to_exactly_1024(self) -> None:
        title = "T" * 500
        chapters = _chapters_with_numbered_length(CAPTION_MAX)
        message = _tiered(title, chapters)
        assert _tier(message, title) == 3
        assert len(message.caption) == CAPTION_MAX

    def test_tier4_from_1025(self) -> None:
        title = "T" * 500
        chapters = _chapters_with_numbered_length(CAPTION_MAX + 1)
        message = _tiered(title, chapters)
        assert _tier(message, title) == 4


class TestTiers:
    def test_tier2_moves_the_names_to_the_index(self) -> None:
        long_name = "A" * 80
        chapters = tuple((i * 60, long_name) for i in range(15))
        message = _tiered("My Song", chapters)
        assert _tier(message, "My Song") == 2
        assert long_name not in message.caption
        assert long_name in "\n".join(message.index_messages)
        _assert_within_limits(message)
        _assert_every_timestamp_shown(message, chapters)

    def test_tier3_keeps_the_title_in_the_index(self) -> None:
        long_title = "T" * 500
        chapters = tuple((i * 60, "Ch") for i in range(70))
        message = _tiered(long_title, chapters)
        assert _tier(message, long_title) == 3
        assert long_title in "\n".join(message.index_messages)
        _assert_within_limits(message)
        _assert_every_timestamp_shown(message, chapters)

    def test_tier4_puts_names_and_timestamps_in_the_index(self) -> None:
        chapters = tuple((i * 60, f"Chapter {i}") for i in range(120))
        message = _tiered("Podcast", chapters)
        assert _tier(message, "Podcast") == 4
        index = "\n".join(message.index_messages)
        assert "Chapter 0" in index
        assert "Chapter 119" in index
        _assert_within_limits(message)
        # Tier 4's caption has no timestamps: the index must have them all.
        _assert_every_timestamp_shown(AudioMessage.plain(index), chapters)


class TestInvariants:
    @pytest.mark.parametrize("n", [1, 5, 50, 100, 200, 300])
    def test_limits_hold_and_no_timestamp_is_dropped(self, n: int) -> None:
        chapters = tuple(
            (i * 30, f"Long chapter name that is verbose {i}") for i in range(n)
        )
        message = _tiered("Some Title", chapters)
        _assert_within_limits(message)
        _assert_every_timestamp_shown(message, chapters)

    def test_many_long_names_split_across_index_messages(self) -> None:
        chapters = tuple(
            (i * 60, f"Very long chapter name number {i} with lots of text")
            for i in range(300)
        )
        message = _tiered("Podcast", chapters)
        assert len(message.index_messages) > 1
        _assert_within_limits(message)
        _assert_every_timestamp_shown(message, chapters)

    def test_a_long_name_next_to_a_long_header_stays_within_limits(self) -> None:
        chapters = ((0, "Short"), (60, "N" * 3000), (120, "Short2"))
        message = _tiered("Podcast " + "X" * 200, chapters)
        _assert_within_limits(message)
        _assert_every_timestamp_shown(message, chapters)


class TestStrategy:
    """Which overflow strategy a normal send gets."""

    def test_pagination_off_uses_the_index(self) -> None:
        message = build_audio_message("Song", OVERFLOW, VID, paginate=False)
        assert message.reply_markup is None
        assert message.index_messages
        _assert_within_limits(message)

    def test_pagination_on_uses_pages_and_buttons(self) -> None:
        message = build_audio_message("Song", OVERFLOW, VID, paginate=True)
        assert message.index_messages == ()
        assert message.reply_markup is not None
        assert caption_title(message.caption) == "Song"
        assert len(message.caption) <= CAPTION_MAX

    def test_pages_without_a_video_id_fall_back_to_the_index(self) -> None:
        """No video_id, no callback data: buttons would be dead."""
        message = build_audio_message("Song", OVERFLOW, None, paginate=True)
        assert message.reply_markup is None
        assert message.index_messages

    def test_pages_whose_buttons_cannot_fit_fall_back_to_the_index(self) -> None:
        """Callback data is capped at 64 bytes; a key too long for it must not
        produce a message whose buttons do nothing."""
        long_key = "x" * 60
        message = build_audio_message("Song", OVERFLOW, long_key, paginate=True)
        assert message.reply_markup is None
        assert message.index_messages


class TestAudioMessage:
    def test_buttons_and_an_index_cannot_both_be_set(self) -> None:
        markup = build_chapter_pages_markup(VID, build_chapter_pages("S", OVERFLOW))
        assert markup is not None
        with pytest.raises(ValueError):
            AudioMessage(caption="x", reply_markup=markup, index_messages=("y",))

    def test_constructors(self) -> None:
        assert AudioMessage.plain("c") == AudioMessage("c")
        assert AudioMessage.indexed("c", ("i",)).index_messages == ("i",)
        assert AudioMessage.paged("c", None).reply_markup is None


class TestChapterPages:
    def test_entries_are_written_timestamp_dash_name(self) -> None:
        """The page layout differs from the inline one on purpose; the dash is
        part of what users see."""
        pages = build_chapter_pages(
            "Full Track Title", ((0, "Intro"), (65, "Main part"))
        )
        assert len(pages) == 1
        assert pages[0].caption.startswith("🎵 Full Track Title\n1/1")
        assert "0:00 - Intro" in pages[0].caption
        assert "1:05 - Main part" in pages[0].caption

    def test_an_entry_is_never_split_across_pages(self) -> None:
        long_name = "A" * 960
        pages = build_chapter_pages("Full Track Title", ((0, long_name), (60, "Next")))
        assert len(pages) == 2
        assert long_name in pages[0].caption
        assert "1:00 - Next" in pages[1].caption
        assert long_name not in pages[1].caption

    @pytest.mark.parametrize("n", [15, 60, 300])
    def test_every_chapter_is_on_exactly_one_page(self, n: int) -> None:
        chapters = tuple((i * 60, f"Track {i:03d} " + "a" * 40) for i in range(n))
        pages = build_chapter_pages("Mix", chapters)
        assert pages
        for page in pages:
            assert len(page.caption) <= CAPTION_MAX
        for i, (start, name) in enumerate(chapters):
            line = f"{format_timestamp(start)} - {name}"
            holding = [p for p in pages if line in p.caption.splitlines()]
            assert len(holding) == 1, i

    def test_labels_cover_the_chapters_in_order(self) -> None:
        chapters = tuple((i * 60, "A" * 80) for i in range(40))
        pages = build_chapter_pages("Mix", chapters)
        assert len(pages) > 1
        expected_first = 1
        for page in pages:
            first, last = (int(n) for n in page.label.split("-"))
            assert first == expected_first
            assert last >= first
            expected_first = last + 1
        assert expected_first == len(chapters) + 1

    def test_a_multiline_title_is_one_line_the_callback_reads_back(self) -> None:
        """The callback rebuilds pages from the title in the first line, so a
        title with a newline would desync the rebuilt pages from the sent ones."""
        pages = build_chapter_pages("Line1\nLine2", OVERFLOW)
        assert pages
        assert pages[0].caption.splitlines()[0] == "🎵 Line1 Line2"
        assert caption_title(pages[0].caption) == "Line1 Line2"
        assert build_chapter_pages(caption_title(pages[0].caption) or "", OVERFLOW) == (
            pages
        )


class TestOverLongEntries:
    """One rule in both packers: an entry too long for where it goes is cut
    with an ellipsis, and its timestamp is never dropped (#47)."""

    # yt-dlp chapter titles are unbounded; only hand-entered ones are capped.
    HUGE = ((0, "Short"), (60, "N" * 5000), (120, "S2"))

    def test_the_index_cuts_the_entry_to_fit_a_message(self) -> None:
        message = _tiered("Pod", self.HUGE)
        _assert_within_limits(message)
        _assert_every_timestamp_shown(message, self.HUGE)
        lines = "\n".join(message.index_messages).splitlines()
        cut = next(line for line in lines if line.startswith("2 - N"))
        assert cut.endswith("…")
        assert len(cut) == MESSAGE_MAX
        assert "3 - S2" in lines

    def test_the_index_cuts_a_timed_entry_without_losing_its_timestamp(self) -> None:
        chapters = tuple((i * 60, f"Chapter {i}") for i in range(150))
        chapters = (*chapters[:70], (70 * 60, "N" * 5000), *chapters[71:])
        message = _tiered("Podcast", chapters)
        assert _tier(message, "Podcast") == 4
        _assert_within_limits(message)
        _assert_every_timestamp_shown(
            AudioMessage.plain("\n".join(message.index_messages)), chapters
        )

    def test_a_page_cuts_the_entry_to_fit_its_body(self) -> None:
        pages = build_chapter_pages("Full Track Title", ((0, "A" * 970),))
        assert len(pages) == 1
        line = pages[0].caption.splitlines()[-1]
        assert line.startswith("0:00 - AAA")
        assert line.endswith("…")
        assert len(pages[0].caption) <= CAPTION_MAX

    def test_pages_are_still_built_for_the_input_the_index_cuts(self) -> None:
        """Before, the page packer gave up on this list and the index packer
        sent a 5004-character message; now both shorten the same entry."""
        message = build_audio_message("Pod", self.HUGE, VID, paginate=True)
        assert message.index_messages == ()
        pages = build_chapter_pages("Pod", self.HUGE)
        assert pages
        for page in pages:
            assert len(page.caption) <= CAPTION_MAX
        body = "\n".join(page.caption for page in pages)
        for start, _ in self.HUGE:
            assert f"{format_timestamp(start)} - " in body
        assert message.caption == pages[0].caption

    def test_a_tight_page_body_still_keeps_every_timestamp(self) -> None:
        """A long title leaves little room for the body; names are cut harder,
        timestamps stay."""
        title = "T" * 880
        chapters = tuple((i * 3600, "N" * 200) for i in range(5))
        pages = build_chapter_pages(title, chapters)
        assert pages
        body = "\n".join(page.caption for page in pages)
        for start, _ in chapters:
            assert f"{format_timestamp(start)} - N" in body
        for page in pages:
            assert len(page.caption) <= CAPTION_MAX

    def test_more_pages_than_buttons_falls_back_to_the_index(self) -> None:
        """Telegram allows 100 buttons; a page apiece for 150 long names
        would be a message it rejects."""
        chapters = tuple((i * 60, "N" * 900) for i in range(150))
        assert build_chapter_pages("Mix", chapters) == ()
        message = build_audio_message("Mix", chapters, VID, paginate=True)
        assert message.reply_markup is None
        assert message.index_messages
        _assert_within_limits(message)

    def test_a_hundred_pages_still_get_buttons(self) -> None:
        chapters = tuple((i * 60, "N" * 900) for i in range(100))
        pages = build_chapter_pages("Mix", chapters)
        assert len(pages) == 100
        assert build_chapter_pages_markup(VID, pages) is not None

    def test_an_over_long_title_is_cut_once_for_every_layout(self) -> None:
        title = "T" * 5000
        for chapters in (None, tuple((i * 60, "Ch") for i in range(130))):
            message = _tiered(title, chapters)
            _assert_within_limits(message)
            assert message.caption.startswith("🎵 TTT")
            assert message.caption.splitlines()[0].endswith("…")


class TestPageButtons:
    def test_one_button_per_page_round_trips_through_the_callback(self) -> None:
        pages = build_chapter_pages("Mix", tuple((i * 60, "A" * 80) for i in range(40)))
        markup = build_chapter_pages_markup(VID, pages)
        assert markup is not None
        buttons = [b for row in markup.inline_keyboard for b in row]
        assert [b.text for b in buttons] == [p.label for p in pages]
        for index, button in enumerate(buttons):
            assert isinstance(button.callback_data, str)
            assert parse_chapter_page_callback_data(button.callback_data) == (
                VID,
                index,
            )

    def test_one_page_needs_no_buttons(self) -> None:
        pages = build_chapter_pages("Mix", ((0, "Intro"),))
        assert build_chapter_pages_markup(VID, pages) is None

    def test_a_key_too_long_for_callback_data_gives_no_buttons(self) -> None:
        pages = build_chapter_pages("Mix", OVERFLOW)
        assert build_chapter_pages_markup("x" * 60, pages) is None

    def test_the_pattern_matches_the_data(self) -> None:
        import re

        pages = build_chapter_pages("Mix", OVERFLOW)
        markup = build_chapter_pages_markup(VID, pages)
        assert markup is not None
        data = markup.inline_keyboard[0][0].callback_data
        assert isinstance(data, str)
        assert re.match(CHAPTER_PAGE_CALLBACK_PATTERN, data)

    @pytest.mark.parametrize(
        "data",
        [
            "",
            "cp",
            f"xx:{VID}:0",
            f"cp:{VID}",
            f"cp:{VID}:one",
            f"cp:{VID}:-1",
            f"cp:{VID}:0:extra",
            "cp:../etc:0",
        ],
    )
    def test_malformed_callback_data_is_rejected(self, data: str) -> None:
        assert parse_chapter_page_callback_data(data) is None


class TestCaptionTitle:
    @pytest.mark.parametrize(
        ("caption", "expected"),
        [
            ("🎵 Song\n\n0:00 Intro", "Song"),
            ("🎵 Song", "Song"),
            ("0:00 1\n1:00 2", None),
            ("🎵 ", None),
            ("", None),
            (None, None),
        ],
    )
    def test_reads_the_title_line(
        self, caption: str | None, expected: str | None
    ) -> None:
        assert caption_title(caption) == expected
