"""yt-dlp audio downloader wrapper.

All yt-dlp operations run in asyncio.to_thread because yt-dlp is synchronous.
Progress hooks are bridged from yt-dlp's sync callback to an async callback via
asyncio.run_coroutine_threadsafe.

Security notes:
- track_id (cache key) is validated against _TRACK_ID_RE before use.
- Output template uses %(id)s — yt-dlp controls the filename; no user input
  reaches the filesystem path directly.
- URLs are passed to YoutubeDL() Python API only; never to a shell subprocess.

Download isolation:
- Each download writes into a private ``.dl-<token>`` subdirectory of
  download_dir keyed by a per-call uuid. A timed-out yt-dlp worker thread that
  keeps running (it cannot be cancelled — only its blocking socket call
  unblocks it, bounded by ``socket_timeout``) can therefore never collide with
  a fresh request for the same video id, which previously shared the flat
  ``{id}.{ext}`` path. The kept audio file is moved out to the canonical
  ``{download_dir}/{id}.{ext}`` location so the cache layer is unchanged, and
  the per-download dir is removed. Orphaned ``.dl-*`` dirs left behind by a
  lingering thread are reaped by the periodic stale-tmp job (see
  :func:`src.cache.disk.cleanup_stale_tmp`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from urllib.parse import urlparse as _urlparse

import yt_dlp

from src.downloader.failures import DownloadError as DownloadError
from src.downloader.failures import FailureKind as FailureKind
from src.downloader.failures import FileTooLargeError as FileTooLargeError
from src.downloader.failures import GeoBlockedError as GeoBlockedError
from src.downloader.failures import VideoUnavailableError as VideoUnavailableError
from src.downloader.failures import (
    failure_from,
    redacted_cause,
    unexpected_failure,
)
from src.downloader.url_parser import (
    ParsedURL,
    Platform,
    URLType,
    parse_soundcloud_url,
)
from src.utils.keyed_lock import KeyedLock

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public data models
# ---------------------------------------------------------------------------

# Accepts YouTube 11-char IDs, SoundCloud numeric IDs, and sc_slug cache keys
_TRACK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Audio file discovery. The preferred extensions are tried by exact name first.
# The glob fallback then accepts any remaining file EXCEPT a known sidecar — a
# denylist (not an audio allowlist) so unusual but legitimate audio containers
# yt-dlp may emit (weba, m4b, alac, …) are never wrongly rejected, while
# thumbnails / metadata / partial files are.
_PREFERRED_AUDIO_EXTS: tuple[str, ...] = ("m4a", "webm", "opus", "mp3", "ogg")
_SIDECAR_EXTS: frozenset[str] = frozenset(
    {
        "jpg",
        "jpeg",
        "png",
        "webp",
        "gif",
        "json",  # also matches the .info.json sidecar (suffix is .json)
        "part",  # yt-dlp partial download
        "ytdl",  # yt-dlp resume state
        "temp",
        "description",
        "vtt",
        "srt",
        "lrc",
        "txt",
    }
)


# (start_seconds, title)
Chapter = tuple[int, str]


@dataclass(frozen=True)
class DownloadResult:
    """Metadata and location of a successfully downloaded audio file."""

    file_path: Path
    video_id: str
    title: str
    artist: str | None  # uploader/channel
    duration_seconds: int | None
    thumbnail_url: str | None
    file_size_bytes: int
    chapters: tuple[Chapter, ...] | None = None


@dataclass(frozen=True)
class TrackMetadata:
    """Metadata-only snapshot used by the /refresh flow.

    Returned by :meth:`AudioDownloader.fetch_metadata` without touching disk:
    yt-dlp is invoked with ``download=False`` so only the info_dict is fetched.
    """

    video_id: str
    title: str
    chapters: tuple[Chapter, ...] | None
    # Used to reject hand-entered timestamps that fall past the end of the
    # track. None when yt-dlp did not report a duration.
    duration_seconds: int | None = None


@dataclass(frozen=True)
class DownloadProgress:
    """Snapshot of download progress emitted by the progress hook."""

    status: str  # "downloading" | "processing" | "done" | "error"
    percentage: float | None  # 0.0–100.0, None if unknown
    speed_bps: float | None  # bytes/sec, None if unknown
    eta_seconds: int | None
    filename: str | None


# ---------------------------------------------------------------------------
# Type alias
# ---------------------------------------------------------------------------

ProgressCallback = Callable[[DownloadProgress], Coroutine[Any, Any, None]]
TrackStartCallback = Callable[[int, int, str], Coroutine[Any, Any, None]]
TrackReadyCallback = Callable[["DownloadResult"], Coroutine[Any, Any, None]]


async def _run_blocking[**P, T](
    func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Run blocking work off the event loop.

    Kept as a small wrapper so tests can replace the thread offload strategy
    without patching ``asyncio`` globally.
    """
    return await asyncio.to_thread(func, *args, **kwargs)


def _js_runtimes() -> dict[str, dict[str, str]]:
    """yt-dlp ``js_runtimes`` option for YouTube's signature/n challenges.

    deno is yt-dlp's default and recommended runtime; the yt-dlp[pin-deno]
    extra installs it into the venv and yt-dlp-ejs supplies the solver
    scripts. A fresh dict per call: YoutubeDL edits the one it is given.
    scripts/smoke_test.py checks the same runtimes after each deploy.
    """
    return {"deno": {}}


class _ProxyRedactor:
    """Removes a proxy URL and its credentials from text bound for a log.

    Built from the proxy one yt-dlp call actually used, so the text of that
    call's errors is redacted for exactly that route. The whole URL becomes
    ``<proxy>`` (credentials or not: a log has no use for it), a userinfo
    left elsewhere in the text is dropped, and the password on its own, raw or
    percent-decoded, becomes ``<redacted>``.
    """

    def __init__(self, proxy_url: str | None) -> None:
        self._replacements: list[tuple[str, str]] = []
        if not proxy_url:
            return
        self._replacements.append((proxy_url, "<proxy>"))
        try:
            netloc = _urlparse(proxy_url).netloc
        except ValueError:
            return
        userinfo, at, _host = netloc.rpartition("@")
        if not at:
            return
        password = userinfo.partition(":")[2]
        for form in dict.fromkeys((userinfo, unquote(userinfo))):
            self._replacements.append((f"{form}@", ""))
        for form in dict.fromkeys((password, unquote(password))):
            if form:
                self._replacements.append((form, "<redacted>"))

    def __call__(self, text: str) -> str:
        for secret, replacement in self._replacements:
            text = text.replace(secret, replacement)
        return text


class _YtdlpLog:
    """yt-dlp's ``logger`` option: its error lines, redacted, into our log.

    Without a logger, yt-dlp prints each ERROR line straight to stderr, which
    is the container log, before raising. That line can quote the proxy URL,
    so it has to pass the same redaction as our error. Once a logger is set
    yt-dlp stops honouring ``quiet`` and ``no_warnings`` and hands it
    everything; this drops what those options dropped.
    """

    def __init__(self, redact: _ProxyRedactor) -> None:
        self._redact = redact

    def debug(self, msg: str) -> None:
        """Progress and status lines, which ``quiet`` silenced."""

    def info(self, msg: str) -> None:
        """Not called by yt-dlp today; silenced like ``debug`` if it ever is."""

    def warning(self, msg: str) -> None:
        """Warnings, which ``no_warnings`` silenced."""

    def error(self, msg: str) -> None:
        # Our caller raises right after and the handler logs that error, so
        # this is a warning; it is the only record of why a skipped playlist
        # track failed.
        logger.warning("yt-dlp: %s", self._redact(msg))


class _Purpose(Enum):
    """What a yt-dlp call is for. Decides the purpose-specific options."""

    DOWNLOAD = "download"  # fetch audio, thumbnail and tags into output_dir
    METADATA = "metadata"  # info_dict only, for /refresh and /timestamps
    PLAYLIST_PROBE = "playlist_probe"  # flat entry list, no per-track extraction


def _ydl_options(
    purpose: _Purpose,
    *,
    proxy_url: str | None,
    cookies_file: str | None,
    socket_timeout: int,
    output_dir: Path | None = None,
    progress_hook: Callable[[dict[str, Any]], None] | None = None,
    playlistend: int | None = None,
) -> dict[str, Any]:
    """Build the options dict for one yt-dlp call.

    The options every call needs are set here once, so a call cannot forget
    one: ``socket_timeout`` is the backstop that lets a timed-out worker thread
    unblock, and ``js_runtimes`` answers YouTube's signature challenge, which
    even metadata-only calls can hit. *proxy_url* is the network route for this
    one call, passed in rather than read from the downloader, so an attempt can
    choose its route. yt-dlp's own error lines go through ``logger``, redacted
    for that route.

    A fresh dict per call: YoutubeDL edits the one it is given.
    """
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": socket_timeout,
        "js_runtimes": _js_runtimes(),
        "logger": _YtdlpLog(_ProxyRedactor(proxy_url)),
    }
    if proxy_url is not None:
        opts["proxy"] = proxy_url
    if cookies_file is not None:
        opts["cookiefile"] = cookies_file

    if purpose is _Purpose.DOWNLOAD:
        if output_dir is None:
            raise ValueError("a download needs an output_dir")
        opts.update(
            {
                "format": "bestaudio[ext=m4a]/bestaudio",
                "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
                "writethumbnail": True,
                "embedchapters": True,
                "postprocessors": [
                    # 1. Convert WebP thumbnail to JPG (must precede embed)
                    {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
                    # 2. Write metadata tags first (ffmpeg -vn strips cover art)
                    {"key": "FFmpegMetadata"},
                    # 3. Embed thumbnail LAST via mutagen (survives ffmpeg)
                    {"key": "EmbedThumbnail"},
                ],
                "noplaylist": True,
                "progress_hooks": [progress_hook] if progress_hook is not None else [],
            }
        )
    elif purpose is _Purpose.METADATA:
        opts.update({"skip_download": True, "noplaylist": True})
    else:  # _Purpose.PLAYLIST_PROBE
        opts.update({"extract_flat": "in_playlist", "noplaylist": False})
        if playlistend is not None:
            opts["playlistend"] = playlistend
    return opts


Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class RetryPolicy:
    """How a download retries a failure classified as transient.

    The defaults are production's. Tests pass a policy that does not wait,
    rather than patching these values, and pin the defaults separately.
    """

    # The wait before each retry, so a download makes ``len(delays) + 1``
    # attempts. The count is derived rather than stated, so the two cannot
    # disagree.
    #
    # The first values here were 2s and 5s, tuned for the stale-signature
    # theory where re-extracting immediately gets a freshly signed URL.
    # Production said otherwise: three attempts inside eleven seconds all
    # returned 403, and the same video downloaded fine minutes later. Whatever
    # the block is, it outlives an eleven-second window, so the retries have to
    # as well. The caller is shown a "retrying" state so the gap does not read
    # as a hang.
    delays: tuple[float, ...] = (5.0, 30.0)

    # Playlists multiply the backoff by the track count: 50 tracks that all
    # fail would sleep 50 x 35s = 29 minutes while holding one of the
    # concurrency permits, queueing everyone else behind a playlist that is
    # already doomed. A transient failure that survives its retries is almost
    # never track-specific (the block is on us, not on that video), so once
    # this many tracks have spent every retry, the rest of the playlist gets
    # one attempt each.
    playlist_giveup: int = 2

    # How the wait is spent. asyncio.sleep in production.
    sleep: Sleep = asyncio.sleep

    def __post_init__(self) -> None:
        if any(delay < 0 for delay in self.delays):
            raise ValueError(f"retry delays cannot be negative: {self.delays}")
        if self.playlist_giveup < 1:
            raise ValueError(
                f"playlist_giveup must be at least 1: {self.playlist_giveup}"
            )

    @property
    def attempts(self) -> int:
        """Total attempts per download, the first one included."""
        return len(self.delays) + 1


_PRODUCTION_RETRY = RetryPolicy()


class _PlaylistRetries:
    """The retry budget one playlist download shares across its tracks.

    Each track asks for its delays before it starts and the retry loop reports
    a track that spent them all, so the playlist never works out from the
    attempt count whether a failure was retried. See
    :attr:`RetryPolicy.playlist_giveup`.
    """

    def __init__(self, policy: RetryPolicy) -> None:
        self._policy = policy
        self._spent = 0

    def delays(self) -> tuple[float, ...]:
        """The waits the next track gets: the policy's, or none once spent."""
        if self._spent >= self._policy.playlist_giveup:
            return ()
        return self._policy.delays

    def track_spent_its_retries(self) -> None:
        self._spent += 1
        if self._spent == self._policy.playlist_giveup:
            logger.warning(
                "%d playlist tracks exhausted their retries; "
                "remaining tracks will fail fast",
                self._spent,
            )


def _parse_chapters(info: dict[str, Any]) -> tuple[Chapter, ...] | None:
    """Extract and normalise the ``chapters`` field from a yt-dlp info dict.

    Filters out entries with non-numeric start times, missing / blank titles,
    and yt-dlp's ``<Untitled Chapter N>`` placeholders. Returns None when no
    usable chapters remain so callers can treat "no chapters" uniformly.
    """
    raw_chapters = info.get("chapters")
    if not raw_chapters:
        return None
    parsed = tuple(
        (max(0, int(ch["start_time"])), ch["title"])
        for ch in raw_chapters
        if isinstance(ch.get("start_time"), (int, float))
        and isinstance(ch.get("title"), str)
        and ch["title"].strip()
        and not ch["title"].strip().startswith("<Untitled Chapter")
    )
    return parsed or None


# ---------------------------------------------------------------------------
# AudioDownloader
# ---------------------------------------------------------------------------


class AudioDownloader:
    """Async wrapper around yt-dlp for downloading YouTube and SoundCloud audio."""

    def __init__(
        self,
        download_dir: Path,
        max_file_size_bytes: int,
        proxy_url: str | None = None,
        cookies_file: str | None = None,
        max_concurrent_downloads: int = 3,
        download_timeout: int = 1800,
        retry_policy: RetryPolicy = _PRODUCTION_RETRY,
    ) -> None:
        self._download_dir = download_dir
        self._max_file_size_bytes = max_file_size_bytes
        self._proxy_url = proxy_url
        self._cookies_file = cookies_file
        self._semaphore = asyncio.Semaphore(max_concurrent_downloads)
        self._download_timeout = download_timeout
        self._retry = retry_policy
        # One in-flight request per media key, so two callers asking for the
        # same track share one yt-dlp run instead of racing each other.
        self._inflight = KeyedLock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def download(
        self,
        parsed_url: ParsedURL,
        progress_callback: ProgressCallback | None = None,
        max_tracks: int = 50,
        track_start_callback: TrackStartCallback | None = None,
        track_ready_callback: TrackReadyCallback | None = None,
    ) -> list[DownloadResult]:
        """Download audio for a ParsedURL.

        - SINGLE / RADIO_MIX: returns list with one DownloadResult.
        - PLAYLIST: returns one DownloadResult per track (up to max_tracks).

        Raises DownloadError (or subclass) on failure.
        """
        media_key = parsed_url.video_id or parsed_url.canonical_url
        async with self._inflight.hold(media_key), self._semaphore:
            return await self._download_inner(
                parsed_url,
                progress_callback,
                max_tracks,
                track_start_callback,
                track_ready_callback,
            )

    async def fetch_metadata(self, parsed_url: ParsedURL) -> TrackMetadata:
        """Fetch title + chapters for *parsed_url* without downloading audio.

        Uses yt-dlp's ``extract_info(download=False)`` path so no file is
        written and postprocessors are never invoked — roughly an order of
        magnitude cheaper than a full download.  Intended for the /refresh
        flow, which updates cached chapter sidecars in place when the upstream
        author adds timestamps after the original upload.

        Shares the per-media lock and global concurrency semaphore with
        :meth:`download` so bursts of /refresh don't duplicate yt-dlp scrapes
        for the same URL or exceed ``max_concurrent_downloads``.

        Raises :class:`DownloadError` (or subclass) on failure.
        """
        opts = _ydl_options(
            _Purpose.METADATA,
            proxy_url=self._proxy_url,
            cookies_file=self._cookies_file,
            socket_timeout=self._download_timeout,
        )

        media_key = parsed_url.video_id or parsed_url.canonical_url
        async with self._inflight.hold(media_key), self._semaphore:
            try:
                info = await asyncio.wait_for(
                    _run_blocking(
                        self._run_ydl,
                        opts,
                        parsed_url.canonical_url,
                        download=False,
                        context="Failed to fetch metadata",
                    ),
                    timeout=self._download_timeout,
                )
            except TimeoutError as exc:
                raise DownloadError(
                    f"Metadata fetch timed out after {self._download_timeout}s"
                ) from exc

        ydl_id = info.get("id", "")
        if not _TRACK_ID_RE.fullmatch(ydl_id):
            raise DownloadError(f"yt-dlp returned unexpected video id: {ydl_id!r}")

        # Preserve caller's cache-key semantics (SoundCloud uses sc_slug).
        result_id = parsed_url.video_id or ydl_id
        title = info.get("title") or result_id

        raw_duration = info.get("duration")
        duration = int(raw_duration) if isinstance(raw_duration, (int, float)) else None

        return TrackMetadata(
            video_id=result_id,
            title=title,
            chapters=_parse_chapters(info),
            duration_seconds=duration,
        )

    async def _download_inner(
        self,
        parsed_url: ParsedURL,
        progress_callback: ProgressCallback | None = None,
        max_tracks: int = 50,
        track_start_callback: TrackStartCallback | None = None,
        track_ready_callback: TrackReadyCallback | None = None,
    ) -> list[DownloadResult]:
        """Inner download logic, runs under the concurrency semaphore."""
        loop = asyncio.get_running_loop()

        if parsed_url.url_type == URLType.PLAYLIST:
            return await self._download_playlist(
                parsed_url.canonical_url,
                max_tracks,
                parsed_url.platform,
                progress_callback,
                loop,
                track_start_callback=track_start_callback,
                track_ready_callback=track_ready_callback,
            )

        # SINGLE or RADIO_MIX
        # For YouTube: video_id is the 11-char yt ID — used for both file
        #   lookup and as the cache key.
        # For SoundCloud: video_id is our sc_slug cache key; yt-dlp uses its
        #   own numeric ID for the file — so we pass yt_id=None (unknown) and
        #   cache_id=sc_slug so _build_result uses the slug as the result key.
        if parsed_url.platform == Platform.SOUNDCLOUD:
            yt_id = None  # yt-dlp will use the numeric SC track ID for the file
            cache_id = parsed_url.video_id  # sc_slug or None for short URLs
        else:
            yt_id = parsed_url.video_id  # YouTube 11-char ID
            cache_id = None  # use yt-dlp's ID (same thing)

        result = await self._download_one(
            url=parsed_url.canonical_url,
            yt_id=yt_id,
            cache_id=cache_id,
            progress_callback=progress_callback,
            loop=loop,
            delays=self._retry.delays,
        )
        return [result]

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _notify_retry(
        progress_callback: ProgressCallback | None,
        attempt: int,
        delay: float,
    ) -> None:
        """Tell the caller a retry is pending so the wait is not silent.

        Reuses the progress channel rather than adding a second callback: the
        status field is free-form and the handler already switches on it.
        """
        if progress_callback is None:
            return
        try:
            await progress_callback(
                DownloadProgress(
                    status="retrying",
                    percentage=None,
                    speed_bps=None,
                    eta_seconds=int(delay),
                    filename=None,
                )
            )
        except Exception:
            logger.warning("progress_callback raised on retry %d", attempt)

    async def _download_one(
        self,
        url: str,
        yt_id: str | None,
        cache_id: str | None,
        progress_callback: ProgressCallback | None,
        loop: asyncio.AbstractEventLoop,
        *,
        delays: tuple[float, ...],
        on_retries_spent: Callable[[], None] | None = None,
    ) -> DownloadResult:
        """Run yt-dlp for a single URL and return a DownloadResult.

        yt_id    — yt-dlp's expected track ID (used for cleanup on error).
                   None for SoundCloud where the numeric ID is unknown pre-download.
        cache_id — override for the result's video_id (our cache key).
                   None means use whatever yt-dlp returns as info['id'].
        delays, on_retries_spent — see :meth:`_extract_with_retry`.

        Writes into a private per-download directory so a lingering timed-out
        yt-dlp thread can never clobber a concurrent request for the same id.
        """
        info, dl_dir = await self._extract_with_retry(
            url=url,
            yt_id=yt_id,
            progress_callback=progress_callback,
            loop=loop,
            delays=delays,
            on_retries_spent=on_retries_spent,
        )

        try:
            return self._build_result(info, dl_dir, cache_id=cache_id)
        finally:
            # The kept audio file has been moved to the canonical location by
            # _build_result; whatever remains here (sidecars, or an oversized
            # rejected file) is safe to drop with the per-download dir.
            self._cleanup_download_dir(dl_dir)

    async def _extract_with_retry(
        self,
        url: str,
        yt_id: str | None,
        progress_callback: ProgressCallback | None,
        loop: asyncio.AbstractEventLoop,
        *,
        delays: tuple[float, ...],
        on_retries_spent: Callable[[], None] | None = None,
    ) -> tuple[dict[str, Any], Path]:
        """Run yt-dlp until it succeeds or a non-transient failure occurs.

        Returns the info_dict and the isolation dir the audio was written into
        (the caller owns removing it). Each attempt gets a *fresh* dir so a
        partial write from a failed attempt can never be mistaken for the
        audio, and a fresh extraction so YouTube re-signs the media URL —
        that signature is what a transient 403 usually means has gone stale.

        *delays* is the wait before each retry, so there are
        ``len(delays) + 1`` attempts. *on_retries_spent* is called when a
        transient failure outlasted at least one retry, which is what the
        playlist budget counts.

        Timeouts are not retried: the caller already waited the full
        ``download_timeout``, and a second wait would double that budget.
        """
        # The wait after each attempt: one per retry, then None for the last.
        waits: tuple[float | None, ...] = (*delays, None)
        for attempt, delay in enumerate(waits, start=1):
            # Isolate this attempt in its own subdir, keyed by a uuid token, so
            # the flat ``{id}.{ext}`` output path is never shared with another
            # (possibly lingering) download of the same video id.
            dl_dir = self._download_dir / f".dl-{uuid.uuid4().hex}"
            dl_dir.mkdir(parents=True, exist_ok=True)

            ydl_opts = _ydl_options(
                _Purpose.DOWNLOAD,
                proxy_url=self._proxy_url,
                cookies_file=self._cookies_file,
                socket_timeout=self._download_timeout,
                output_dir=dl_dir,
                progress_hook=self._make_sync_progress_hook(progress_callback, loop),
            )

            try:
                info = await asyncio.wait_for(
                    _run_blocking(self._run_ydl, ydl_opts, url),
                    timeout=self._download_timeout,
                )
            except TimeoutError as exc:
                # Remove this download's dir; a lingering worker thread that
                # later recreates files in its own orphaned copy is reaped by
                # the periodic stale-tmp job. Flat-path cleanup is
                # defence-in-depth.
                self._cleanup_partials(yt_id)
                self._cleanup_download_dir(dl_dir)
                raise DownloadError(
                    f"Download timed out after {self._download_timeout}s"
                ) from exc
            except DownloadError as exc:
                # Covers VideoUnavailableError too — partials must not linger
                # regardless of how the failure was classified.
                self._cleanup_partials(yt_id)
                self._cleanup_download_dir(dl_dir)
                if exc.kind is not FailureKind.TRANSIENT:
                    raise
                if delay is None:
                    if attempt > 1 and on_retries_spent is not None:
                        on_retries_spent()
                    raise
                logger.warning(
                    "Transient download failure (attempt %d/%d), retrying in %.0fs: %s",
                    attempt,
                    len(waits),
                    delay,
                    exc,
                )
                await self._notify_retry(progress_callback, attempt, delay)
                await self._retry.sleep(delay)
            else:
                return info, dl_dir

        # Unreachable: the final attempt either returns or re-raises above.
        raise DownloadError("Download failed after all attempts")

    async def _fetch_playlist_metadata(
        self,
        url: str,
        max_tracks: int,
        platform: Platform,
        loop: asyncio.AbstractEventLoop,
    ) -> list[tuple[str, str]]:
        """Fetch playlist entry refs and titles without downloading audio.

        Uses yt-dlp's extract_flat mode for a fast single API call. Returns a
        list of (track_ref, title) pairs capped at max_tracks, where track_ref
        is a bare YouTube video ID or a full track URL (SoundCloud).
        """
        opts = _ydl_options(
            _Purpose.PLAYLIST_PROBE,
            proxy_url=self._proxy_url,
            cookies_file=self._cookies_file,
            socket_timeout=self._download_timeout,
            playlistend=max_tracks,
        )

        try:
            info = await asyncio.wait_for(
                _run_blocking(
                    self._run_ydl,
                    opts,
                    url,
                    download=False,
                    context="Failed to fetch playlist metadata",
                ),
                timeout=self._download_timeout,
            )
        except TimeoutError as exc:
            raise DownloadError("Timed out fetching playlist metadata") from exc

        raw_entries = info.get("entries") or []
        entries: list[tuple[str, str]] = []
        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue

            if platform == Platform.SOUNDCLOUD:
                # SoundCloud flat entries carry a numeric `id` that would be
                # mistaken for a YouTube video ID (it matches _TRACK_ID_RE) and
                # turned into a youtube.com/watch URL. Always download by URL.
                entry_ref = entry.get("url") or entry.get("webpage_url") or ""
                if not entry_ref.startswith(("http://", "https://")):
                    continue
            else:
                entry_ref = entry.get("id") or entry.get("url", "")
                if not entry_ref or not _TRACK_ID_RE.fullmatch(entry_ref):
                    # id is a full URL (non-YouTube fallback) — use url field
                    entry_url = entry.get("url", "")
                    if entry_url.startswith(("http://", "https://")):
                        entry_ref = entry_url
                    else:
                        continue

            title = entry.get("title") or entry_ref
            entries.append((entry_ref, title))

        return entries[:max_tracks]

    async def _download_playlist(
        self,
        url: str,
        max_tracks: int,
        platform: Platform,
        progress_callback: ProgressCallback | None,
        loop: asyncio.AbstractEventLoop,
        track_start_callback: TrackStartCallback | None = None,
        track_ready_callback: TrackReadyCallback | None = None,
    ) -> list[DownloadResult]:
        """Download each playlist track individually, firing callbacks per track."""
        entries = await self._fetch_playlist_metadata(url, max_tracks, platform, loop)
        if not entries:
            raise DownloadError("Playlist is empty or unavailable")

        total = len(entries)
        results: list[DownloadResult] = []
        retries = _PlaylistRetries(self._retry)

        for idx, (track_ref, title) in enumerate(entries, start=1):
            if track_start_callback is not None:
                try:
                    await track_start_callback(idx, total, title)
                except Exception:
                    logger.warning(
                        "track_start_callback raised for track %d/%d", idx, total
                    )

            # Determine the URL (and cache key) to pass to yt-dlp.
            if track_ref.startswith(("http://", "https://")):
                track_url = track_ref
                yt_id = None
                # Derive the stable SoundCloud cache key so a track fetched via
                # a set shares its cache entry with the same track requested as
                # a standalone URL. None falls back to yt-dlp's numeric id.
                parsed_track = parse_soundcloud_url(track_url)
                cache_id = parsed_track.video_id if parsed_track else None
            else:
                track_url = f"https://www.youtube.com/watch?v={track_ref}"
                yt_id = track_ref
                cache_id = None

            try:
                result = await self._download_one(
                    url=track_url,
                    yt_id=yt_id,
                    cache_id=cache_id,
                    progress_callback=progress_callback,
                    loop=loop,
                    delays=retries.delays(),
                    on_retries_spent=retries.track_spent_its_retries,
                )
            except FileTooLargeError as exc:
                logger.warning("Skipping playlist track %s: %s", track_ref, exc)
                continue
            except DownloadError:
                logger.warning("Skipping failed playlist track %s", track_ref)
                continue

            results.append(result)

            if track_ready_callback is not None:
                try:
                    await track_ready_callback(result)
                except Exception:
                    logger.warning(
                        "track_ready_callback raised for track %d/%d", idx, total
                    )

        if not results and entries:
            raise DownloadError(
                f"All {total} playlist entries were unavailable or failed"
            )
        return results

    # ------------------------------------------------------------------
    # yt-dlp orchestration (synchronous — runs inside to_thread)
    # ------------------------------------------------------------------

    def _run_ydl(
        self,
        ydl_opts: dict[str, Any],
        url: str,
        *,
        download: bool = True,
        context: str = "Download failed",
    ) -> dict[str, Any]:
        """Call yt-dlp synchronously and translate any failure into our errors.

        Every yt-dlp call (download, metadata, playlist probe) goes through
        here, so every failure is classified the same way: see
        :mod:`src.downloader.failures`. Our error's message is redacted before
        it is classified or stored, and so is everything chained to it: the
        cause is a redacted copy of yt-dlp's exception and its chain, never
        the exception itself (see :func:`redacted_cause`).
        """
        redact = _ProxyRedactor(ydl_opts.get("proxy"))
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info: dict[str, Any] = ydl.extract_info(url, download=download)
            return info
        except asyncio.CancelledError:
            raise
        except (
            yt_dlp.utils.DownloadError,
            yt_dlp.utils.ExtractorError,
            yt_dlp.utils.UnsupportedError,
        ) as exc:
            failure = failure_from(redact(str(exc)), context=context)
            upstream: BaseException = exc
        except Exception as exc:
            failure = unexpected_failure(
                redact(f"unexpected error: {exc}"), context=context
            )
            upstream = exc
        # Raised here rather than inside the handler, where Python would attach
        # the unredacted exception as __context__ despite the explicit cause.
        raise failure from redacted_cause(upstream, redact)

    # ------------------------------------------------------------------
    # DownloadResult construction
    # ------------------------------------------------------------------

    def _build_result(
        self,
        info: dict[str, Any],
        dl_dir: Path,
        cache_id: str | None = None,
    ) -> DownloadResult:
        """Build a DownloadResult from a yt-dlp info_dict.

        dl_dir   — the per-download isolation directory the audio was written
                   into. The kept file is moved out to the canonical
                   ``{download_dir}/{id}.{ext}`` path so the cache layer and the
                   handler see the same flat location as before.
        cache_id — if provided, used as result.video_id (our cache key).
                   The yt-dlp info['id'] is still used to locate the file on disk.
        """
        ydl_id = info.get("id", "")
        # Validate yt-dlp's ID first — it is used for filesystem operations
        if not _TRACK_ID_RE.fullmatch(ydl_id):
            raise DownloadError(f"yt-dlp returned unexpected video id: {ydl_id!r}")

        # File on disk always uses yt-dlp's own ID. Look inside the per-download
        # dir first, then fall back to the flat download_dir (the canonical
        # location used by tests and tolerant of any prior in-place write).
        located = self._find_audio_file(ydl_id, dl_dir, self._download_dir)
        file_path = self._move_to_canonical(located)
        try:
            file_size = file_path.stat().st_size
        except FileNotFoundError as exc:
            raise DownloadError(
                f"Downloaded file disappeared before processing for id={ydl_id!r}"
            ) from exc

        if file_size > self._max_file_size_bytes:
            # Remove the oversized file (and sidecars) now — it will never be
            # sent, and leaving it risks filling the disk under repeated
            # requests before the periodic tmp cleanup runs. The per-download
            # dir is dropped separately by the caller's finally block.
            self._cleanup_partials(ydl_id)
            raise FileTooLargeError(file_size, self._max_file_size_bytes)

        # The result's video_id is the cache key: caller override or yt-dlp ID
        result_id = cache_id if cache_id is not None else ydl_id

        artist = info.get("uploader") or info.get("channel") or None

        # Only accept http(s) thumbnail URLs — reject data:, file:, etc.
        raw_thumb = info.get("thumbnail")
        thumbnail_url = (
            raw_thumb
            if isinstance(raw_thumb, str)
            and raw_thumb.startswith(("http://", "https://"))
            else None
        )

        chapters = _parse_chapters(info)

        return DownloadResult(
            file_path=file_path,
            video_id=result_id,
            title=info["title"],
            artist=artist,
            duration_seconds=info.get("duration"),
            thumbnail_url=thumbnail_url,
            file_size_bytes=file_size,
            chapters=chapters,
        )

    def _find_audio_file(self, ydl_id: str, *search_dirs: Path) -> Path:
        """Locate the downloaded audio file for *ydl_id* in *search_dirs*.

        Directories are searched in order; within each, preferred extensions are
        tried by exact name first, then a glob fallback accepts any remaining
        file that is not a known sidecar (``.jpg`` thumbnail, ``.info.json``,
        ``.part``) — these must never be mistaken for the audio.
        """
        for directory in search_dirs:
            for ext in _PREFERRED_AUDIO_EXTS:
                candidate = directory / f"{ydl_id}.{ext}"
                if candidate.exists():
                    return candidate

            # Fallback: any remaining file that is not a known sidecar, to
            # tolerate an unexpected audio container yt-dlp may have produced.
            for candidate in sorted(directory.glob(f"{ydl_id}.*")):
                if candidate.suffix.lower().lstrip(".") not in _SIDECAR_EXTS:
                    return candidate

        searched = ", ".join(str(d) for d in search_dirs)
        raise DownloadError(
            f"Downloaded file not found for id={ydl_id!r} in {searched}"
        )

    def _move_to_canonical(self, located: Path) -> Path:
        """Move *located* out of its per-download dir to the flat download_dir.

        Returns the canonical ``{download_dir}/{name}`` path. If *located* is
        already at the canonical location (e.g. a legacy in-place write or a
        test fixture), it is returned unchanged.

        The canonical path is shared by id, so two concurrent downloads of the
        same id (only possible via two overlapping playlists — single requests
        are serialised by the per-media lock) both target it. That is benign:
        the move is an atomic ``os.replace`` of a *complete* file, so a partial
        or corrupt file never lands here (the H2 bug), and same-id means the two
        files are byte-identical anyway. The per-download *write* isolation that
        H2 fixes happens earlier, in the dl_dir.
        """
        canonical = self._download_dir / located.name
        if located == canonical:
            return canonical
        # dl_dir is a subdirectory of download_dir, so this is a same-filesystem
        # rename — atomic and cheap.
        os.replace(located, canonical)
        return canonical

    # ------------------------------------------------------------------
    # Progress hook bridge: sync (yt-dlp) → async (caller)
    # ------------------------------------------------------------------

    @staticmethod
    def _make_sync_progress_hook(
        callback: ProgressCallback | None,
        loop: asyncio.AbstractEventLoop,
    ) -> Callable[[dict[str, Any]], None]:
        """Return a sync hook that dispatches to *callback* on *loop*."""

        def hook(d: dict[str, Any]) -> None:
            if callback is None:
                return

            downloaded = d.get("downloaded_bytes")
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            percentage: float | None = None
            if downloaded is not None and total:
                percentage = downloaded / total * 100.0

            progress = DownloadProgress(
                status=d.get("status", "unknown"),
                percentage=percentage,
                speed_bps=d.get("speed"),
                eta_seconds=d.get("eta"),
                filename=d.get("filename"),
            )
            asyncio.run_coroutine_threadsafe(callback(progress), loop)

        return hook

    # ------------------------------------------------------------------
    # Cleanup helpers
    # ------------------------------------------------------------------

    def _cleanup_partials(self, yt_id: str | None) -> None:
        """Remove any partial files for *yt_id* from the flat download_dir."""
        if not yt_id:
            return
        for path in self._download_dir.glob(f"{yt_id}.*"):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    @staticmethod
    def _cleanup_download_dir(dl_dir: Path) -> None:
        """Remove a per-download isolation dir and anything left inside it."""
        shutil.rmtree(dl_dir, ignore_errors=True)
