"""The chapter types every layer shares.

A chapter is ``(start_second, title)``; a track's chapters are a tuple of
them, in start order. They are defined here, outside both ``bot`` and
``downloader``, so the parser, the renderer and the cache can name the same
type without importing each other.
"""

from __future__ import annotations

# (start_second, title)
Chapter = tuple[int, str]
Chapters = tuple[Chapter, ...]
