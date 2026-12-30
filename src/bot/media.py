"""Reading a downloaded file's tags: title, artist and cover art.

:func:`read_tags` opens a file once and returns an :class:`AudioTags`;
:meth:`AudioTags.thumbnail_jpeg` turns the cover into what Telegram accepts
as a thumbnail. The bot sends M4A, Opus and MP3, which keep their tags in
three different formats; which one a file has is decided once, from the type
mutagen returns, rather than by probing for keys.

Nothing here knows about Telegram: the thumbnail is plain JPEG bytes and the
sender wraps it.
"""

from __future__ import annotations

import base64
import io
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mutagen
from mutagen.flac import Picture
from mutagen.id3 import ID3Tags
from mutagen.mp4 import MP4Tags
from mutagen.oggopus import OggOpusVComment
from mutagen.oggvorbis import OggVCommentDict
from PIL import Image

logger = logging.getLogger(__name__)

_THUMB_MAX_SIZE = 320  # Telegram's thumbnail limit, in pixels per side
_THUMB_QUALITY = 80  # JPEG quality for re-encoded thumbnails


@dataclass(frozen=True)
class AudioTags:
    """What a file's tags say. Every field is None when the tag is missing."""

    title: str | None = None
    artist: str | None = None
    # The embedded cover art as stored, in whatever image format it is.
    cover: bytes | None = None

    def thumbnail_jpeg(self) -> bytes | None:
        """The cover as a JPEG of at most 320x320, or None without a usable one.

        Telegram wants a JPEG thumbnail within 320 px a side. A cover that is
        already one is passed through untouched; anything else is scaled down
        and re-encoded, so the bytes always match the ``.jpg`` they are sent
        as. A cover Pillow cannot read is no thumbnail rather than a failure.
        """
        if self.cover is None:
            return None
        try:
            return _to_thumbnail(self.cover)
        except Exception:
            logger.debug("Could not make a thumbnail from the cover", exc_info=True)
            return None


def read_tags(path: Path) -> AudioTags:
    """Read the title, artist and cover of the audio file at *path*.

    A file mutagen cannot read, or one without tags, gives an empty
    :class:`AudioTags`: tags are a nicety, and the send goes ahead without
    them.
    """
    try:
        audio = mutagen.File(path)
        # Any: mutagen's tag mappings have untyped methods, so the helpers
        # below take what isinstance has already narrowed as Any.
        tags: Any = None if audio is None else audio.tags
        if isinstance(tags, MP4Tags):
            return _mp4_tags(tags)
        if isinstance(tags, OggOpusVComment | OggVCommentDict):
            return _vorbis_tags(tags)
        if isinstance(tags, ID3Tags):
            return _id3_tags(tags)
    except Exception:
        logger.debug("Could not read tags from %s", path, exc_info=True)
    return AudioTags()


def _mp4_tags(tags: Any) -> AudioTags:
    """M4A: ``©nam``, ``©ART`` and ``covr`` atoms."""
    covers = tags.get("covr")
    return AudioTags(
        title=_first(tags.get("\xa9nam")),
        artist=_first(tags.get("\xa9ART")),
        cover=bytes(covers[0]) if covers else None,
    )


def _vorbis_tags(tags: Any) -> AudioTags:
    """Opus and Vorbis comments; the cover is a base64 FLAC picture block."""
    return AudioTags(
        title=_first(tags.get("title")),
        artist=_first(tags.get("artist")),
        cover=_vorbis_cover(tags.get("metadata_block_picture")),
    )


def _vorbis_cover(pictures: list[str] | None) -> bytes | None:
    # Decoded on its own so a damaged picture costs only the cover, not the
    # title and artist next to it.
    if not pictures:
        return None
    try:
        picture = Picture(base64.b64decode(pictures[0]))  # type: ignore[no-untyped-call]
    except Exception:
        logger.debug("Could not decode the embedded picture", exc_info=True)
        return None
    data: bytes = picture.data
    return data


def _id3_tags(tags: Any) -> AudioTags:
    """MP3: ``TIT2``, ``TPE1`` and ``APIC`` frames."""
    titles = tags.getall("TIT2")
    artists = tags.getall("TPE1")
    pictures = tags.getall("APIC")
    return AudioTags(
        title=str(titles[0]) if titles else None,
        artist=str(artists[0]) if artists else None,
        cover=pictures[0].data if pictures else None,
    )


def _first(values: list[str] | None) -> str | None:
    return str(values[0]) if values else None


def _to_thumbnail(raw: bytes) -> bytes:
    img: Image.Image = Image.open(io.BytesIO(raw))
    fits = img.width <= _THUMB_MAX_SIZE and img.height <= _THUMB_MAX_SIZE
    if fits and img.format == "JPEG":
        return raw
    img.thumbnail((_THUMB_MAX_SIZE, _THUMB_MAX_SIZE), Image.Resampling.LANCZOS)
    # JPEG has no alpha or palette, so the cover is flattened first, onto
    # white: a plain RGB conversion would turn transparent pixels black.
    if img.mode != "RGB":
        rgba = img.convert("RGBA")
        img = Image.new("RGB", rgba.size, "white")
        img.paste(rgba, mask=rgba.getchannel("A"))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=_THUMB_QUALITY)
    return buf.getvalue()
