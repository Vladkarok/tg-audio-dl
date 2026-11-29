import asyncio
import contextlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Final, TypedDict
from urllib.parse import urlsplit

from pydantic import ValidationError
from telegram import Bot, BotCommand, BotCommandScopeChat
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
)

from src.bot.captions import CHAPTER_PAGE_CALLBACK_PATTERN
from src.bot.filters import MediaURLFilter
from src.bot.handlers import (
    handle_chapter_page_callback,
    handle_chapters,
    handle_help,
    handle_redownload,
    handle_refresh,
    handle_start,
    handle_timestamps,
    handle_url,
)
from src.cache import CompositeCache, create_cache
from src.cache.disk import cleanup_stale_tmp
from src.config import Settings, describe_validation_error, get_settings
from src.downloader.client import AudioDownloader

# Heartbeat file the Docker healthcheck reads. Lives on the container's /tmp
# tmpfs (writable under the read-only rootfs). Its mtime is the signal, here and
# in the bot service healthcheck in docker-compose.yml, which names the same
# path (tests/test_compose.py holds the two together).
HEARTBEAT_PATH = Path("/tmp/bot_heartbeat")  # noqa: S108 — container tmpfs, by design


async def _error_handler(_update: object, context: CallbackContext) -> None:  # type: ignore[type-arg]
    """Log otherwise-unhandled errors raised while processing updates."""
    logging.getLogger(__name__).error(
        "Unhandled error while processing update", exc_info=context.error
    )


def _record_heartbeat() -> bool:
    """Refresh the heartbeat file. Returns False when the write failed.

    The mtime is what counts. The timestamp written into the file is only for
    a person reading it; nothing parses it, so a truncated write cannot make
    a live bot look dead.

    A failure here must not escape: it would kill the refresher task, the
    heartbeat would go stale, and the watchdog would restart the process every
    cycle with nothing in the log naming the cause. /tmp is a small tmpfs, so
    a full filesystem is the realistic way this happens.
    """
    try:
        HEARTBEAT_PATH.write_text(str(time.time()))
    except OSError as exc:
        logging.getLogger(__name__).error("Could not write the heartbeat: %s", exc)
        return False
    return True


def _heartbeat_age(now: float | None = None) -> float | None:
    """Seconds since the heartbeat was last refreshed, or None if absent."""
    try:
        mtime = HEARTBEAT_PATH.stat().st_mtime
    except OSError:
        return None
    return (time.time() if now is None else now) - mtime


def _trigger_restart() -> None:  # pragma: no cover - terminates the process
    """Force a non-zero exit so Docker's restart policy recovers the bot."""
    os._exit(1)


async def _heartbeat_probe(bot: Bot, timeout: float) -> bool:
    """Return True if the bot can reach Telegram within *timeout* seconds."""
    try:
        await asyncio.wait_for(bot.get_me(), timeout=timeout)
    except Exception as exc:
        logging.getLogger(__name__).warning("Heartbeat probe failed: %s", exc)
        return False
    return True


async def _heartbeat_loop(bot: Bot, interval: float, probe_timeout: float) -> None:
    """Refresh the heartbeat each time the bot can still reach Telegram. Runs
    on the event loop; the off-loop watchdog thread handles termination, so a
    failed probe simply stops the refresh and lets the heartbeat go stale."""
    while True:
        if await _heartbeat_probe(bot, probe_timeout):
            _record_heartbeat()
        await asyncio.sleep(interval)


def _log_heartbeat_exit(task: asyncio.Task[None]) -> None:
    """Say so if the refresher ever stops; it is supposed to run forever.

    bot_data keeps a strong reference to the task, so without this an
    exception in it is never retrieved and asyncio stays silent too.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logging.getLogger(__name__).critical(
            "Heartbeat refresher died; the watchdog will restart the bot",
            exc_info=exc,
        )


def _watchdog_thread(  # pragma: no cover - loops until it kills the process
    max_stale: float, check_interval: float
) -> None:
    """Force a restart when the heartbeat goes stale. Runs in a plain thread,
    off the event loop, so it still fires even if the loop is fully wedged —
    Docker Compose does not restart merely-unhealthy containers, so an
    in-process terminator is required to actually recover the service."""
    while True:
        time.sleep(check_interval)
        age = _heartbeat_age()
        if age is not None and age > max_stale:
            logging.getLogger(__name__).critical(
                "Heartbeat stale for %.0fs (> %.0fs) — forcing restart",
                age,
                max_stale,
            )
            _trigger_restart()


def _start_heartbeat(
    application: Application[Any, Any, Any, Any, Any, Any], settings: Settings
) -> None:
    """Record an initial heartbeat, launch the async refresher, and start the
    off-loop watchdog thread that terminates the process if it goes stale."""
    _record_heartbeat()
    task = asyncio.create_task(
        _heartbeat_loop(
            application.bot,
            settings.HEARTBEAT_INTERVAL_SECONDS,
            settings.HEARTBEAT_PROBE_TIMEOUT_SECONDS,
        )
    )
    task.add_done_callback(_log_heartbeat_exit)
    application.bot_data["_heartbeat_task"] = task
    # Tolerate up to max_failures missed cycles plus one slow-but-successful
    # probe (≤ probe_timeout) before declaring the heartbeat stale, so a small
    # interval relative to the probe timeout cannot kill a healthy instance.
    max_stale = (
        settings.HEARTBEAT_INTERVAL_SECONDS * settings.HEARTBEAT_MAX_FAILURES
        + settings.HEARTBEAT_PROBE_TIMEOUT_SECONDS
    )
    threading.Thread(
        target=_watchdog_thread,
        args=(max_stale, settings.HEARTBEAT_INTERVAL_SECONDS),
        name="heartbeat-watchdog",
        daemon=True,
    ).start()


def setup_logging(log_level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    # Quiet noisy libraries
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# Slash-command menu published to Telegram at startup. Descriptions show up in
# the client's "/" list, so they are written for someone who has never read the
# help text.
_PUBLIC_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "What this bot does"),
    ("help", "Supported links and commands"),
    ("refresh", "Re-check chapters for a track and resend it"),
    ("redownload", "Drop the cached copy and download again"),
    ("chapters", "Browse a cached track's chapters"),
)

# Only advertised to users who can actually use it — /timestamps refuses
# everyone outside TIMESTAMP_EDITOR_IDS, and offering a command that always
# says no is worse than not listing it.
_EDITOR_COMMANDS: tuple[tuple[str, str], ...] = (
    ("timestamps", "Set chapter timestamps by hand"),
)


class _RequestTimeouts(TypedDict):
    """Per-call timeout overrides, keyed as Bot methods name their kwargs.

    A TypedDict rather than a dict[str, float]: unpacked with ``**``, mypy
    checks each key against the method's parameters, so a typo is an error
    instead of an unexpected keyword at startup.
    """

    read_timeout: float
    write_timeout: float
    connect_timeout: float


# The menu is a nicety and must never hold up polling. Without these, the calls
# inherit TELEGRAM_READ/WRITE_TIMEOUT_SECONDS (300s by default) and an unhealthy
# endpoint keeps the bot offline for minutes at startup.
_COMMAND_TIMEOUTS: Final[_RequestTimeouts] = {
    "read_timeout": 10,
    "write_timeout": 10,
    "connect_timeout": 10,
}


async def _register_commands(
    application: Application[Any, Any, Any, Any, Any, Any],
    settings: Settings,
) -> None:
    """Publish the slash-command menu via setMyCommands.

    Best-effort: a Telegram hiccup here must not stop the bot from starting.
    The menu is bot-level state that survives on Telegram's side, so a failed
    call leaves the previous menu in place rather than an empty one.

    Editor-scoped calls only reach chats the bot can address, which in practice
    means the editor has already started a conversation with it. Telegram
    clients also cache the menu, so a change can take a while to appear.

    Two known gaps, both cosmetic because the handler enforces authorization
    regardless of what the menu says:

    - An editor who has never opened the chat gets "chat not found" here and
      keeps the public menu until the next restart; nothing retries.
    - Removing someone from TIMESTAMP_EDITOR_IDS leaves their chat-scoped menu
      in place on Telegram's side, since calling delete_my_commands for them
      would mean remembering who used to be an editor.
    """
    log = logging.getLogger(__name__)
    public = [BotCommand(name, description) for name, description in _PUBLIC_COMMANDS]

    try:
        await application.bot.set_my_commands(public, **_COMMAND_TIMEOUTS)
    except TelegramError as exc:
        log.warning("Could not publish the command menu: %s", exc)
        return

    editor = public + [
        BotCommand(name, description) for name, description in _EDITOR_COMMANDS
    ]
    for user_id in settings.TIMESTAMP_EDITOR_IDS:
        try:
            # In a private chat the chat id is the user id.
            await application.bot.set_my_commands(
                editor,
                scope=BotCommandScopeChat(chat_id=user_id),
                **_COMMAND_TIMEOUTS,
            )
        except TelegramError as exc:
            log.warning(
                "Could not publish editor commands to chat %s: %s", user_id, exc
            )


_PROXY_DEFAULT_PORTS = {"http": 80, "https": 443, "socks4": 1080, "socks5": 1080}
_PROXY_PROBE_TIMEOUT_SECONDS = 5.0


async def _check_proxy(
    proxy_url: str, timeout: float = _PROXY_PROBE_TIMEOUT_SECONDS
) -> bool:
    """Dial PROXY_URL once, and say so loudly at startup if nothing answers.

    A TCP connect only: it proves something listens at host:port, which is
    what a typo, a dead tunnel or a wrong HOST_DOCKER_INTERNAL breaks. It does
    not prove the proxy works, which is the smoke test's job.

    It warns rather than refusing to start. A proxy lives outside this host
    (a home uplink, a tunnel, a provider) and is often down for a while, then
    back. A bot that exits on it crash-loops for the whole outage, and is
    useless all that time: no resends of cached tracks, no /help, no error
    reply to anyone, and each restart drops the pending updates. Running
    without it, a request fails with a reply, and recovers on its own.

    Only host:port is logged, never the URL, which may carry credentials.
    """
    log = logging.getLogger(__name__)
    try:
        parsed = urlsplit(proxy_url)
        host = parsed.hostname
        port = parsed.port or _PROXY_DEFAULT_PORTS.get(parsed.scheme)
    except ValueError as exc:  # a port that is not a number
        log.warning("PROXY_URL has no usable host and port: %s", exc)
        return False
    if not host or port is None:
        log.warning("PROXY_URL has no usable host and port")
        return False

    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
    except (OSError, TimeoutError) as exc:
        log.warning(
            "Proxy %s:%d is not reachable (%s); downloads through it will fail "
            "until it is",
            host,
            port,
            str(exc) or type(exc).__name__,
        )
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    log.info("Proxy %s:%d is reachable", host, port)
    return True


_COOKIE_JAR_HEADER: Final = "# Netscape HTTP Cookie File\n"


def _keep_cookie_jar_private(path: Path) -> None:
    """Make COOKIES_FILE readable by the bot alone, creating it if missing.

    The jar holds a logged-in session. If it sits in the cache, the cache's
    group is the Bot API server's (see scripts/grant_sidecar_cache_access.sh),
    and a file yt-dlp creates there would be readable by that group. yt-dlp
    rewrites an existing jar in place, so the mode set here sticks. A missing
    jar is created with just the header yt-dlp requires, rather than left for
    yt-dlp to create with the default mode.

    Best-effort: a failure is logged, since the validator already checked
    that yt-dlp can use the path.
    """
    log = logging.getLogger(__name__)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    except OSError:
        log.warning("Could not create COOKIES_FILE %s", path, exc_info=True)
        return
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as jar:
            jar.write(_COOKIE_JAR_HEADER)
        return
    try:
        if path.stat().st_mode & 0o077:
            path.chmod(0o600)
            log.info("COOKIES_FILE %s is now readable by the bot only", path)
    except OSError:
        log.warning("Could not make COOKIES_FILE %s private", path, exc_info=True)


async def post_init(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Called after application is initialized. Wire dependencies into bot_data."""
    settings: Settings = application.bot_data["settings"]

    # Create cache dir
    settings.CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # Wire dependencies
    cache = create_cache(settings)
    application.bot_data["cache"] = cache

    # Validate S3 credentials at startup — fail fast rather than silently
    # degrading on the first cache operation hours later.
    if settings.S3_ENABLED and isinstance(cache, CompositeCache):
        _log = logging.getLogger(__name__)
        try:
            await cache.s3.probe()
            _log.info("S3 bucket access verified: %s", settings.S3_BUCKET)
        except Exception as exc:
            _log.error(
                "S3 access check failed — verify credentials and bucket name: %s", exc
            )
            raise

    if settings.COOKIES_FILE is not None:
        _keep_cookie_jar_private(Path(settings.COOKIES_FILE))

    # Unlike S3, a dead proxy only warns: see _check_proxy for why.
    if settings.PROXY_URL is not None:
        await _check_proxy(settings.PROXY_URL)

    application.bot_data["downloader"] = AudioDownloader(
        download_dir=settings.tmp_dir,
        max_file_size_bytes=settings.max_file_size_bytes,
        proxy_url=settings.PROXY_URL,
        cookies_file=settings.COOKIES_FILE,
        download_timeout=settings.DOWNLOAD_TIMEOUT_SECONDS,
    )
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)

    # Schedule periodic cleanup of stale tmp files.
    # Always include s3_tmp so leftovers are removed even if S3 is later
    # disabled — cleanup_stale_tmp is a no-op when the directory is absent.
    tmp_dirs = [settings.tmp_dir, settings.s3_tmp_dir]
    # Upload hardlinks. Swept only at startup, where nothing can be sending:
    # a send that outlives TMP_MAX_AGE_SECONDS, which a multi-gigabyte track
    # can, would otherwise have its link deleted out from under the Bot API
    # server. delivery removes each link itself when the send ends, so the
    # periodic sweep has nothing to do here anyway.
    upload_links = settings.upload_links_dir
    max_age = settings.TMP_MAX_AGE_SECONDS
    interval = settings.TMP_CLEANUP_INTERVAL_SECONDS

    async def _cleanup_tmp_job(_context: CallbackContext) -> None:  # type: ignore[type-arg]
        total = 0
        for d in tmp_dirs:
            total += await cleanup_stale_tmp(d, max_age)
        if total:
            logging.getLogger(__name__).info(
                "Scheduled cleanup removed %d stale tmp file(s)", total
            )

    # Sweep once at startup: nothing cleaned up after the previous process,
    # and a crash during a download is exactly what leaves a .dl-* dir behind.
    # Links from a crashed send are orphaned by definition here, so they go
    # regardless of age. Best-effort: a cache directory we cannot tidy is no
    # reason to refuse to start, and the scheduled run will try again.
    try:
        await _cleanup_tmp_job(None)  # type: ignore[arg-type]
        await cleanup_stale_tmp(upload_links, max_age_seconds=-1)
    except OSError as exc:
        logging.getLogger(__name__).warning("Startup tmp sweep failed: %s", exc)

    job_queue = application.job_queue
    if job_queue is None:
        # Only possible without the [job-queue] extra. Loud, because the sweep
        # is the only thing that reaps orphaned downloads: without it the cache
        # volume fills up over weeks and downloads start failing on ENOSPC.
        raise RuntimeError(
            "No JobQueue: install python-telegram-bot[job-queue]. "
            "Without it nothing cleans stale tmp files and the disk fills up."
        )
    job_queue.run_repeating(
        _cleanup_tmp_job,
        interval=interval,
        first=interval,
        name="cleanup_stale_tmp",
    )

    # Liveness watchdog — restarts the bot if it can no longer reach Telegram.
    _start_heartbeat(application, settings)

    await _register_commands(application, settings)

    logging.getLogger(__name__).info("Bot initialized and ready")


def build_application(settings: Settings) -> Application[Any, Any, Any, Any, Any, Any]:
    builder = (
        ApplicationBuilder()
        .token(settings.TELEGRAM_BOT_TOKEN)
        .read_timeout(settings.TELEGRAM_READ_TIMEOUT_SECONDS)
        .write_timeout(settings.TELEGRAM_WRITE_TIMEOUT_SECONDS)
        .connect_timeout(settings.TELEGRAM_CONNECT_TIMEOUT_SECONDS)
        # Fail fast when no pooled connection is free instead of blocking
        # forever; the in-flight edit guard keeps the pool from filling up.
        .pool_timeout(settings.POOL_TIMEOUT_SECONDS)
    )

    # Use local Bot API server if configured
    if settings.TELEGRAM_LOCAL_SERVER_URL:
        local_url = settings.TELEGRAM_LOCAL_SERVER_URL
        builder = builder.base_url(f"{local_url}/bot")
        builder = builder.base_file_url(f"{local_url}/file/bot")
        builder = builder.local_mode(True)

    app = builder.post_init(post_init).build()
    app.bot_data["settings"] = settings

    # Register handlers
    app.add_handler(CommandHandler("start", handle_start))
    app.add_handler(CommandHandler("help", handle_help))
    app.add_handler(CommandHandler("redownload", handle_redownload))
    app.add_handler(CommandHandler("refresh", handle_refresh))
    app.add_handler(CommandHandler("chapters", handle_chapters))
    app.add_handler(CommandHandler("timestamps", handle_timestamps))
    app.add_handler(
        CallbackQueryHandler(
            handle_chapter_page_callback, pattern=CHAPTER_PAGE_CALLBACK_PATTERN
        )
    )
    app.add_handler(MessageHandler(MediaURLFilter(), handle_url))

    # Catch-all so pool/network errors are logged, not silently swallowed.
    app.add_error_handler(_error_handler)

    return app


# sysexits.h EX_CONFIG. A distinct code, so `docker inspect` tells a bad .env
# apart from a crash.
EXIT_CONFIG_ERROR = 78


def _load_settings_or_exit() -> Settings:
    """Settings, or one log line naming each bad setting and a config exit.

    Not a traceback: a pydantic traceback repeats on every restart and buries
    the one line that matters. There is deliberately no in-process wait
    before exiting either. Docker's restart policy already backs off,
    doubling from 100 ms up to a minute between attempts, and resets only
    once a container stays up for 10 s; a sleep here would hold every attempt
    past those 10 s and turn that backoff into a steady retry instead.
    """
    try:
        return get_settings()
    except ValidationError as exc:
        setup_logging("INFO")  # LOG_LEVEL is one of the settings that failed
        logging.getLogger(__name__).critical(
            "Configuration error, not starting: %s",
            describe_validation_error(exc),
        )
        raise SystemExit(EXIT_CONFIG_ERROR) from None


def main() -> None:
    settings = _load_settings_or_exit()
    setup_logging(settings.LOG_LEVEL)  # LOG_LEVEL is already UPPER_CASE

    logger = logging.getLogger(__name__)
    logger.info("Starting YouTube Download Bot")

    if not settings.ALLOWED_USER_IDS:
        logger.warning(
            "ALLOWED_USER_IDS is empty — bot will accept requests from ALL "
            "Telegram users. Set ALLOWED_USER_IDS to restrict access."
        )

    app = build_application(settings)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
