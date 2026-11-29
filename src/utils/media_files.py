"""What a track's files are called: the cache key and the audio extensions.

The downloader picks the audio out of what yt-dlp wrote, and every cache
adapter finds it again under ``{key}{extension}``. Both sides have to agree on
both facts, so they live here once. When each side kept its own extension list
they drifted: the downloader handed over a file in any container, the caches
stored it under its own suffix and then only looked for five, so the entry was
never found again, and LRU never counted or evicted it (#30).

The rule now: a cache stores only AUDIO_EXTENSIONS and refuses anything else
before moving it (UnsupportedAudioError), so the caller still has the file and
sends it uncached. The downloader tries these extensions first and may still
hand over another container. Teaching the caches to accept any suffix instead
would mean listing the cache directory and the bucket on every lookup, which
now finds a track by guessing its name: one stat per extension on disk, one
HEAD per extension on S3.
"""

from __future__ import annotations

import re
from pathlib import Path

# YouTube 11-char ids, SoundCloud numeric ids and sc_<slug> keys. The pattern is
# also what keeps a key safe to use as a file name and an S3 key: no separators,
# no dots, so a key can never point outside the cache or look like a sidecar.
CACHE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# In lookup order. A lookup stops at the first hit and a miss pays for every
# entry (one stat on disk, one HEAD on S3), so the list stays short: the five
# containers the format selector gets from YouTube and SoundCloud. The order is
# the one both caches already used (the downloader had webm before opus), so a
# key that somehow has two files resolves to the same one it did before.
AUDIO_EXTENSIONS: tuple[str, ...] = (".m4a", ".opus", ".webm", ".mp3", ".ogg")


class InvalidCacheKeyError(ValueError):
    """A string that is not a cache key reached code that builds a path from it.

    A ValueError, so code that guarded the old check with ``except ValueError``
    keeps working.
    """


class UnsupportedAudioError(ValueError):
    """A file in a container that is not in AUDIO_EXTENSIONS reached a cache.

    Storing it would succeed and every later lookup would miss it, so the cache
    refuses it before moving it, and the caller still has the file to send.
    """


def validate_audio_file(path: Path) -> None:
    """Raise UnsupportedAudioError unless *path* has one of AUDIO_EXTENSIONS."""
    if path.suffix not in AUDIO_EXTENSIONS:
        raise UnsupportedAudioError(
            f"Not storing {path.name!r}: a cache only finds "
            f"{', '.join(AUDIO_EXTENSIONS)}"
        )


def is_cache_key(value: str) -> bool:
    """Whether *value* can be used as a cache key."""
    return CACHE_KEY_RE.fullmatch(value) is not None


def validate_cache_key(value: str) -> None:
    """Raise InvalidCacheKeyError unless *value* is a cache key."""
    if not is_cache_key(value):
        raise InvalidCacheKeyError(
            f"Invalid cache key {value!r}: must match {CACHE_KEY_RE.pattern}"
        )
