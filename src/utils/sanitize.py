"""Filename and title sanitization utilities."""

from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# sanitize_filename
# ---------------------------------------------------------------------------

_SAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9 _\-.()\[\]]")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_MULTI_SPACE_RE = re.compile(r" +")
_END_JUNK = " _."


def sanitize_filename(name: str, max_length: int = 64) -> str:
    """Remove/replace characters unsafe for filenames and Telegram display.

    - Replace characters not in ``[A-Za-z0-9 _\\-.()[]]`` with ``_``
    - Collapse runs of underscores and of spaces
    - Truncate to *max_length*
    - Strip spaces, underscores and dots from both ends
    - Never return an empty string (fallback to ``"audio"``)

    Truncation comes before the strip so a cut cannot leave a trailing space
    or dot, which the caller would join to the file's suffix (``"Song .m4a"``,
    ``"Song..m4a"``). A leading dot would make the file hidden.
    """
    name = _SAFE_CHARS_RE.sub("_", name)
    name = _MULTI_UNDERSCORE_RE.sub("_", name)
    name = _MULTI_SPACE_RE.sub(" ", name)
    # Strip once so leading junk does not use up the length, and again after
    # the cut.
    name = name.strip(_END_JUNK)[:max_length].strip(_END_JUNK)
    return name or "audio"


# ---------------------------------------------------------------------------
# clean_title
# ---------------------------------------------------------------------------

# Bracketed or parenthesised noise tags in YouTube titles, case-insensitive.
_NOISE_TAG_RE = re.compile(
    r"[\[\(]"
    r"(?:official\s*(?:video|mv|music\s*video|audio|lyric\s*video|lyrics?)?|"
    r"lyric\s*video|lyrics?|"
    r"(?:\d+[kK]\s*)?remastered?(?:\s*\d{4})?|"
    r"hq|hd|4k|"
    r"audio|"
    r"visualizer|"
    r"live(?:\s+version)?|"
    r"feat\.?[^)\]]*|"
    r"ft\.?[^)\]]*)"
    r"[\]\)]",
    re.IGNORECASE,
)

_TRAILING_DASH_RE = re.compile(r"[\s\-]+$")
_LEADING_DASH_RE = re.compile(r"^[\s\-]+")


def clean_title(title: str) -> str:
    """Light cleaning for YouTube titles used as Telegram audio title.

    - Remove patterns like [Official Video], (Official MV), (4K Remastered), [HQ], etc.
    - Strip leading/trailing whitespace and dashes
    - Preserve the actual title content
    """
    if not title:
        return ""
    title = _NOISE_TAG_RE.sub("", title)
    title = _TRAILING_DASH_RE.sub("", title)
    title = _LEADING_DASH_RE.sub("", title)
    return title.strip()
