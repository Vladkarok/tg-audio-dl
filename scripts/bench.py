"""Benchmark the download-and-send path on the machine the bot runs on.

Runs inside the bot's image, next to the production bot, through the same
local Bot API server and with the same .env, and sends every track to one chat.
``scripts/bench_prod.sh`` starts it; you normally do not run it by hand.

For each URL and run it measures two requests:

- ``fresh``: download with yt-dlp, store in a private cache, upload the file.
  This is the path a new track takes, through the same code the bot runs
  (``send_downloaded_track``).
- ``resend``: send the same track again by the file_id the upload returned.
  Only that send is measured: a request for a cached track also looks up the
  file and reads its tags, and uploads the file when the file_id send fails.
  Here there is no such fallback, so a rejected file_id is ``send_failed``.

Both messages are deleted afterwards, and the private cache directory with
them, so a run leaves nothing behind and the next run downloads afresh.

Prints one JSON document to stdout; logs go to stderr.

    python -m scripts.bench --chat 123 --runs 3 URL [URL ...]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import shutil
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telegram import Bot
from telegram.request import HTTPXRequest

from src import telemetry
from src.bot.captions import build_audio_message
from src.bot.chapters import TrackChapters
from src.bot.delivery import Track, send_downloaded_track, send_track
from src.cache.disk import DiskCache, cleanup_stale_tmp
from src.config import Settings
from src.downloader.client import AudioDownloader, DownloadError
from src.downloader.url_parser import ParsedURL, Platform, extract_media_urls
from src.utils.sanitize import clean_title

logger = logging.getLogger("bench")

# Between requests, so a run of uploads stays well clear of Telegram's flood
# limits, which would show up as noise in the send timings.
_PAUSE_SECONDS = 3.0


class _RecordingBot(Bot):
    """A Bot that remembers what it sent, so the bench can delete it after.

    It is the bench's own Bot, so it sees exactly the bench's messages (the
    audio and any chapter-index follow-ups) and none of the real bot's.
    """

    sent: list[int]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        with self._unfrozen():  # Telegram objects refuse new attributes
            self.sent = []

    async def send_audio(self, *args: Any, **kwargs: Any) -> Any:
        message = await super().send_audio(*args, **kwargs)
        self.sent.append(message.message_id)
        return message

    async def send_message(self, *args: Any, **kwargs: Any) -> Any:
        message = await super().send_message(*args, **kwargs)
        self.sent.append(message.message_id)
        return message


def _bot(settings: Settings) -> _RecordingBot:
    request = HTTPXRequest(
        connect_timeout=settings.TELEGRAM_CONNECT_TIMEOUT_SECONDS,
        read_timeout=settings.TELEGRAM_READ_TIMEOUT_SECONDS,
        write_timeout=settings.TELEGRAM_WRITE_TIMEOUT_SECONDS,
        pool_timeout=settings.POOL_TIMEOUT_SECONDS,
    )
    local = settings.TELEGRAM_LOCAL_SERVER_URL
    if not local:
        sys.exit(
            "TELEGRAM_LOCAL_SERVER_URL is not set: the bench needs the local server"
        )
    bot = _RecordingBot(
        settings.TELEGRAM_BOT_TOKEN,
        base_url=f"{local}/bot",
        base_file_url=f"{local}/file/bot",
        local_mode=True,
        request=request,
    )
    return bot


async def _delete_sent(bot: _RecordingBot, chat_id: int) -> None:
    message_ids = list(bot.sent)
    bot.sent.clear()
    for message_id in message_ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception as exc:  # a leftover message is not worth failing on
            logger.warning("Could not delete message %d: %s", message_id, exc)


def _parse_corpus(urls: list[str]) -> list[ParsedURL]:
    """Single tracks only: a playlist would download many tracks per run.

    Errors name the entry's position, never its text: a private link carries
    its access token.
    """
    parsed: list[ParsedURL] = []
    for number, url in enumerate(urls, start=1):
        found = extract_media_urls(url)
        if len(found) != 1 or found[0].video_id is None:
            sys.exit(f"Corpus entry {number} is not one supported single track")
        parsed.append(found[0])
    return parsed


def _row(
    parsed_url: ParsedURL, run: int, kind: str, measured: dict[str, Any]
) -> dict[str, Any]:
    """One result row, naming the track by its cache key and never by its URL.

    A private SoundCloud link carries its access token in the path or the
    query. yt-dlp quotes the URL in its errors, and ``retry_reason`` is cut to
    a fixed length, so a search for the URL could miss a truncated copy: the
    whole text is dropped for SoundCloud.
    """
    row = {"video_id": parsed_url.video_id, "run": run, "kind": kind, **measured}
    if parsed_url.platform is Platform.SOUNDCLOUD and "retry_reason" in row:
        row["retry_reason"] = "redacted"
    return row


def _bench_root(settings: Settings) -> Path:
    return settings.CACHE_DIR / ".bench"


async def _one_case(
    bot: _RecordingBot,
    settings: Settings,
    chat_id: int,
    parsed_url: ParsedURL,
    run: int,
) -> list[dict[str, Any]]:
    work = _bench_root(settings) / uuid.uuid4().hex
    work.mkdir(parents=True)
    if settings.COOKIES_FILE is not None:
        # yt-dlp rewrites its cookie jar on exit; never let it rewrite the
        # one the live bot is reading.
        copy = work / "cookies.txt"
        shutil.copyfile(settings.COOKIES_FILE, copy)
        copy.chmod(0o600)
        settings = settings.model_copy(update={"COOKIES_FILE": str(copy)})
    cache = DiskCache(work, max_size_bytes=settings.max_file_size_bytes * 4)
    downloader = AudioDownloader(
        download_dir=work / "tmp",
        max_file_size_bytes=settings.max_file_size_bytes,
        proxy_url=settings.PROXY_URL,
        cookies_file=settings.COOKIES_FILE,
        download_timeout=settings.DOWNLOAD_TIMEOUT_SECONDS,
        skip_player_js=settings.YOUTUBE_SKIP_PLAYER_JS,
    )
    (work / "tmp").mkdir()
    rows: list[dict[str, Any]] = []
    try:
        # --- fresh: download, store, upload ----------------------------
        fresh = telemetry.RequestEvent(command="bench")
        token = telemetry._current.set(fresh)
        try:
            with telemetry.timed("download"):
                results = await downloader.download(parsed_url)
            result = results[0]
            fresh.note("downloaded_bytes", result.file_size_bytes)
            fresh.note("audio_s", result.duration_seconds)
            fresh.note("chapters", len(result.chapters or ()))
            sent = await send_downloaded_track(
                bot,
                cache,
                chat_id=chat_id,
                result=result,
                paginate=settings.CHAPTER_PAGES_ENABLED,
            )
            fresh.note("outcome", "ok" if sent else "send_failed")
        except DownloadError as exc:
            fresh.note("outcome", f"download_error:{exc.kind.value}")
            result = None
        except Exception as exc:
            logger.exception("fresh request failed")
            fresh.note("outcome", f"exception:{type(exc).__name__}")
            result = None
        finally:
            telemetry._current.reset(token)
        rows.append(_row(parsed_url, run, "fresh", fresh.finish()))

        # The upload stored a file_id: time the path a cached track takes.
        if result is not None and not await cache.get_file_id(result.video_id):
            rows.append(_row(parsed_url, run, "resend", {"outcome": "no_file_id"}))
        elif result is not None:
            await asyncio.sleep(_PAUSE_SECONDS)
            resend = telemetry.RequestEvent(command="bench")
            token = telemetry._current.set(resend)
            try:
                # As the bot builds a cached track's message.
                view = await TrackChapters(cache).lookup(result.video_id)
                title = clean_title(result.title) or result.video_id
                message = build_audio_message(
                    title,
                    view.chapters,
                    result.video_id,
                    paginate=settings.CHAPTER_PAGES_ENABLED and view.pageable,
                )
                msg = await send_track(
                    bot,
                    cache,
                    chat_id=chat_id,
                    track=Track(
                        result.video_id,
                        title=title,
                        path=None,
                        path_looked_up=True,
                    ),
                    message=message,
                    progress=None,
                )
                resend.note("outcome", "ok" if msg else "send_failed")
            except Exception as exc:
                logger.exception("resend failed")
                resend.note("outcome", f"exception:{type(exc).__name__}")
            finally:
                telemetry._current.reset(token)
            rows.append(_row(parsed_url, run, "resend", resend.finish()))
    finally:
        await _delete_sent(bot, chat_id)
        shutil.rmtree(work, ignore_errors=True)
    return rows


async def _main(args: argparse.Namespace) -> dict[str, Any]:
    # Startup errors are reported by type only: pydantic quotes a bad
    # PROXY_URL with its credentials, and a rejected token appears in
    # python-telegram-bot's errors.
    try:
        settings = Settings()  # type: ignore[call-arg]  # from the environment
    except Exception as exc:
        sys.exit(f"Could not load settings: {type(exc).__name__}")
    corpus = _parse_corpus(args.urls)
    # Runs killed before their own cleanup (OOM, a stopped container) leave
    # their directory behind; nothing else sweeps .bench.
    await cleanup_stale_tmp(_bench_root(settings), max_age_seconds=6 * 3600)
    bot = _bot(settings)
    started = datetime.now(UTC).isoformat(timespec="seconds")
    rows: list[dict[str, Any]] = []
    try:
        await bot.initialize()
    except Exception as exc:
        sys.exit(f"Could not reach the Bot API: {type(exc).__name__}")
    async with bot:
        for run in range(1, args.runs + 1):
            for parsed_url in corpus:
                logger.info("run %d/%d: %s", run, args.runs, parsed_url.video_id)
                t0 = time.monotonic()
                rows.extend(await _one_case(bot, settings, args.chat, parsed_url, run))
                logger.info("  done in %.1fs", time.monotonic() - t0)
                await asyncio.sleep(_PAUSE_SECONDS)
    return {
        "kind": "bench",
        "label": args.label,
        "git_sha": os.environ.get("BENCH_GIT_SHA"),
        "started": started,
        "host": platform.node(),
        "ytdlp": telemetry.ytdlp_version(),
        "proxy": settings.PROXY_URL is not None,
        "runs": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--chat", type=int, required=True, help="chat to send to")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--label", default="")
    parser.add_argument("urls", nargs="+")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    for noisy in ("httpx", "telegram", "src.telemetry"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    result = asyncio.run(_main(args))
    json.dump(result, sys.stdout, indent=1)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
