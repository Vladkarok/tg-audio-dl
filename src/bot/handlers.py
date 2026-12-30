"""Main Telegram bot handlers.

Dependencies (settings, cache, downloader) come from :func:`src.bot.deps.deps`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path

from telegram import Message, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from src import telemetry
from src.bot.captions import (
    AudioMessage,
    build_audio_message,
    build_chapter_pages,
    build_chapter_pages_markup,
    caption_title,
    parse_chapter_page_callback_data,
)
from src.bot.chapters import ChapterView
from src.bot.commands import help_lines
from src.bot.delivery import (
    Track,
    finish,
    send_chapter_index,
    send_downloaded_track,
    send_track,
)
from src.bot.deps import deps
from src.bot.guard import admit, is_allowed
from src.bot.media import AudioTags, read_tags
from src.bot.progress import ProgressManager, Step, StepStatus
from src.bot.timestamps import TimestampParseError, parse_timestamps
from src.cache import request_files
from src.cache.base import CacheBackend, Eviction
from src.chapter_types import Chapters
from src.downloader.client import (
    DownloadError,
    DownloadProgress,
    DownloadResult,
    FileTooLargeError,
    VideoUnavailableError,
)
from src.downloader.url_parser import ParsedURL, URLType
from src.utils.keyed_lock import KeyedLock
from src.utils.sanitize import clean_title

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Safe user-facing error messages
# ---------------------------------------------------------------------------


def _user_facing_error(exc: Exception) -> str:
    """Return a safe user-facing error message.

    Never leaks internal paths or yt-dlp internals.
    """
    if isinstance(exc, FileTooLargeError):
        mb = exc.file_size_bytes / (1024 * 1024)
        max_mb = exc.max_bytes // (1024 * 1024)
        return f"File too large ({mb:.0f} MB). Maximum allowed size is {max_mb} MB."
    if isinstance(exc, VideoUnavailableError):
        return "The video is unavailable, private, age-restricted, or geo-blocked."
    if isinstance(exc, DownloadError):
        return "Download failed. The video may be unavailable or unsupported."
    return "An unexpected error occurred. Please try again."


# ---------------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------------

_chapter_page_edit_locks: dict[tuple[int, int], asyncio.Lock] = {}

# Serialises the whole cache-check → download → upload sequence for one track,
# so two requests for the same uncached URL don't both download it: the second
# waits and then finds the entry the first cached. Reentrant, so a handler that
# already holds a track may call anything that takes it again. Playlists have no
# single cache key and are not deduplicated.
_media_locks = KeyedLock(reentrant=True)


@contextlib.asynccontextmanager
async def _hold_track(video_id: str | None) -> AsyncIterator[None]:
    """Hold the media lock of *video_id*, recording how long that took.

    Another request for the same track holds it while it downloads. Nothing to
    hold for None (a playlist, a short link), and nothing to wait for when this
    task already holds the track.
    """
    if video_id is None or _media_locks.is_held_by_current_task(video_id):
        yield
        return
    waiting_since = time.monotonic()
    async with _media_locks.hold(video_id):
        telemetry.record("lock_wait", time.monotonic() - waiting_since)
        yield


def _request_telemetry(
    command: str, parsed_url: ParsedURL
) -> contextlib.AbstractContextManager[telemetry.RequestEvent]:
    """Open the one event a command logs, whatever path it ends up taking.

    Opened inside ``request.progress()``, which suppresses what escapes it, so
    an unexpected exception is still recorded as the outcome.
    """
    return telemetry.request(
        command,
        platform=parsed_url.platform.value,
        url_type=parsed_url.url_type.name.lower(),
        video_id=parsed_url.video_id,
    )


async def _evict_for_redownload(cache: CacheBackend, video_id: str) -> None:
    """Evict cached audio + file_id + chapters sidecar before a /redownload.

    Non-fatal: a failing evict still lets the fresh download overwrite the audio,
    at the cost of possibly-stale sidecars — we don't block on a flaky S3.
    """
    try:
        eviction = await cache.evict(video_id)
    except Exception:
        logger.warning(
            "Failed to evict cache for %s before redownload", video_id, exc_info=True
        )
        return
    if eviction is Eviction.PARTIAL:
        # The remote copy may survive, so the hand-entered chapters were kept
        # on purpose, and the fresh download will show them.
        logger.warning(
            "Redownload of %s kept its hand-entered chapters: the remote copy "
            "could not be confirmed gone",
            video_id,
        )


_WELCOME_TEXT = (
    "👋 Welcome! Send me a YouTube video or playlist URL and I will download "
    "the audio and send it back to you as an audio file."
)

_HELP_INTRO = (
    "Send a YouTube or SoundCloud link and I'll download the audio.\n\n"
    "YouTube:\n"
    "• https://www.youtube.com/watch?v=...\n"
    "• https://youtu.be/...\n"
    "• https://www.youtube.com/shorts/...\n"
    "• https://www.youtube.com/playlist?list=...\n\n"
    "SoundCloud:\n"
    "• https://soundcloud.com/artist/track\n"
    "• https://soundcloud.com/artist/sets/playlist\n"
    "• https://on.soundcloud.com/...\n\n"
    "Commands:\n"
)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reply with welcome message explaining bot usage."""
    request = admit(update, context, label="/start")
    if request is None:
        return
    await request.reply(_WELCOME_TEXT)


async def handle_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reply with help text."""
    request = admit(update, context, label="/help")
    if request is None:
        return
    # /timestamps is only listed for editors: the menu hides it from everyone
    # else, and the help must not undo that.
    await request.reply(_HELP_INTRO + help_lines(editor=request.is_editor))


# ---------------------------------------------------------------------------
# URL handler
# ---------------------------------------------------------------------------


@request_files()
async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Main handler: parse URL → check cache → download → upload."""
    request = admit(update, context, label="a URL")
    if request is None:
        return
    parsed_url = request.first_url()
    if parsed_url is None:
        return  # silently ignore messages without a supported URL
    if not await request.take_rate_slot():
        return
    async with request.progress("handle_url") as progress:
        with _request_telemetry("url", parsed_url):
            await _process_url(update, context, progress, parsed_url)


# ---------------------------------------------------------------------------
# /redownload command — evict cache then force a fresh download
# ---------------------------------------------------------------------------


_REDOWNLOAD_USAGE = (
    "Usage: /redownload <YouTube or SoundCloud URL>\n"
    "Evicts the cached copy (if any) and downloads again from scratch."
)


@request_files()
async def handle_redownload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Force a full redownload, ignoring any existing cache entry.

    Useful when the upstream audio has changed or when sidecar metadata
    (chapters, file_id) needs a clean reset.
    """
    request = admit(update, context, label="/redownload")
    if request is None:
        return
    parsed_url = request.first_url()
    if parsed_url is None:
        await request.reply(_REDOWNLOAD_USAGE)
        return
    if not await request.take_rate_slot():
        return

    cache = request.deps.cache
    video_id = parsed_url.video_id
    async with request.progress("handle_redownload") as progress:
        with _request_telemetry("redownload", parsed_url):
            # Hold the track across evict + redownload, so the eviction cannot
            # land between a concurrent request's cache check and its upload.
            async with _hold_track(video_id):
                # Playlists have no top-level cache key: nothing to evict.
                if video_id is not None:
                    await _evict_for_redownload(cache, video_id)
                    telemetry.note("cache", "miss")
                await _process_url(
                    update, context, progress, parsed_url, skip_cache_lookup=True
                )


# ---------------------------------------------------------------------------
# /timestamps command — hand-entered chapters for tracks the author never
# timestamped (the list usually lives in a comment).
# ---------------------------------------------------------------------------


_TIMESTAMPS_USAGE = (
    "Usage: /timestamps <URL>\n"
    "0:00 First track\n"
    "3:45 Second track\n"
    "1:02:10 Closer\n\n"
    "Paste the timestamp list on the lines after the URL.\n\n"
    "Or reply to an audio message with /timestamps and the list — the "
    "timestamps are added to that message in place, no URL needed.\n\n"
    "Add clear instead of a list to remove them and go back to the chapters "
    "the uploader published (if any)."
)


@request_files()
async def handle_timestamps(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Store hand-entered chapters for a track and resend it with them applied.

    The whole list arrives in one message: the command and URL on the first
    line, the pasted timestamps on the lines below. Storing replaces any
    previous set — there is no append or edit-by-index, so what the curator
    sees in the message is exactly what is stored.
    """
    request = admit(update, context, label="/timestamps")
    if request is None:
        return
    if not request.is_editor:
        logger.warning("Rejected /timestamps from non-editor user %d", request.user_id)
        await request.reply("You are not allowed to edit timestamps for this bot.")
        return

    settings = request.settings
    first_line, _, body = request.text.partition("\n")
    cache = request.deps.cache
    chapters_of = request.deps.chapters
    downloader = request.deps.downloader

    # Two ways in: name the track by URL, or reply to an audio message the bot
    # already sent. The reply form is the one you reach for when the track is
    # sitting right there in the chat.
    replied = request.message.reply_to_message
    replied_audio = getattr(replied, "audio", None) if replied is not None else None

    parsed_url = request.first_url(first_line)
    video_id: str | None = None

    if parsed_url is not None:
        # Manual chapters are keyed by the cache key, so the URL must resolve to
        # a concrete one. Playlists have no single key; on.soundcloud.com short
        # URLs only get theirs after a download resolves the slug, and storing
        # under a guess would file the list where nothing looks for it.
        if parsed_url.url_type == URLType.PLAYLIST:
            await request.reply(
                "/timestamps supports single tracks only (not playlists)."
            )
            return
        video_id = parsed_url.video_id
        if not video_id:
            await request.reply(
                "Please use the full track URL — this short link has no cache key "
                "until it is resolved."
            )
            return
    elif replied_audio is not None:
        video_id = await cache.find_by_file_id(replied_audio.file_id)
        if video_id is None:
            await request.reply(
                "I can't tell which track that message is — it may predate the "
                "current cache entry. Send /timestamps with the track URL instead."
            )
            return
    else:
        await request.reply(_TIMESTAMPS_USAGE)
        return

    if not await request.take_rate_slot():
        return

    # --- Clear mode -------------------------------------------------------
    if body.strip() == "" and first_line.strip().lower().endswith(" clear"):
        async with _media_locks.hold(video_id):
            removed = await chapters_of.clear_manual(video_id)
            # Fall back to whatever the uploader published, if anything.
            remaining = await chapters_of.upstream(video_id)
            if removed and replied is not None and parsed_url is None:
                # The message is still showing the list we just deleted.
                await _apply_chapters_in_place(
                    context,
                    replied,
                    video_id=video_id,
                    title=_usable_track_title(
                        getattr(replied_audio, "title", None), video_id
                    )
                    or caption_title(getattr(replied, "caption", None))
                    or video_id,
                    chapters=remaining,
                    paginate=settings.CHAPTER_PAGES_ENABLED,
                )
        await request.reply(
            "Removed your timestamps for this track."
            if removed
            else "No hand-entered timestamps were stored for this track."
        )
        return

    if body.strip() == "":
        await request.reply(_TIMESTAMPS_USAGE)
        return

    # --- Parse ------------------------------------------------------------
    # Duration bounds the timestamps. The reply form already has it (and the
    # title) on the audio message, so it costs nothing there; the URL form has
    # to ask yt-dlp, which can fail for reasons that have nothing to do with
    # the pasted list — treat that as best-effort and parse without the bound.
    duration: int | None = None
    display_title: str | None = None
    if parsed_url is None and replied_audio is not None:
        duration = replied_audio.duration or None
        display_title = _usable_track_title(replied_audio.title, video_id) or (
            caption_title(getattr(replied, "caption", None))
        )
    elif parsed_url is not None:
        try:
            metadata = await downloader.fetch_metadata(parsed_url)
        except VideoUnavailableError, DownloadError:
            logger.info(
                "Could not fetch metadata for /timestamps on %s",
                video_id,
                exc_info=True,
            )
        else:
            duration = metadata.duration_seconds
            display_title = clean_title(metadata.title) or None

    try:
        chapters = parse_timestamps(body, duration_seconds=duration)
    except TimestampParseError as exc:
        await request.reply(f"❌ {exc}")
        return

    # --- Store, then show the result --------------------------------------
    # The lock spans store → exists → resend: a concurrent /redownload evicting
    # in the middle would otherwise produce a message showing chapters that are
    # no longer stored, attached to audio that was just replaced.
    async with _media_locks.hold(video_id):
        try:
            view = await chapters_of.set_manual(video_id, chapters)
        except Exception:
            logger.exception("Failed to store manual chapters for %s", video_id)
            await request.reply("❌ Could not save the timestamps. Please try again.")
            return

        # --- Reply form: edit the message that is already in the chat ----
        # No resend — the point of replying to the audio is to see the
        # timestamps appear on that message.
        if replied is not None and parsed_url is None:
            edited = await _apply_chapters_in_place(
                context,
                replied,
                video_id=video_id,
                title=display_title or video_id,
                chapters=view.chapters,
                paginate=settings.CHAPTER_PAGES_ENABLED and view.pageable,
            )
            await request.reply(
                f"✅ Added {len(chapters)} timestamps."
                if edited
                else f"✅ Saved {len(chapters)} timestamps, but that message "
                "could not be edited. Send the link to get a fresh copy."
            )
            return

        if not await cache.exists(video_id):
            await request.reply(
                f"✅ Saved {len(chapters)} timestamps. Send the link to download "
                "the track and they will be applied."
            )
            return

        async with request.progress("handle_timestamps") as progress:
            await progress.set_step(Step.DOWNLOADING, StepStatus.DONE, "Found in cache")
            await progress.set_step(
                Step.PROCESSING, StepStatus.DONE, "Timestamps saved"
            )
            if display_title is None:
                cached_path = await cache.get(video_id)
                if cached_path is not None:
                    cached_title = read_tags(cached_path).title
                    display_title = _usable_track_title(cached_title, video_id)
            await _resend_cached_audio(
                update,
                context,
                progress,
                parsed_url=parsed_url,
                video_id=video_id,
                display_title=display_title or video_id,
                view=view,
            )


# ---------------------------------------------------------------------------
# Chapter resolution + cached-audio resend, shared by /refresh and /timestamps
# ---------------------------------------------------------------------------


async def _apply_chapters_in_place(
    context: ContextTypes.DEFAULT_TYPE,
    message: Message,
    *,
    video_id: str,
    title: str,
    chapters: Chapters | None,
    paginate: bool,
) -> bool:
    """Rewrite an existing audio message's caption to show *chapters*.

    An empty *chapters* rewrites the caption back to a bare title, which is
    what /timestamps ... clear needs: the message must stop showing a list
    that is no longer stored.

    Returns False when Telegram refuses the edit (message too old, not ours,
    caption unchanged) so the caller can say so — the chapters are stored
    either way and will show up on the next send.
    """
    audio_message = build_audio_message(title, chapters, video_id, paginate=paginate)
    try:
        await context.bot.edit_message_caption(
            chat_id=message.chat_id,
            message_id=message.message_id,
            caption=audio_message.caption,
            reply_markup=audio_message.reply_markup,
        )
    except TelegramError:
        # Network errors and timeouts land here too: the chapters are already
        # stored, so the caller reports "saved but not shown" rather than
        # letting the failure escape as an unhandled error.
        logger.warning(
            "Could not edit caption of message %s for %s",
            getattr(message, "message_id", "?"),
            video_id,
            exc_info=True,
        )
        return False

    # Overflow tiers put the rest of the list in follow-up messages; hang them
    # off the audio message so the whole list stays together.
    if audio_message.index_messages:
        await send_chapter_index(
            context.bot,
            message.chat_id,
            message.message_id,
            audio_message.index_messages,
        )
    return True


async def _resend_cached_audio(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    progress: ProgressManager,
    *,
    parsed_url: ParsedURL | None,
    video_id: str,
    display_title: str,
    view: ChapterView,
) -> None:
    """Resend already-cached audio with a freshly built caption.

    Prefers the stored Telegram file_id, falls back to re-uploading the cached
    file, and falls through to a fresh download if the cache entry turns out to
    be gone. Drives *progress* to completion.

    A caller with no URL to fall back on (a reply to an audio message) passes
    *parsed_url* as None and gets an error message instead of a fresh download.
    """
    if update.message is None:
        return

    d = deps(context)
    message = build_audio_message(
        display_title,
        view.chapters,
        video_id,
        paginate=d.settings.CHAPTER_PAGES_ENABLED and view.pageable,
    )
    sent = await send_track(
        context.bot,
        d.cache,
        chat_id=update.message.chat_id,
        track=Track(video_id, title=display_title),
        message=message,
        progress=progress,
    )
    if sent is not None:
        telemetry.note("tracks_sent", 1)
        await finish(progress)
        return

    # Stale cache: exists() said yes but there is no audio and no usable
    # file_id (S3 eviction, race, ...). Recover by downloading fresh instead
    # of surfacing an error, as _process_url does in the same state.
    logger.warning(
        "Resend: cache.exists()=True but nothing to send for %s — "
        "falling through to fresh download",
        video_id,
    )
    telemetry.note("cache", "stale")
    await _reset_after_failed_send(progress)
    if parsed_url is None:
        await progress.set_step(
            Step.UPLOADING,
            StepStatus.ERROR,
            "The cached copy is gone — send the link to download it again",
        )
        return
    await _process_url(update, context, progress, parsed_url, skip_cache_lookup=True)


async def _reset_after_failed_send(progress: ProgressManager) -> None:
    """Clear the upload state a failed send left, before a fresh download."""
    await progress.stop_upload_animation()
    await progress.set_step(Step.PROCESSING, StepStatus.PENDING)
    await progress.set_step(Step.UPLOADING, StepStatus.PENDING)


# ---------------------------------------------------------------------------
# /refresh command — re-fetch chapters/metadata for a cached track, resend
# ---------------------------------------------------------------------------


_REFRESH_USAGE = (
    "Usage: /refresh <YouTube or SoundCloud URL>\n"
    "Re-checks chapters/metadata for a cached track and resends it.\n"
    "Cache miss falls through to a full download."
)


@request_files()
async def handle_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Refresh cached metadata (chapters) and resend the audio.

    - Cache miss: falls through to a normal download (same as handle_url).
    - Cache hit: fetch_metadata only, update chapters if they changed, then
      resend via file_id (fallback: re-upload from cache) with the fresh caption.
    - Always resends on the hit path — the user asked for a refresh, so a
      silent "nothing changed" would be confusing.
    """
    request = admit(update, context, label="/refresh")
    if request is None:
        return
    parsed_url = request.first_url()
    if parsed_url is None:
        await request.reply(_REFRESH_USAGE)
        return

    # Refresh is a per-video operation; playlist-level metadata has no
    # cached chapters to refresh.
    if parsed_url.url_type != URLType.SINGLE:
        await request.reply(
            "/refresh supports single videos only (not playlists or mixes)."
        )
        return

    if not await request.take_rate_slot():
        return

    cache = request.deps.cache
    downloader = request.deps.downloader
    video_id = parsed_url.video_id

    async with request.progress("handle_refresh") as progress:
        with _request_telemetry("refresh", parsed_url):
            async with _hold_track(video_id):
                # --- Cache miss → full download (no silent no-op) ----------------
                # parsed_url.video_id is None for on.soundcloud.com short URLs; we
                # can't key the cache without resolving the slug first. Falling
                # through to a full download is suboptimal (it re-downloads audio
                # that may already be cached under the resolved sc_slug) but still
                # correct — the user gets the track they asked to refresh. Users who
                # want the cheap metadata-only path should paste the canonical URL.
                if not video_id or not await cache.exists(video_id):
                    await _process_url(update, context, progress, parsed_url)
                    return

                # --- Cache hit → metadata-only refresh ---------------------------
                # The audio file is already cached; only upstream metadata is fetched.
                # Keep this out of the DOWNLOADING step so the progress UI does not
                # imply that the audio is being downloaded again.
                telemetry.note("cache", "hit")
                await progress.set_step(
                    Step.DOWNLOADING, StepStatus.DONE, "Found in cache"
                )
                await progress.set_step(
                    Step.PROCESSING, StepStatus.ACTIVE, "Fetching metadata…"
                )
                try:
                    metadata = await downloader.fetch_metadata(parsed_url)
                except (VideoUnavailableError, DownloadError) as exc:
                    telemetry.note("outcome", f"download_error:{exc.kind.value}")
                    logger.info(
                        "Refresh metadata fetch failed for %s", video_id, exc_info=True
                    )
                    await progress.set_step(Step.PROCESSING, StepStatus.ERROR)
                    await _edit_error(progress, f"❌ {_user_facing_error(exc)}")
                    return

                # The stored upstream set is updated, but a hand-entered set still wins
                # for display — /refresh must not undo /timestamps.
                view = await request.deps.chapters.refresh(video_id, metadata.chapters)

                await progress.set_step(Step.PROCESSING, StepStatus.DONE)

                display_title = clean_title(metadata.title) or video_id
                await _resend_cached_audio(
                    update,
                    context,
                    progress,
                    parsed_url=parsed_url,
                    video_id=video_id,
                    display_title=display_title,
                    view=view,
                )


_CHAPTERS_USAGE = (
    "Usage: /chapters <YouTube or SoundCloud URL>\n"
    "Paginated chapter captions. Works only for cached single tracks."
)


@request_files()
async def handle_chapters(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send cached audio with paginated chapter captions.

    This is intentionally cache-only: the command may fetch metadata, but it
    never downloads audio from the source. Normal URL handling remains the
    stable path.
    """
    request = admit(update, context, label="/chapters")
    if request is None:
        return
    if not request.settings.CHAPTER_PAGES_ENABLED:
        await request.reply("Chapter pages are disabled.")
        return

    parsed_url = request.first_url()
    if parsed_url is None:
        await request.reply(_CHAPTERS_USAGE)
        return
    if parsed_url.url_type != URLType.SINGLE or not parsed_url.video_id:
        await request.reply("/chapters supports cached single tracks only.")
        return

    if not await request.take_rate_slot():
        return

    cache = request.deps.cache
    downloader = request.deps.downloader
    video_id = parsed_url.video_id

    if not await cache.exists(video_id):
        await request.reply(
            "This track is not cached yet. Send the URL normally first."
        )
        return

    chapters_of = request.deps.chapters
    view = await chapters_of.lookup(video_id)
    if view.suppressed:
        await request.reply("No chapters found for this track.")
        return
    display_title = video_id
    metadata_checked = False
    if not view.chapters:
        status = await request.reply("Fetching chapter metadata...")
        try:
            metadata = await downloader.fetch_metadata(parsed_url)
        except (VideoUnavailableError, DownloadError) as exc:
            await status.edit_text(f"❌ {_user_facing_error(exc)}")
            return
        metadata_checked = True
        display_title = _usable_track_title(metadata.title, video_id) or video_id
        if metadata.chapters:
            view = await chapters_of.refresh(video_id, metadata.chapters)
        with contextlib.suppress(Exception):
            await status.delete()

    if not view.chapters:
        await request.reply("No chapters found for this track.")
        return

    cached_path = await cache.get(video_id)
    cached_artist = None
    if cached_path is not None:
        tags = read_tags(cached_path)
        cached_title, cached_artist = tags.title, tags.artist
        cached_display_title = _usable_track_title(cached_title, video_id)
        if display_title == video_id and cached_display_title:
            display_title = cached_display_title

    if display_title == video_id and not metadata_checked:
        try:
            metadata = await downloader.fetch_metadata(parsed_url)
        except VideoUnavailableError, DownloadError:
            logger.info(
                "Could not fetch display title for cached chapters %s",
                video_id,
                exc_info=True,
            )
        else:
            display_title = _usable_track_title(metadata.title, video_id) or video_id

    pages = build_chapter_pages(display_title, view.chapters)
    if not pages:
        await request.reply(
            "These chapters do not fit in pages: the titles are too long or "
            "there are too many."
        )
        return

    if len(pages) > 1 and not view.pageable:
        await request.reply(
            "Could not save this track's chapters, so they can't be shown as "
            "pages. Use /refresh with the link to get the full list."
        )
        return

    markup = build_chapter_pages_markup(video_id, pages)
    if len(pages) > 1 and markup is None:
        await request.reply("This cache key is too long for Telegram callback buttons.")
        return

    sent = await send_track(
        context.bot,
        cache,
        chat_id=request.message.chat_id,
        track=Track(
            video_id,
            title=display_title,
            artist=cached_artist,
            path=cached_path,
            path_looked_up=True,
        ),
        message=AudioMessage.paged(pages[0].caption, markup),
        progress=None,
    )
    if sent is None:
        await request.reply(
            "Cached audio file is missing. Send the link to download it again."
        )


async def handle_chapter_page_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle inline buttons for experimental chapter caption pages."""
    query = update.callback_query
    if query is None:
        return

    settings = deps(context).settings
    if not settings.CHAPTER_PAGES_ENABLED:
        await query.answer("Chapter pages are disabled.", show_alert=True)
        return

    if update.effective_user is not None and not is_allowed(
        update.effective_user.id, settings
    ):
        await query.answer("Not allowed.", show_alert=True)
        return

    parsed = parse_chapter_page_callback_data(query.data or "")
    if parsed is None:
        await query.answer("Invalid chapter page.", show_alert=True)
        return
    video_id, page_index = parsed

    message_key = _chapter_page_message_key(query.message)
    edit_lock = None
    if message_key is not None:
        edit_lock = _chapter_page_edit_locks.setdefault(message_key, asyncio.Lock())
        if edit_lock.locked():
            await query.answer()
            return
        await edit_lock.acquire()

    try:
        chapters = (await deps(context).chapters.lookup(video_id)).chapters
        if not chapters:
            with contextlib.suppress(TelegramError):
                await query.answer(
                    "These chapters are no longer stored. Use /refresh with the link.",
                    show_alert=True,
                )
            return

        title = caption_title(getattr(query.message, "caption", None)) or video_id
        pages = build_chapter_pages(title, chapters)
        if not pages or page_index >= len(pages):
            with contextlib.suppress(TelegramError):
                await query.answer(
                    "This chapter list has changed. Send the link again.",
                    show_alert=True,
                )
            return

        markup = build_chapter_pages_markup(video_id, pages)
        if len(pages) > 1 and markup is None:
            with contextlib.suppress(TelegramError):
                await query.answer()
            return

        # A slow remote chapter lookup can outlive Telegram's callback answer
        # window; do not let an expired answer block the valid caption edit.
        with contextlib.suppress(TelegramError):
            await query.answer()

        try:
            await query.edit_message_caption(
                caption=pages[page_index].caption,
                reply_markup=markup,
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    finally:
        if edit_lock is not None and message_key is not None:
            edit_lock.release()
            if _chapter_page_edit_locks.get(message_key) is edit_lock:
                _chapter_page_edit_locks.pop(message_key, None)


def _chapter_page_message_key(message: object | None) -> tuple[int, int] | None:
    if message is None:
        return None
    chat_id = getattr(message, "chat_id", None)
    if not isinstance(chat_id, int):
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
    message_id = getattr(message, "message_id", None)
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return None
    return chat_id, message_id


async def _process_url(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    progress: ProgressManager,
    parsed_url: ParsedURL,
    skip_cache_lookup: bool = False,
) -> None:
    """Serialize same-video processing, then run the cache/download/upload flow.

    Single videos hold a per-media lock for the whole sequence so two concurrent
    requests for the same uncached URL don't both download it — the second waits
    and then hits the cache the first populated. Playlists have no single cache
    key and are not deduplicated.

    The lock intentionally spans the entire cache-check → download → upload
    sequence, not just the download: same-id requests are rare, and holding it
    through the upload keeps the dedup logic simple and guarantees the second
    request sees a fully durable cache entry (audio + file_id + chapters) rather
    than racing a half-written one.

    With *skip_cache_lookup* the download always runs: the caller has evicted
    the track, or found nothing to send behind its cache entry. That caller has
    also noted what the cache held.

    The caller owns the telemetry event. /timestamps opens none, so nothing is
    logged for a download it falls back to.
    """
    async with _hold_track(parsed_url.video_id):
        await _process_url_inner(
            update, context, progress, parsed_url, skip_cache_lookup
        )


async def _process_url_inner(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    progress: ProgressManager,
    parsed_url: ParsedURL,
    skip_cache_lookup: bool,
) -> None:
    """Cache check → download → upload, with the track already locked."""
    if update.message is None:
        return

    d = deps(context)
    settings, downloader, cache = d.settings, d.downloader, d.cache
    video_id = parsed_url.video_id  # None for playlists
    paginate = settings.CHAPTER_PAGES_ENABLED

    # --- Cache check (single videos only) --------------------------------
    cache_hit = False
    if video_id is not None and not skip_cache_lookup:
        cache_hit = await cache.exists(video_id)
        telemetry.note("cache", "hit" if cache_hit else "miss")
    if cache_hit and video_id is not None:
        await progress.set_step(Step.DOWNLOADING, StepStatus.DONE, "Found in cache")
        # A failed read must not cost the user a stored file_id that would
        # have worked: send_track tries the file_id first and asks again.
        cached_path: Path | None = None
        looked_up = False
        try:
            cached_path = await cache.get(video_id)
            looked_up = True
        except Exception:
            logger.warning("Cache read failed for %s", video_id, exc_info=True)
        tags = read_tags(cached_path) if cached_path else AudioTags()
        tag_title, tag_artist = tags.title, tags.artist
        title = _usable_track_title(tag_title, video_id) or video_id
        view = await d.chapters.lookup(video_id)
        message = build_audio_message(
            title, view.chapters, video_id, paginate=paginate and view.pageable
        )
        await progress.set_step(Step.PROCESSING, StepStatus.DONE)
        sent = await send_track(
            context.bot,
            cache,
            chat_id=update.message.chat_id,
            track=Track(
                video_id,
                title=title,
                artist=tag_artist,
                path=cached_path,
                path_looked_up=looked_up,
            ),
            message=message,
            progress=progress,
        )
        if sent is not None:
            telemetry.note("tracks_sent", 1)
            await finish(progress)
            return
        # Cache metadata said "exists" but there is no audio and no usable
        # file_id (S3 error, race eviction, ...). Fall through to a fresh
        # download instead of leaving a stale progress message.
        logger.warning("Cache exists() but nothing to send for %s", video_id)
        telemetry.note("cache", "stale")
        await _reset_after_failed_send(progress)

    # --- Download ---------------------------------------------------------
    chat_id = update.message.chat_id  # captured once; update.message is non-None here

    try:
        is_playlist = parsed_url.url_type == URLType.PLAYLIST
        initial_detail = "Fetching playlist…" if is_playlist else ""
        await progress.set_step(Step.DOWNLOADING, StepStatus.ACTIVE, initial_detail)

        async def on_progress(dp: DownloadProgress) -> None:
            if dp.status == "retrying":
                # A silent 30-second gap reads as a hang; say what is happening.
                wait = dp.eta_seconds or 0
                await progress.set_step(
                    Step.DOWNLOADING,
                    StepStatus.ACTIVE,
                    f"Download was refused, retrying in {wait}s…",
                )
                return
            await progress.set_downloading_progress(dp.percentage)

        # A track counts as sent only once its upload succeeded. A playlist
        # streams each track as it finishes downloading, and the downloader
        # swallows an exception from that callback so one bad track does not
        # stop the rest; counting a track before its upload ran would report
        # success for a track the user never got. Counted per occurrence, not
        # per video id: a playlist may list one video twice, and each is sent.
        sent_count = 0
        failed_count = 0
        # How many times each finished file was streamed.
        streamed: Counter[Path] = Counter()
        # A playlist uploads each track from inside the download call; that
        # time is the upload's, not the download's.
        streamed_upload_s = 0.0

        async def deliver(result: DownloadResult) -> None:
            nonlocal sent_count, failed_count
            try:
                await progress.set_step(Step.UPLOADING, StepStatus.ACTIVE)
                sent = await send_downloaded_track(
                    context.bot,
                    cache,
                    chat_id=chat_id,
                    result=result,
                    paginate=paginate,
                    progress=progress,
                )
            except Exception:
                logger.exception("Could not send %s", result.video_id)
                sent = False
            if sent:
                sent_count += 1
            else:
                failed_count += 1

        async def on_track_ready(result: DownloadResult) -> None:
            nonlocal streamed_upload_s
            streamed[result.file_path] += 1
            started = time.monotonic()
            await deliver(result)
            streamed_upload_s += time.monotonic() - started

        async def on_track_start(idx: int, total: int, title: str) -> None:
            await progress.set_playlist_context(
                track_index=idx, total_tracks=total, track_title=title
            )
            await progress.set_step(Step.DOWNLOADING, StepStatus.ACTIVE)

        download_started = time.monotonic()
        try:
            results = await downloader.download(
                parsed_url,
                progress_callback=on_progress,
                max_tracks=settings.PLAYLIST_MAX_TRACKS,
                track_start_callback=on_track_start if is_playlist else None,
                track_ready_callback=on_track_ready if is_playlist else None,
            )
        finally:
            telemetry.record(
                "download",
                time.monotonic() - download_started - streamed_upload_s,
            )
    except FileTooLargeError as exc:
        telemetry.note("outcome", "too_large")
        logger.exception("File too large for user download")
        await progress.set_step(Step.UPLOADING, StepStatus.ERROR, "File too large")
        await _edit_error(
            progress,
            f"❌ {_user_facing_error(exc)}",
        )
        return
    except DownloadError as exc:
        telemetry.note("outcome", f"download_error:{exc.kind.value}")
        logger.exception("Download error")
        await progress.set_step(Step.DOWNLOADING, StepStatus.ERROR)
        await _edit_error(
            progress,
            f"❌ {_user_facing_error(exc)}",
        )
        return

    # --- Cache store + Upload -------------------------------------------
    await progress.set_step(Step.DOWNLOADING, StepStatus.DONE)

    # Upload whatever was not already streamed (a single track, or a playlist
    # track whose callback never ran). A track streamed and failed is not
    # retried here.
    for result in results:
        if streamed[result.file_path]:
            streamed[result.file_path] -= 1
            continue
        await deliver(result)

    telemetry.note("tracks_sent", sent_count)
    if not results:
        telemetry.note("outcome", "no_tracks")
    telemetry.note("downloaded_bytes", sum(r.file_size_bytes for r in results))
    telemetry.note("audio_s", sum(r.duration_seconds or 0 for r in results) or None)
    if failed_count:
        telemetry.note("outcome", f"send_failed:{failed_count}")
        attempted = sent_count + failed_count
        await progress.set_step(
            Step.UPLOADING,
            StepStatus.ERROR,
            f"{failed_count} of {attempted} tracks could not be sent"
            if attempted > 1
            else "The track could not be sent",
        )
        return  # leave the message up so the user sees it; guard stops the rest
    await finish(progress)


def _usable_track_title(title: str | None, video_id: str) -> str | None:
    """Return a display title, rejecting IDs and source URLs stored in tags."""
    cleaned = clean_title(title or "")
    if not cleaned or cleaned == video_id:
        return None
    lowered = cleaned.lower()
    if lowered.startswith(("http://", "https://", "www.")):
        return None
    if "youtube.com/" in lowered or "youtu.be/" in lowered:
        return None
    return cleaned


async def _edit_error(progress: ProgressManager, text: str) -> None:
    """Force-update the progress message with an error summary."""
    try:
        await progress.edit_text(text)
    except Exception:
        logger.exception("Failed to edit error message")
