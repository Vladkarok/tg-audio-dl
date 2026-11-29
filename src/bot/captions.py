"""What an audio message says: its caption and how a long chapter list overflows.

Pure functions only: no Telegram I/O happens here. The interface is:

- :func:`build_audio_message` — the :class:`AudioMessage` for a normal send.
- :func:`build_chapter_pages` and :func:`build_chapter_pages_markup` — the
  chapter pages and their buttons, for /chapters and the page callback.
- :func:`parse_chapter_page_callback_data` and
  :data:`CHAPTER_PAGE_CALLBACK_PATTERN` — reading a page button press.
- :func:`caption_title` — the track title back out of a caption built here.
- :func:`normalize_chapters` — the chapter list as it is rendered, so two
  lists can be compared the way a user would see them.
- :func:`format_timestamp` — how a start time is written everywhere.

Both entry points normalise the title and the chapters once, so the caption
of a track reads the same whichever overflow strategy wins. Everything else
is how the tiers and pages are packed, and stays private.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.chapter_types import Chapter, Chapters
from src.utils.media_files import validate_cache_key

_CAPTION_MAX = 1024
_MESSAGE_MAX = 4096
_TITLE_PREFIX = "🎵 "
_ELLIPSIS = "…"


@dataclass(frozen=True)
class ChapterPage:
    """One chapter page: the caption that shows it and its button label."""

    caption: str
    label: str


@dataclass(frozen=True)
class AudioMessage:
    """The caption of one audio message and how its chapters overflow, if at all.

    At most one overflow strategy is active, and construction enforces it:

    - ``reply_markup`` set → chapter pages, ``caption`` is the page shown.
    - ``index_messages`` set → the tiered index messages follow the audio.
    - both empty → the caption says everything.

    Build one with :meth:`plain`, :meth:`paged` or :meth:`indexed`.
    """

    caption: str
    reply_markup: InlineKeyboardMarkup | None = None
    index_messages: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        # delivery sends whatever is set; both at once would put page buttons
        # and an index reply on one message, two lists that disagree.
        if self.reply_markup is not None and self.index_messages:
            raise ValueError("an AudioMessage has page buttons or an index, not both")

    @classmethod
    def plain(cls, caption: str) -> AudioMessage:
        """A caption that holds everything; nothing follows it."""
        return cls(caption)

    @classmethod
    def paged(
        cls, caption: str, reply_markup: InlineKeyboardMarkup | None
    ) -> AudioMessage:
        """One chapter page, with the buttons to the others (None: one page)."""
        return cls(caption, reply_markup=reply_markup)

    @classmethod
    def indexed(cls, caption: str, index_messages: tuple[str, ...]) -> AudioMessage:
        """A caption followed by index messages holding the rest of the list."""
        return cls(caption, index_messages=index_messages)


def format_timestamp(seconds: int) -> str:
    """Format seconds as a compact Telegram media timestamp.

    Keeps exact second precision while omitting redundant leading hours/zeroes:
    ``0:45``, ``2:05``, ``1:01:01``. Telegram makes this form clickable in a
    caption, and the timestamp parser's error messages use it too, so a
    curator sees a start time the way the caption will show it.
    """
    h, remainder = divmod(seconds, 3600)
    m, s = divmod(remainder, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def normalize_chapters(chapters: Chapters) -> Chapters:
    """Collapse whitespace, drop empty names, deduplicate start times (first wins)."""
    seen: set[int] = set()
    result: list[Chapter] = []
    for start, name in chapters:
        clean = " ".join(name.split())
        if not clean or start in seen:
            continue
        seen.add(start)
        result.append((start, clean))
    return tuple(result)


def caption_title(caption: str | None) -> str | None:
    """Return the track title a caption built here starts with, or None.

    A page button press and a reply to an audio message only carry the
    caption, so this is how they recover the title to rebuild it with. Tier 3
    captions carry no title line and give None.
    """
    if not caption:
        return None
    first_line = caption.splitlines()[0].strip()
    if not first_line.startswith(_TITLE_PREFIX):
        return None
    title = first_line.removeprefix(_TITLE_PREFIX).strip()
    return title or None


def _display_title(title: str) -> str:
    """The title as every caption shows it: one line, never empty.

    One line because :func:`caption_title` reads the title back from the
    first line of the caption: an embedded newline would make the rebuilt
    pages differ from the ones that were sent. Fitting it to a caption here
    bounds every title line and index header built from it.
    """
    collapsed = " ".join(title.split()) or "Untitled"
    return _fit("", collapsed, _CAPTION_MAX - len(_TITLE_PREFIX))


def _fit(prefix: str, text: str, limit: int) -> str:
    """``prefix + text`` within *limit* characters, *text* cut with an ellipsis.

    The one rule for a line too long for where it goes, shared by the index
    messages and the chapter pages so both treat an over-long chapter title
    alike. Only *text* is shortened: the prefix holds the timestamp and the
    number, and a chapter never loses its timestamp. When not even the prefix
    and an ellipsis fit, the prefix comes back alone and may exceed *limit*;
    a caller that cannot rule that out checks the length.
    """
    line = prefix + text
    if len(line) <= limit:
        return line
    room = limit - len(prefix) - len(_ELLIPSIS)
    if room < 1:
        return prefix
    return prefix + text[:room].rstrip() + _ELLIPSIS


# ---------------------------------------------------------------------------
# The normal send: inline, then pages or the four tiers
# ---------------------------------------------------------------------------


def build_audio_message(
    title: str,
    chapters: Chapters | None,
    video_id: str | None,
    *,
    paginate: bool,
) -> AudioMessage:
    """Compose the caption, and any chapter overflow, for an audio message.

    - The chapters fit the 1024-character caption → caption only.
    - They overflow, *paginate* is set and pages can be built → the first
      chapter page with buttons to the others.
    - Otherwise → the four-tier caption with index messages.

    Pages need *video_id* for their callback data. When it is missing, or
    the pages or their buttons cannot be built, the message falls back to the
    tiers, so no message is ever sent with dead buttons.
    """
    title = _display_title(title)
    normalized = normalize_chapters(chapters or ())

    inline = _inline_caption(title, normalized)
    if inline is not None:
        return AudioMessage.plain(inline)

    if paginate and video_id:
        first_page = _first_page(title, normalized, video_id)
        if first_page is not None:
            return first_page

    return _tiered(title, normalized)


def _inline_caption(title: str, chapters: Chapters) -> str | None:
    """The title and the whole list in one caption, or None if it overflows."""
    title_line = _TITLE_PREFIX + title
    if not chapters:
        return title_line
    lines = [f"{format_timestamp(s)} {name}" for s, name in chapters]
    caption = title_line + "\n\n" + "\n".join(lines)
    return caption if len(caption) <= _CAPTION_MAX else None


def _first_page(title: str, chapters: Chapters, video_id: str) -> AudioMessage | None:
    pages = _pages(title, chapters)
    if not pages:
        return None
    markup = build_chapter_pages_markup(video_id, pages)
    if len(pages) > 1 and markup is None:
        return None
    return AudioMessage.paged(pages[0].caption, markup)


def _tiered(title: str, chapters: Chapters) -> AudioMessage:
    """The caption for a list that overflows, with the rest in index messages.

    Called only once the inline caption (tier 1) is known not to fit. The
    tiers that remain (timestamps are never individually dropped):

    Tier 2  Title + numbered timestamps fit.
            → Caption: ``🎵 Title\\n\\n0:00 1\\n...``
            → Index: ``📋 Chapters:\\n1 - Name\\n...``

    Tier 3  Numbered timestamps alone fit.
            → Caption: ``0:00 1\\n...`` (no title)
            → Index starts with the title, so the user can still see it.

    Tier 4  Even bare numbered timestamps exceed 1024 (around 120+ chapters).
            → Caption: ``🎵 Title`` only.
            → Index: ``🎵 Title\\n\\n📋 All chapters:\\n0:00 1 - Name\\n...``,
              so every timestamp is still in the reply.
    """
    title_line = _TITLE_PREFIX + title
    numbered = "\n".join(
        f"{format_timestamp(s)} {i}" for i, (s, _) in enumerate(chapters, 1)
    )
    named = [(f"{i} - ", name) for i, (_, name) in enumerate(chapters, 1)]

    with_title = f"{title_line}\n\n{numbered}"
    if len(with_title) <= _CAPTION_MAX:
        return AudioMessage.indexed(with_title, _index_messages("📋 Chapters:", named))

    if len(numbered) <= _CAPTION_MAX:
        header = f"{title_line}\n\n📋 Chapters:"
        return AudioMessage.indexed(numbered, _index_messages(header, named))

    timed = [
        (f"{format_timestamp(s)} {i} - ", name)
        for i, (s, name) in enumerate(chapters, 1)
    ]
    header = f"{title_line}\n\n📋 All chapters:"
    return AudioMessage.indexed(title_line, _index_messages(header, timed))


def _index_messages(header: str, entries: Sequence[tuple[str, str]]) -> tuple[str, ...]:
    """Pack *header*, then each ``(prefix, name)`` entry, into index messages.

    Every message fits Telegram's limit. An entry is never split across two
    messages; one too long for a message by itself is shortened by
    :func:`_fit`. The header is bounded by the fitted title and a prefix is a
    timestamp and a number, so no line can exceed the limit.
    """
    messages: list[str] = []
    current = [header]
    length = len(header)
    for prefix, name in entries:
        line = _fit(prefix, name, _MESSAGE_MAX)
        if length + 1 + len(line) > _MESSAGE_MAX:
            messages.append("\n".join(current))
            current, length = [line], len(line)
        else:
            current.append(line)
            length += 1 + len(line)
    messages.append("\n".join(current))
    return tuple(messages)


# ---------------------------------------------------------------------------
# Chapter pages
# ---------------------------------------------------------------------------

_CHAPTER_PAGE_CALLBACK_PREFIX = "cp"
# What main.py routes to the page callback; built from the prefix above.
CHAPTER_PAGE_CALLBACK_PATTERN = rf"^{_CHAPTER_PAGE_CALLBACK_PREFIX}:"
_CHAPTER_PAGE_BODY_MAX = 970
# One button per page, and Telegram refuses an inline keyboard of more than
# 100 buttons. Cutting long names means a page can hold as little as one
# chapter, so without this a long list of long names would get a message
# Telegram rejects instead of falling back to the index.
_MAX_PAGES = 100


@dataclass(frozen=True)
class _PackedPage:
    """A page body before its header: chapters *first* to *last*, 1-based."""

    first: int
    last: int
    lines: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.first:02d}-{self.last:02d}"


def build_chapter_pages(title: str, chapters: Chapters) -> tuple[ChapterPage, ...]:
    """Build compact chapter caption pages for inline navigation.

    Every chapter and its timestamp is on exactly one page; only a name too
    long for a page by itself is cut. Returns () when there is nothing to
    page or the pages cannot be built: the title leaves no room for a body,
    or there would be more pages than a message can carry buttons for.
    """
    return _pages(_display_title(title), normalize_chapters(chapters))


def _pages(title: str, chapters: Chapters) -> tuple[ChapterPage, ...]:
    """Pages for an already normalised title and chapter list."""
    if not chapters:
        return ()
    entries = [(f"{format_timestamp(start)} - ", name) for start, name in chapters]

    # Each header holds its page's label and the page count, which depend on
    # how the entries pack, and the room left for a body depends on the
    # headers. Repack with the room the headers leave until it stops
    # changing. Repacking can move labels either way, so the tries are
    # bounded; one more than the entries lets a single entry settle too.
    body_max = _CHAPTER_PAGE_BODY_MAX
    for _ in range(len(entries) + 1):
        packed = _pack_pages(entries, body_max)
        if packed is None:
            return ()
        total = len(packed)
        headers = [
            f"{_TITLE_PREFIX}{title}\n{number}/{total} · {page.label}"
            for number, page in enumerate(packed, start=1)
        ]
        available = min(
            _CHAPTER_PAGE_BODY_MAX,
            *(_CAPTION_MAX - len(header) - 1 for header in headers),
        )
        if available < 1:
            return ()
        if available == body_max:
            if total > _MAX_PAGES:
                return ()
            return tuple(
                ChapterPage(
                    caption=header + "\n" + "\n".join(page.lines), label=page.label
                )
                for header, page in zip(headers, packed, strict=True)
            )
        body_max = available
    return ()


def _pack_pages(
    entries: Sequence[tuple[str, str]], body_max: int
) -> list[_PackedPage] | None:
    """Pack ``(prefix, name)`` entries, in order, into bodies of *body_max* or less.

    An entry is never split across pages; one too long for a page by itself
    is shortened by :func:`_fit`. Chapter numbers are positions in *entries*,
    so the labels cannot drift from them. Returns None only when a body is
    too small for even a timestamp.
    """
    pages: list[_PackedPage] = []
    current: list[str] = []
    length = 0
    first = 1
    for number, (prefix, name) in enumerate(entries, start=1):
        line = _fit(prefix, name, body_max)
        if len(line) > body_max:
            return None
        if current and length + 1 + len(line) > body_max:
            pages.append(_PackedPage(first, number - 1, tuple(current)))
            first, current, length = number, [], 0
        length += len(line) + (1 if current else 0)
        current.append(line)
    pages.append(_PackedPage(first, len(entries), tuple(current)))
    return pages


def build_chapter_pages_markup(
    video_id: str,
    pages: tuple[ChapterPage, ...],
) -> InlineKeyboardMarkup | None:
    """Build page buttons, five to a row.

    Returns None for a single page (nothing to move to) and when a button's
    callback data cannot fit Telegram's 64 bytes: a message must not carry
    buttons that do nothing.
    """
    if len(pages) <= 1:
        return None

    buttons: list[InlineKeyboardButton] = []
    for index, page in enumerate(pages):
        data = _chapter_page_callback_data(video_id, index)
        if data is None:
            return None
        buttons.append(InlineKeyboardButton(page.label, callback_data=data))

    rows = [buttons[i : i + 5] for i in range(0, len(buttons), 5)]
    return InlineKeyboardMarkup(rows)


def _chapter_page_callback_data(video_id: str, page_index: int) -> str | None:
    data = f"{_CHAPTER_PAGE_CALLBACK_PREFIX}:{video_id}:{page_index}"
    # Bot API callback_data is 1-64 bytes, measured after UTF-8 encoding.
    return data if len(data.encode()) <= 64 else None


def parse_chapter_page_callback_data(data: str) -> tuple[str, int] | None:
    """Return ``(video_id, page_index)`` from a page button, or None.

    Callback data comes back from the client, so it is validated like any
    other input: the video id goes on to name cache files.
    """
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != _CHAPTER_PAGE_CALLBACK_PREFIX:
        return None
    video_id = parts[1]
    try:
        page_index = int(parts[2])
    except ValueError:
        return None
    if page_index < 0:
        return None
    try:
        validate_cache_key(video_id)
    except ValueError:
        return None
    return video_id, page_index
