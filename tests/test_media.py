"""Reading tags and cover art from real audio files.

The fixtures in tests/fixtures are 50 ms of silence in each format the bot
sends, with no tags. Each test copies one and writes the tags it needs with
mutagen, so what is read back went through the real container format.
"""

from __future__ import annotations

import base64
import io
import shutil
from pathlib import Path

import pytest
from mutagen.flac import Picture
from mutagen.id3 import APIC, ID3, TIT2, TPE1
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from PIL import Image

from src.bot.media import AudioTags, read_tags

FIXTURES = Path(__file__).parent / "fixtures"


def _image(size: tuple[int, int], fmt: str = "JPEG", mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, "red").save(buf, format=fmt)
    return buf.getvalue()


def _copy(tmp_path: Path, ext: str) -> Path:
    path = tmp_path / f"track.{ext}"
    shutil.copy(FIXTURES / f"silence.{ext}", path)
    return path


def _tag_m4a(path: Path, title: str, artist: str, cover: bytes) -> None:
    audio = MP4(path)
    audio["\xa9nam"] = [title]
    audio["\xa9ART"] = [artist]
    audio["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def _tag_opus(path: Path, title: str, artist: str, cover: bytes) -> None:
    audio = OggOpus(path)
    audio["title"] = [title]
    audio["artist"] = [artist]
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = cover
    audio["metadata_block_picture"] = [base64.b64encode(picture.write()).decode()]
    audio.save()


def _tag_mp3(path: Path, title: str, artist: str, cover: bytes) -> None:
    tags = ID3(path)
    tags.add(TIT2(encoding=3, text=title))
    tags.add(TPE1(encoding=3, text=artist))
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=cover))
    tags.save(path)


TAGGERS = {"m4a": _tag_m4a, "opus": _tag_opus, "mp3": _tag_mp3}


class TestReadTags:
    @pytest.mark.parametrize("ext", sorted(TAGGERS))
    def test_title_artist_and_cover(self, tmp_path: Path, ext: str) -> None:
        path = _copy(tmp_path, ext)
        cover = _image((64, 64))
        TAGGERS[ext](path, "Song Title", "Some Artist", cover)

        assert read_tags(path) == AudioTags("Song Title", "Some Artist", cover)

    @pytest.mark.parametrize("ext", sorted(TAGGERS))
    def test_an_untagged_file_has_no_tags(self, tmp_path: Path, ext: str) -> None:
        assert read_tags(_copy(tmp_path, ext)) == AudioTags()

    def test_a_damaged_opus_cover_costs_only_the_cover(self, tmp_path: Path) -> None:
        path = _copy(tmp_path, "opus")
        audio = OggOpus(path)
        audio["title"] = ["Song Title"]
        audio["artist"] = ["Some Artist"]
        audio["metadata_block_picture"] = ["not base64 at all!"]
        audio.save()

        assert read_tags(path) == AudioTags("Song Title", "Some Artist")

    def test_a_file_that_is_not_audio_has_no_tags(self, tmp_path: Path) -> None:
        path = tmp_path / "track.m4a"
        path.write_bytes(b"fake audio")
        assert read_tags(path) == AudioTags()

    def test_a_missing_file_has_no_tags(self, tmp_path: Path) -> None:
        assert read_tags(tmp_path / "gone.m4a") == AudioTags()


class TestThumbnail:
    def test_no_cover_no_thumbnail(self) -> None:
        assert AudioTags().thumbnail_jpeg() is None

    def test_a_cover_that_is_not_an_image_gives_no_thumbnail(self) -> None:
        assert AudioTags(cover=b"not an image").thumbnail_jpeg() is None

    def test_a_small_jpeg_is_sent_untouched(self) -> None:
        cover = _image((300, 200))
        assert AudioTags(cover=cover).thumbnail_jpeg() == cover

    @pytest.mark.parametrize(
        ("size", "fmt", "mode"),
        [
            ((1200, 800), "JPEG", "RGB"),
            ((100, 100), "PNG", "RGB"),
            ((1200, 1200), "PNG", "RGBA"),
            ((500, 500), "PNG", "P"),
        ],
    )
    def test_anything_else_becomes_a_jpeg_within_320(
        self, size: tuple[int, int], fmt: str, mode: str
    ) -> None:
        """The thumbnail is sent as cover.jpg, so it has to be one."""
        thumbnail = AudioTags(cover=_image(size, fmt, mode)).thumbnail_jpeg()
        assert thumbnail is not None
        img = Image.open(io.BytesIO(thumbnail))
        assert img.format == "JPEG"
        assert max(img.size) <= 320
        assert max(img.size) == min(320, max(size))

    def test_transparency_is_flattened_onto_white(self) -> None:
        clear = io.BytesIO()
        Image.new("RGBA", (400, 400), (0, 0, 0, 0)).save(clear, format="PNG")
        thumbnail = AudioTags(cover=clear.getvalue()).thumbnail_jpeg()
        assert thumbnail is not None
        pixel = Image.open(io.BytesIO(thumbnail)).convert("RGB").getpixel((10, 10))
        assert isinstance(pixel, tuple)
        assert min(pixel) > 240, pixel
