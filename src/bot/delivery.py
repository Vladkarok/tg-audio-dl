"""Getting a track's audio into a chat.

Every path that sends audio goes through :func:`send_track`, or through
:func:`send_downloaded_track` for a fresh download, which caches it first.
They own:

- the choice between resending the stored Telegram file_id and uploading the
  file, with the upload as the fallback when the file_id send fails;
- the send timeouts;
- writing the new file_id back after an upload;
- the chapter-index follow-up messages;
- the progress steps of a send.

Callers decide what the message says (an :class:`AudioMessage`) and what to do
when there is nothing to send. :func:`finish` closes a progress message the
same way everywhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import shutil
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from telegram import Bot, InputFile, Message

from src import telemetry
from src.bot.captions import AudioMessage, build_audio_message
from src.bot.chapters import TrackChapters
from src.bot.media import read_tags
from src.bot.progress import ProgressManager, Step, StepStatus
from src.cache.base import CacheBackend
from src.downloader.client import DownloadResult
from src.utils.sanitize import clean_title, sanitize_filename

logger = logging.getLogger(__name__)

# The local Bot API waits for the upstream upload before replying.
_SEND_TIMEOUT = 300
_UPLOAD_BYTES_PER_SECOND = 2 * 1024 * 1024

# How long a finished progress message stays before it is deleted.
FINISH_DELAY_SECONDS = 2.0

# Where the hardlink that carries the download filename is made. A directory,
# so the cache's own `*.m4a` glob (not recursive) cannot mistake a link for a
# cached track and count it towards the LRU budget.
_UPLOAD_LINK_DIR = ".uploads"


@dataclass(frozen=True)
class Track:
    """What :func:`send_track` needs to know about one cached or fresh track."""

    video_id: str
    # Display title: the caption's first line and Telegram's title on upload.
    title: str
    # None: read from the file's tags if an upload happens.
    artist: str | None = None
    duration_seconds: int | None = None
    # The local file to upload, if the caller already has it. None: fetched
    # from the cache, and only if an upload is needed.
    path: Path | None = None
    # True when *path* came from an earlier cache lookup. A None path then
    # means "nothing cached" and the cache is not asked again; a path whose
    # file has since gone is looked up once more.
    path_looked_up: bool = False


async def send_track(
    bot: Bot,
    cache: CacheBackend,
    *,
    chat_id: int,
    track: Track,
    message: AudioMessage,
    progress: ProgressManager | None,
    use_file_id: bool = True,
) -> Message | None:
    """Send *track* to *chat_id* as *message*. Returns the sent message.

    Returns None when nothing could be sent because the cache no longer has
    the audio (no file_id, or its send failed, and no file to upload). The
    caller decides how to recover from that stale cache entry.

    *use_file_id* is False for a fresh download: its audio replaces whatever a
    stored file_id points at.
    """
    return await _send_track(
        bot,
        cache,
        chat_id=chat_id,
        track=track,
        message=message,
        progress=progress,
        use_file_id=use_file_id,
        store_file_id=True,
    )


async def send_downloaded_track(
    bot: Bot,
    cache: CacheBackend,
    *,
    chat_id: int,
    result: DownloadResult,
    paginate: bool,
    progress: ProgressManager | None = None,
) -> bool:
    """Cache a fresh download, then upload it. False when there is no file to send.

    A file the cache does not take (too large, a full disk) is sent anyway,
    and nothing about it is stored: the cache may still hold an older copy of
    the track, whose file_id and chapters have to keep describing that copy.
    """
    stored_path: Path | None = None
    try:
        try:
            stored_path = await cache.put(result.video_id, result.file_path)
        except Exception:
            logger.exception("Cache put failed for video_id=%s", result.video_id)

        chapters_of = TrackChapters(cache)
        if stored_path is None and not result.file_path.exists():
            return False

        if stored_path is not None:
            # Stored BEFORE sending: page buttons rebuild from the cache.
            view = await chapters_of.record_download(result.video_id, result.chapters)
        else:
            view = await chapters_of.uncached(result.video_id, result.chapters)

        title = clean_title(result.title) or result.video_id
        sent = await _send_track(
            bot,
            cache,
            chat_id=chat_id,
            track=Track(
                result.video_id,
                title=title,
                artist=result.artist,
                duration_seconds=result.duration_seconds,
                path=stored_path or result.file_path,
            ),
            message=build_audio_message(
                title,
                view.chapters,
                result.video_id,
                paginate=paginate and view.pageable,
            ),
            progress=progress,
            use_file_id=False,
            store_file_id=stored_path is not None,
        )
    finally:
        # When cache.put() succeeded the file moved into the cache. Otherwise
        # this unique temp file belongs only to this send; unlink it now so
        # repeated uncacheable downloads or cancelled cache writes do not pile
        # up outside the cache budget.
        if stored_path is None:
            with contextlib.suppress(OSError):
                result.file_path.unlink(missing_ok=True)
    return sent is not None


async def _send_track(
    bot: Bot,
    cache: CacheBackend,
    *,
    chat_id: int,
    track: Track,
    message: AudioMessage,
    progress: ProgressManager | None,
    use_file_id: bool,
    store_file_id: bool,
) -> Message | None:
    """:func:`send_track`, which may be told not to keep the new file_id."""
    sent: Message | None = None
    if use_file_id:
        sent = await _send_by_file_id(bot, cache, chat_id, track, message, progress)
        if sent is not None:
            telemetry.add("sent_by_file_id", 1)
    if sent is None:
        path = await _upload_path(cache, track)
        if path is None:
            return None
        with telemetry.timed("upload"):
            sent = await _upload(bot, chat_id, track, path, message, progress)
        telemetry.add("sent_by_upload", 1)
        with contextlib.suppress(OSError):
            telemetry.add("uploaded_bytes", path.stat().st_size)
        if store_file_id and sent.audio:
            try:
                await cache.store_file_id(track.video_id, sent.audio.file_id)
            except Exception:
                logger.warning(
                    "Failed to store file_id for %s; fast resend unavailable",
                    track.video_id,
                    exc_info=True,
                )
    if message.index_messages:
        await send_chapter_index(bot, chat_id, sent.message_id, message.index_messages)
    return sent


async def finish(progress: ProgressManager) -> None:
    """Mark the send done, leave the message up briefly, then delete it."""
    await progress.set_step(Step.UPLOADING, StepStatus.DONE)
    await asyncio.sleep(FINISH_DELAY_SECONDS)
    await progress.delete()


async def send_chapter_index(
    bot: Bot,
    chat_id: int,
    reply_to_message_id: int,
    index_messages: tuple[str, ...],
) -> None:
    """Send chapter index as reply message(s). Failures are logged and swallowed."""
    for text in index_messages:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_to_message_id=reply_to_message_id,
            )
        except Exception:
            logger.warning(
                "Failed to send chapter index chunk to chat %d — continuing",
                chat_id,
                exc_info=True,
            )


async def _upload_path(cache: CacheBackend, track: Track) -> Path | None:
    """The file to upload for *track*, or None if the cache has none."""
    if not track.path_looked_up:
        # The caller's own file (a fresh download), or not looked up yet.
        return track.path or await cache.get(track.video_id)
    if track.path is None:
        return None  # the caller asked the cache and it had nothing
    if track.path.exists():
        return track.path
    # Gone since the caller looked it up: LRU eviction by another track's put
    # can land while a stale file_id send is timing out. Ask again.
    return await cache.get(track.video_id)


async def _send_by_file_id(
    bot: Bot,
    cache: CacheBackend,
    chat_id: int,
    track: Track,
    message: AudioMessage,
    progress: ProgressManager | None,
) -> Message | None:
    file_id = await cache.get_file_id(track.video_id)
    if not file_id:
        return None
    try:
        if progress is not None:
            await progress.set_step(Step.UPLOADING, StepStatus.ACTIVE)
            await progress.start_upload_animation()
        # Timed only when there is an id to send: a miss is not a resend.
        with telemetry.timed("send_file_id"):
            return await bot.send_audio(
                chat_id=chat_id,
                audio=file_id,
                caption=message.caption,
                reply_markup=message.reply_markup,
                read_timeout=_SEND_TIMEOUT,
                write_timeout=_SEND_TIMEOUT,
            )
    except Exception:
        logger.warning(
            "file_id resend failed for %s, falling back to upload", track.video_id
        )
        return None


@contextlib.asynccontextmanager
async def _named_for_download(path: Path, filename: str) -> AsyncIterator[Path]:
    """Yield a path to the same bytes whose basename is *filename*.

    The upload sends a path, not the file's contents, so the name the user
    gets when they save the track is the basename of whatever we send. The
    cached file is named after its id, so link it under the track's title.

    A hardlink, so no bytes are copied and the link is on the same filesystem
    the Bot API server reads from. If linking fails for any reason the
    original path is used: a track named after its id still beats no track.
    """
    if path.name == filename:
        yield path
        return

    link_dir = path.parent / _UPLOAD_LINK_DIR / uuid.uuid4().hex
    link = link_dir / filename
    try:
        link_dir.mkdir(parents=True, exist_ok=True)
        link.hardlink_to(path)
    except OSError as exc:
        logger.warning("Could not name %s for download: %s", path.name, exc)
        shutil.rmtree(link_dir, ignore_errors=True)
        yield path
        return

    try:
        yield link
    finally:
        # The link holds one directory entry, not a copy, but a stale one
        # would still be sent by a later request that reuses the name.
        shutil.rmtree(link_dir, ignore_errors=True)


async def _upload(
    bot: Bot,
    chat_id: int,
    track: Track,
    path: Path,
    message: AudioMessage,
    progress: ProgressManager | None,
) -> Message:
    if progress is not None:
        await progress.set_step(Step.PROCESSING, StepStatus.ACTIVE)
        await progress.start_animation(Step.PROCESSING)
    tags = read_tags(path)
    artist = track.artist if track.artist is not None else tags.artist
    cover = tags.thumbnail_jpeg()
    thumbnail = InputFile(cover, filename="cover.jpg") if cover else None
    safe_filename = sanitize_filename(track.title) or track.video_id
    if progress is not None:
        await progress.set_step(Step.PROCESSING, StepStatus.DONE)
        await progress.start_upload_animation()
    # Send the path, never an open handle: python-telegram-bot reads a handle
    # fully into memory, and a long track is bigger than the container's
    # memory limit. Against the local Bot API server the path is passed as a
    # file:// URI and the server reads the file itself, so nothing is copied.
    async with _named_for_download(path, f"{safe_filename}{path.suffix}") as to_send:
        return await bot.send_audio(
            chat_id=chat_id,
            audio=to_send,
            thumbnail=thumbnail,
            title=track.title,
            performer=artist,
            duration=track.duration_seconds,
            caption=message.caption,
            reply_markup=message.reply_markup,
            read_timeout=max(
                _SEND_TIMEOUT,
                60 + math.ceil(to_send.stat().st_size / _UPLOAD_BYTES_PER_SECOND),
            ),
            write_timeout=_SEND_TIMEOUT,
        )
