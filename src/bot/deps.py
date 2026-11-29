"""The bot's dependencies, typed, read from one place.

``src.main`` wires them into ``context.bot_data`` under the keys below:
settings in ``build_application``, the cache and the downloader in
``post_init``. Handlers read them through :func:`deps` and never index
``bot_data`` themselves, so mypy checks every use.
"""

from __future__ import annotations

from dataclasses import dataclass

from telegram.ext import ContextTypes

from src.bot.chapters import TrackChapters
from src.cache.base import CacheBackend
from src.config import Settings
from src.downloader.client import AudioDownloader


@dataclass(frozen=True)
class BotDeps:
    settings: Settings
    cache: CacheBackend
    downloader: AudioDownloader

    @property
    def chapters(self) -> TrackChapters:
        return TrackChapters(self.cache)


def deps(context: ContextTypes.DEFAULT_TYPE) -> BotDeps:
    """Return the dependencies ``src.main`` stored in ``bot_data``."""
    data = context.bot_data
    return BotDeps(
        settings=data["settings"],
        cache=data["cache"],
        downloader=data["downloader"],
    )
