"""yt-dlp audio downloader wrapper.

All yt-dlp operations run in asyncio.to_thread because yt-dlp is synchronous.
Progress hooks are bridged from yt-dlp's sync callback to an async callback via
asyncio.run_coroutine_threadsafe.

Security notes:
- track_id (cache key) is validated with is_cache_key before use.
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
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from urllib.parse import urlparse as _urlparse

import yt_dlp

from src import telemetry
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
    parse_platform_url,
    youtube_watch_url,
)
from src.utils.keyed_lock import KeyedLock
from src.utils.media_files import AUDIO_EXTENSIONS, is_cache_key

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public data models
# ---------------------------------------------------------------------------

# Audio file discovery. The cache's audio extensions are tried by exact name
# first. The glob fallback then accepts any remaining file EXCEPT a known
# sidecar, so an unusual audio container yt-dlp may emit (a SoundCloud original
# in .wav or .aiff, say) is still sent. The cache refuses to store such a file,
# since no lookup would find it again, and the track goes out uncached.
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
    left elsewhere in the text is dropped, and the username and password on
    their own, raw or percent-decoded, become ``<redacted>``: many proxy
    services put the API key in the username.

    One pass, longest secret first, so a replacement is never rescanned: a
    password that happens to be "proxy" cannot rewrite ``<proxy>``.
    """

    def __init__(self, proxy_url: str | None) -> None:
        self._table: dict[str, str] = {}
        if proxy_url:
            self._table[proxy_url] = "<proxy>"
            self._add_credentials(proxy_url)
        secrets = sorted(self._table, key=len, reverse=True)
        self._pattern = (
            re.compile("|".join(map(re.escape, secrets))) if secrets else None
        )

    def _add_credentials(self, proxy_url: str) -> None:
        try:
            netloc = _urlparse(proxy_url).netloc
        except ValueError:
            return
        userinfo, at, _host = netloc.rpartition("@")
        if not at:
            return
        username, _colon, password = userinfo.partition(":")
        for form in (userinfo, unquote(userinfo)):
            self._table.setdefault(f"{form}@", "")
        for secret in (username, unquote(username), password, unquote(password)):
            if secret:
                self._table.setdefault(secret, "<redacted>")

    def __call__(self, text: str) -> str:
        if self._pattern is None:
            return text
        return self._pattern.sub(lambda match: self._table[match.group(0)], text)


class _YtdlpLog:
    """yt-dlp's ``logger`` option: its error lines, redacted, at debug level.

    Without a logger, yt-dlp prints each ERROR line straight to stderr, which
    is the container log, before raising. That line can quote the proxy URL,
    so it has to pass the same redaction as our error. Once a logger is set
    yt-dlp stops honouring ``quiet`` and ``no_warnings`` and hands it
    everything; this drops what those options dropped, warnings included
    unless *show_warnings* asks for them (the smoke test does: they explain a
    degraded extraction).
    """

    def __init__(self, redact: _ProxyRedactor, *, show_warnings: bool = False) -> None:
        self._redact = redact
        self._show_warnings = show_warnings

    def debug(self, msg: str) -> None:
        """Progress and status lines, which ``quiet`` silenced."""

    def info(self, msg: str) -> None:
        """Not called by yt-dlp today; silenced like ``debug`` if it ever is."""

    def warning(self, msg: str) -> None:
        """Warnings, which ``no_warnings`` silenced, unless they were asked for."""
        if self._show_warnings:
            logger.warning("yt-dlp: %s", self._redact(msg))

    def error(self, msg: str) -> None:
        # The same text arrives in the error yt-dlp raises right after, which
        # the retry loop, the playlist and the handler each log, so this line
        # is only for a debugging session.
        logger.debug("yt-dlp: %s", self._redact(msg))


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
    skip_player_js: bool = False,
    output_dir: Path | None = None,
    progress_hook: Callable[[dict[str, Any]], None] | None = None,
    playlistend: int | None = None,
    show_warnings: bool = False,
) -> dict[str, Any]:
    """Build the options dict for one yt-dlp call.

    The options every call needs are set here once, so a call cannot forget
    one: ``socket_timeout`` is the backstop that lets a timed-out worker thread
    unblock, and ``js_runtimes`` answers YouTube's signature challenge, which
    even metadata-only calls can hit. *proxy_url* is the network route for this
    one call, passed in rather than read from the downloader, so an attempt can
    choose its route. yt-dlp's own error lines go through ``logger``, redacted
    for that route, and so are its warnings when *show_warnings* is set.

    A fresh dict per call: YoutubeDL edits the one it is given.
    """
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": not show_warnings,
        "socket_timeout": socket_timeout,
        "js_runtimes": _js_runtimes(),
        "logger": _YtdlpLog(_ProxyRedactor(proxy_url), show_warnings=show_warnings),
    }
    if proxy_url is not None:
        opts["proxy"] = proxy_url
    if cookies_file is not None:
        opts["cookiefile"] = cookies_file
    if skip_player_js:
        # Take formats only from YouTube clients that need no player JS. That
        # skips downloading the player and solving its challenge in deno,
        # about 3.5 s of CPU per track, and on 2026-12-06 still gave the same
        # m4a format 140 for every track tried. When it stops working the
        # caller retries without it.
        opts["extractor_args"] = {"youtube": {"player_skip": ["js"]}}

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
        if skip_player_js:
            # Without an m4a here the request fails as "format not available"
            # and the caller falls back, rather than sending another codec.
            opts["format"] = _NO_JS_FORMAT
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


def _track_key(cache_key: str | None, ydl_id: str) -> str:
    """The id a fetched track is stored and reported under.

    The URL's cache key when it names one, so a track is stored under the
    key the bot looks it up by; otherwise yt-dlp's own id. For YouTube the
    two are the same id.
    """
    return cache_key or ydl_id


def _inflight_key(parsed_url: ParsedURL) -> str:
    """What two requests for the same thing share while one is in flight.

    The cache key, or the canonical URL for what has none (a playlist, a
    short link), so those still deduplicate on the exact URL.
    """
    return parsed_url.cache_key or parsed_url.canonical_url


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


# The full route's first choice, without its any-format fallback: a track
# with no m4a here goes to the full route rather than to another codec.
_NO_JS_FORMAT = "bestaudio[ext=m4a]"
# Below this the full route is asked instead; format 140 is ~129 kbps.
_NO_JS_MIN_ABR = 100

# How long the no-JS route is left alone after it failed where the full route
# then worked: long enough that a playlist does not try it on every track,
# short enough that a YouTube hiccup does not cost the speed-up for the day.
_NO_JS_PAUSE_SECONDS = 3600.0


@dataclass
class _Route:
    """Whether a download still tries without YouTube's player JS."""

    skip_player_js: bool


def _is_youtube(url: str) -> bool:
    host = (_urlparse(url).hostname or "").lower()
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def _player_js_could_help(exc: DownloadError) -> bool:
    """Whether a failure without the player JS is worth a try with it.

    Not a geo block (the IP decides that), a file too large, or a timeout,
    which would only double the wait.
    """
    if isinstance(exc, FileTooLargeError) or isinstance(exc.__cause__, TimeoutError):
        return False
    if "timed out" in str(exc).lower():  # yt-dlp's own socket timeout
        return False
    return exc.kind is not FailureKind.GEO_BLOCKED


def _retry_with_player_js_now(exc: DownloadError, *, last_chance: bool) -> bool:
    """Whether to retry with the player JS at once rather than after a backoff.

    At once for errors about formats and extraction, and "unavailable", which
    a client can report for an age-gated video that the full route with
    cookies can fetch. A transient failure (403, 429) waits for the usual
    backoff, unless there is no retry left to wait for: then now or never.
    """
    if not _player_js_could_help(exc):
        return False
    return last_chance or exc.kind is not FailureKind.TRANSIENT


def _check_no_js_quality(info: dict[str, Any]) -> None:
    """Refuse a no-JS pick below what the full route would choose.

    The format string matches the full route's first choice, so the language
    and codec preference are the same; this catches the no-JS clients
    offering only a low-bitrate m4a, which would otherwise be sent silently.
    """
    abr = info.get("abr")
    if isinstance(abr, int | float) and abr < _NO_JS_MIN_ABR:
        raise DownloadError(
            f"Without the player JS only a {abr:.0f} kbps track was offered",
            kind=FailureKind.PERMANENT,
        )


class _PhaseClock:
    """Where one yt-dlp download attempt spent its time.

    yt-dlp reports progress only for the media transfer itself. Everything
    before the first progress event is extraction (the watch page, the player
    script, the JS challenge); everything after the "finished" event is
    post-processing (ffmpeg, the cover art). Reported to the current request's
    telemetry as ``extract``, ``fetch`` and ``postprocess``.

    The hook writes from yt-dlp's worker thread; :meth:`report` reads after
    that thread has finished, or on a timeout, when a late write is harmless.
    """

    def __init__(self) -> None:
        self.start = time.monotonic()
        self.first_progress: float | None = None
        self.finished: float | None = None
        self.fetched_bytes = 0

    def saw(self, d: dict[str, Any]) -> None:
        now = time.monotonic()
        if d.get("status") == "downloading" and self.first_progress is None:
            self.first_progress = now
        if d.get("status") == "finished":
            self.finished = now
            size = d.get("total_bytes") or d.get("downloaded_bytes")
            if isinstance(size, int):
                self.fetched_bytes += size

    def report(self) -> None:
        end = time.monotonic()
        # On a timeout the worker thread may still write after this read;
        # never let a late "finished" turn into negative time.
        finished = self.finished
        if finished is not None and finished > end:
            finished = None
        if self.first_progress is None:
            if finished is None:
                # Never got to the transfer: all of it was extraction.
                telemetry.record("extract", end - self.start)
                return
            # Some downloaders (ffmpeg's) report only "finished": extraction
            # and transfer cannot be told apart.
            telemetry.record("extract_fetch", finished - self.start)
        else:
            telemetry.record("extract", self.first_progress - self.start)
            fetch_end = finished if finished is not None else end
            telemetry.record("fetch", max(0.0, fetch_end - self.first_progress))
        if finished is not None:
            telemetry.record("postprocess", end - finished)
        if self.fetched_bytes:
            telemetry.add("fetched_bytes", self.fetched_bytes)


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
        skip_player_js: bool = True,
    ) -> None:
        self._download_dir = download_dir
        # Try YouTube without its player JS first; see _ydl_options.
        self._skip_player_js = skip_player_js
        self._no_js_paused_until = 0.0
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
        async with self._inflight.hold(_inflight_key(parsed_url)), self._semaphore:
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
        async with self._inflight.hold(_inflight_key(parsed_url)), self._semaphore:
            route = self._route_for(parsed_url.canonical_url)
            try:
                info = await self._fetch_info(parsed_url, route.skip_player_js)
            except DownloadError as exc:
                # No retry loop here: a 403 gets its one chance now too.
                if not (route.skip_player_js and _player_js_could_help(exc)):
                    raise
                logger.warning(
                    "Metadata without the player JS failed, retrying with it: %s", exc
                )
                telemetry.note("player_js_fallback", True)
                info = await self._fetch_info(parsed_url, skip_player_js=False)
                self._pause_no_js_route()

        ydl_id = info.get("id", "")
        if not is_cache_key(ydl_id):
            raise DownloadError(f"yt-dlp returned unexpected video id: {ydl_id!r}")

        result_id = _track_key(parsed_url.cache_key, ydl_id)
        title = info.get("title") or result_id

        raw_duration = info.get("duration")
        duration = int(raw_duration) if isinstance(raw_duration, (int, float)) else None

        return TrackMetadata(
            video_id=result_id,
            title=title,
            chapters=_parse_chapters(info),
            duration_seconds=duration,
        )

    async def _fetch_info(
        self, parsed_url: ParsedURL, skip_player_js: bool
    ) -> dict[str, Any]:
        opts = _ydl_options(
            _Purpose.METADATA,
            proxy_url=self._proxy_url,
            cookies_file=self._cookies_file,
            socket_timeout=self._download_timeout,
            skip_player_js=skip_player_js,
        )
        try:
            return await asyncio.wait_for(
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

    def _route_for(self, url: str) -> _Route:
        return _Route(
            skip_player_js=self._skip_player_js
            and _is_youtube(url)
            and time.monotonic() >= self._no_js_paused_until
        )

    def _pause_no_js_route(self) -> None:
        self._no_js_paused_until = time.monotonic() + _NO_JS_PAUSE_SECONDS
        logger.warning(
            "YouTube without the player JS failed where the full route worked; "
            "using the full route for the next %.0f min",
            _NO_JS_PAUSE_SECONDS / 60,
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
        result = await self._download_one(
            url=parsed_url.canonical_url,
            cache_key=parsed_url.cache_key,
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
        cache_key: str | None,
        progress_callback: ProgressCallback | None,
        loop: asyncio.AbstractEventLoop,
        *,
        delays: tuple[float, ...],
        on_retries_spent: Callable[[], None] | None = None,
    ) -> DownloadResult:
        """Run yt-dlp for a single URL and return a DownloadResult.

        cache_key — the URL's cache key, which the result is reported under
                    (see :func:`_track_key`). None means yt-dlp's own id.
        delays, on_retries_spent — see :meth:`_extract_with_retry`.

        Writes into a private per-download directory so a lingering timed-out
        yt-dlp thread can never clobber a concurrent request for the same id.
        """
        info, dl_dir = await self._extract_with_retry(
            url=url,
            cache_key=cache_key,
            progress_callback=progress_callback,
            loop=loop,
            delays=delays,
            on_retries_spent=on_retries_spent,
        )

        try:
            return self._build_result(info, dl_dir, cache_key=cache_key)
        finally:
            # The kept audio file has been moved to the canonical location by
            # _build_result; whatever remains here (sidecars, or an oversized
            # rejected file) is safe to drop with the per-download dir.
            self._cleanup_download_dir(dl_dir)

    async def _extract_with_retry(
        self,
        url: str,
        cache_key: str | None,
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

        *cache_key* names the flat-path partials to sweep on failure. Only a
        YouTube key is also yt-dlp's file name; a SoundCloud key matches no
        file, as yt-dlp names those by a numeric id it reveals only later.

        Timeouts are not retried: the caller already waited the full
        ``download_timeout``, and a second wait would double that budget.
        """
        # The wait after each attempt: one per retry, then None for the last.
        waits: tuple[float | None, ...] = (*delays, None)
        route = self._route_for(url)
        for attempt, delay in enumerate(waits, start=1):
            try:
                return await self._attempt_on_route(
                    route,
                    url,
                    cache_key,
                    progress_callback,
                    loop,
                    last_chance=delay is None,
                )
            except DownloadError as exc:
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
                telemetry.add("retries", 1)
                # Already redacted of proxy credentials, like the log line.
                telemetry.note("retry_reason", str(exc)[:200])
                with telemetry.timed("retry_wait"):
                    await self._retry.sleep(delay)

        # Unreachable: the final attempt either returns or re-raises above.
        raise DownloadError("Download failed after all attempts")

    async def _attempt_on_route(
        self,
        route: _Route,
        url: str,
        cache_key: str | None,
        progress_callback: ProgressCallback | None,
        loop: asyncio.AbstractEventLoop,
        *,
        last_chance: bool,
    ) -> tuple[dict[str, Any], Path]:
        """One download attempt, falling back to the player JS route.

        A YouTube download first skips the player JS (see :func:`_ydl_options`).
        If that fails, *route* keeps the player JS for every later attempt of
        this download. A format or extraction failure, or "unavailable", is
        retried with it at once, in this same attempt; if that works, the
        no-JS route is paused for every download for a while. A transient
        failure goes back to the caller's backoff instead, unless this is the
        *last_chance* (the final attempt, or a playlist out of retries).
        """
        skip = route.skip_player_js
        try:
            return await self._attempt(url, cache_key, progress_callback, loop, skip)
        except DownloadError as exc:
            if not skip:
                raise
            route.skip_player_js = False
            if not _retry_with_player_js_now(exc, last_chance=last_chance):
                raise
            telemetry.note("player_js_fallback", True)
            logger.warning(
                "Download without the player JS failed, retrying with it now: %s", exc
            )
            result = await self._attempt(url, cache_key, progress_callback, loop, False)
            self._pause_no_js_route()
            return result

    async def _attempt(
        self,
        url: str,
        cache_key: str | None,
        progress_callback: ProgressCallback | None,
        loop: asyncio.AbstractEventLoop,
        skip_player_js: bool,
    ) -> tuple[dict[str, Any], Path]:
        """Run yt-dlp once in a fresh isolation dir. Cleans up when it fails."""
        # Isolate this attempt in its own subdir, keyed by a uuid token, so
        # the flat ``{id}.{ext}`` output path is never shared with another
        # (possibly lingering) download of the same video id.
        dl_dir = self._download_dir / f".dl-{uuid.uuid4().hex}"
        dl_dir.mkdir(parents=True, exist_ok=True)

        clock = _PhaseClock()
        ydl_opts = _ydl_options(
            _Purpose.DOWNLOAD,
            proxy_url=self._proxy_url,
            cookies_file=self._cookies_file,
            socket_timeout=self._download_timeout,
            skip_player_js=skip_player_js,
            output_dir=dl_dir,
            progress_hook=self._make_sync_progress_hook(progress_callback, loop, clock),
        )

        try:
            info = await asyncio.wait_for(
                _run_blocking(self._run_ydl, ydl_opts, url),
                timeout=self._download_timeout,
            )
        except TimeoutError as exc:
            clock.report()
            # Remove this download's dir; a lingering worker thread that
            # later recreates files in its own orphaned copy is reaped by
            # the periodic stale-tmp job. Flat-path cleanup is
            # defence-in-depth.
            self._cleanup_partials(cache_key)
            self._cleanup_download_dir(dl_dir)
            raise DownloadError(
                f"Download timed out after {self._download_timeout}s"
            ) from exc
        except DownloadError:
            clock.report()
            # Covers VideoUnavailableError too — partials must not linger
            # regardless of how the failure was classified.
            self._cleanup_partials(cache_key)
            self._cleanup_download_dir(dl_dir)
            raise
        except BaseException:
            # Cancelled, or something yt-dlp's errors do not cover: still
            # count the time this attempt spent.
            clock.report()
            raise
        clock.report()
        if skip_player_js:
            try:
                _check_no_js_quality(info)
            except DownloadError:
                # Only this attempt's own dir: the flat <id>.* sweep could
                # reach a file another request has just finished.
                self._cleanup_download_dir(dl_dir)
                raise
        # So a drift in what the route picks shows in the stats.
        telemetry.note("format", info.get("format_id"))
        telemetry.note("abr", info.get("abr"))
        telemetry.note("player_js", "skipped" if skip_player_js else "used")
        return info, dl_dir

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
                # mistaken for a YouTube video ID (it is a valid cache key) and
                # turned into a youtube.com/watch URL. Always download by URL.
                entry_ref = entry.get("url") or entry.get("webpage_url") or ""
                if not entry_ref.startswith(("http://", "https://")):
                    continue
            else:
                entry_ref = entry.get("id") or entry.get("url", "")
                if not entry_ref or not is_cache_key(entry_ref):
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

            if track_ref.startswith(("http://", "https://")):
                track_url = track_ref
            else:
                track_url = youtube_watch_url(track_ref)
            # Keyed exactly like the same track sent on its own, so the two
            # share one cache entry. A URL the parser rejects has no key, and
            # its result falls back to yt-dlp's id.
            track = parse_platform_url(platform, track_url)

            try:
                result = await self._download_one(
                    url=track_url,
                    cache_key=track.cache_key if track is not None else None,
                    progress_callback=progress_callback,
                    loop=loop,
                    delays=retries.delays(),
                    on_retries_spent=retries.track_spent_its_retries,
                )
            except FileTooLargeError as exc:
                logger.warning("Skipping playlist track %s: %s", track_ref, exc)
                continue
            except DownloadError as exc:
                # yt-dlp's own error line is debug-only now, so say why here.
                logger.warning("Skipping failed playlist track %s: %s", track_ref, exc)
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
        :mod:`src.downloader.failures`. Our error's message is redacted when
        it is stored, after it is classified, and so is everything chained to
        it: the cause is a redacted copy of yt-dlp's exception and its chain,
        never the exception itself (see :func:`redacted_cause`).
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
            failure = failure_from(str(exc), context=context, redact=redact)
            upstream: BaseException = exc
        except Exception as exc:
            failure = unexpected_failure(
                f"unexpected error: {exc}", context=context, redact=redact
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
        cache_key: str | None = None,
    ) -> DownloadResult:
        """Build a DownloadResult from a yt-dlp info_dict.

        dl_dir   — the per-download isolation directory the audio was written
                   into. The kept file is moved out to the canonical
                   ``{download_dir}/{id}.{ext}`` path so the cache layer and the
                   handler see the same flat location as before.
        cache_key — the URL's cache key, reported as result.video_id (see
                    :func:`_track_key`). yt-dlp's info['id'] still locates the
                    file on disk.
        """
        ydl_id = info.get("id", "")
        # Validate yt-dlp's ID first — it is used for filesystem operations
        if not is_cache_key(ydl_id):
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

        result_id = _track_key(cache_key, ydl_id)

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

        Directories are searched in order; within each, the cache's audio
        extensions are tried by exact name first, then a glob fallback accepts
        any remaining file that is not a known sidecar (``.jpg`` thumbnail,
        ``.info.json``, ``.part``) — these must never be mistaken for the audio.
        """
        for directory in search_dirs:
            for ext in AUDIO_EXTENSIONS:
                candidate = directory / f"{ydl_id}{ext}"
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
        clock: _PhaseClock | None = None,
    ) -> Callable[[dict[str, Any]], None]:
        """Return a sync hook that dispatches to *callback* on *loop*.

        *clock*, when given, is told about every event first, callback or not.
        """

        def hook(d: dict[str, Any]) -> None:
            if clock is not None:
                clock.saw(d)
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

    def _cleanup_partials(self, track_id: str | None) -> None:
        """Remove any partial files for *track_id* from the flat download_dir."""
        if not track_id:
            return
        for path in self._download_dir.glob(f"{track_id}.*"):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    @staticmethod
    def _cleanup_download_dir(dl_dir: Path) -> None:
        """Remove a per-download isolation dir and anything left inside it."""
        shutil.rmtree(dl_dir, ignore_errors=True)
