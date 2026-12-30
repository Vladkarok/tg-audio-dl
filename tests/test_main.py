"""Tests for src/main.py — written first (TDD RED phase)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import BadRequest, NetworkError, TimedOut

from src.config import Settings
from src.main import (
    _error_handler,
    _heartbeat_age,
    _heartbeat_loop,
    _heartbeat_probe,
    _record_heartbeat,
    _register_commands,
    _start_heartbeat,
    build_application,
    post_init,
    setup_logging,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fake_cache() -> MagicMock:
    """A cache whose startup probe passes, as a disk-only cache's does."""
    cache = MagicMock()
    cache.probe = AsyncMock()
    return cache


def make_settings(
    token: str = "123456:ABC-DEF",
    local_server_url: str | None = None,
    cache_dir: Path = Path("/tmp/test_cache"),
    max_file_size_mb: int = 100,
    log_level: str = "INFO",
    **overrides: object,
) -> Settings:
    """A real Settings, not a mock: the code under test reads derived
    properties, and a MagicMock would answer any of them with another mock."""
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        TELEGRAM_BOT_TOKEN=token,
        TELEGRAM_LOCAL_SERVER_URL=local_server_url,
        CACHE_DIR=cache_dir,
        MAX_FILE_SIZE_MB=max_file_size_mb,
        LOG_LEVEL=log_level,
        **overrides,
    )


# ---------------------------------------------------------------------------
# setup_logging
# ---------------------------------------------------------------------------


def test_setup_logging_sets_level(caplog):
    """setup_logging must set the root logger to the requested level."""
    with patch("logging.basicConfig") as mock_basic_cfg:
        setup_logging("DEBUG")
        mock_basic_cfg.assert_called_once()
        call_kwargs = mock_basic_cfg.call_args[1]
        assert call_kwargs["level"] == logging.DEBUG


def test_setup_logging_quiets_httpx():
    """setup_logging must raise httpx logger to WARNING."""
    with patch("logging.basicConfig"):
        setup_logging("INFO")
    assert logging.getLogger("httpx").level == logging.WARNING


def test_setup_logging_quiets_telegram():
    """setup_logging must raise telegram logger to WARNING."""
    with patch("logging.basicConfig"):
        setup_logging("INFO")
    assert logging.getLogger("telegram").level == logging.WARNING


# ---------------------------------------------------------------------------
# build_application — handler registration
# ---------------------------------------------------------------------------


def test_build_application_registers_handlers():
    """build_application must register /start, /help, and URL message handlers."""
    from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler

    settings = make_settings()

    with patch("src.main.ApplicationBuilder") as mock_builder_cls:
        # Build a realistic chain: ApplicationBuilder().token(...).post_init(...).build()
        mock_chain = MagicMock()
        mock_builder_cls.return_value = mock_chain
        mock_chain.token.return_value = mock_chain
        mock_chain.read_timeout.return_value = mock_chain
        mock_chain.write_timeout.return_value = mock_chain
        mock_chain.connect_timeout.return_value = mock_chain
        mock_chain.pool_timeout.return_value = mock_chain
        mock_chain.post_init.return_value = mock_chain
        mock_chain.local_mode.return_value = mock_chain
        mock_chain.base_url.return_value = mock_chain
        mock_chain.base_file_url.return_value = mock_chain

        mock_app = MagicMock()
        mock_app.bot_data = {}
        mock_chain.build.return_value = mock_app

        build_application(settings)

    # Verify handlers were added
    assert mock_app.add_handler.call_count == 8
    # A catch-all error handler must be registered (so pool/network errors are
    # logged instead of "No error handlers are registered").
    mock_app.add_error_handler.assert_called_once()

    added_handlers = [call.args[0] for call in mock_app.add_handler.call_args_list]

    command_handlers = [h for h in added_handlers if isinstance(h, CommandHandler)]
    callback_handlers = [
        h for h in added_handlers if isinstance(h, CallbackQueryHandler)
    ]
    message_handlers = [h for h in added_handlers if isinstance(h, MessageHandler)]

    assert len(command_handlers) == 6, (
        "Expected exactly 6 CommandHandlers "
        "(/start, /help, /redownload, /refresh, /chapters, /timestamps)"
    )
    assert len(callback_handlers) == 1, "Expected chapter-page CallbackQueryHandler"
    assert len(message_handlers) == 1, "Expected exactly 1 MessageHandler (URL filter)"

    command_names = {name for h in command_handlers for name in h.commands}
    assert "start" in command_names
    assert "help" in command_names
    assert "redownload" in command_names
    assert "refresh" in command_names
    assert "chapters" in command_names
    assert "timestamps" in command_names


def test_build_application_stores_settings_in_bot_data():
    """build_application must store settings in app.bot_data['settings']."""
    settings = make_settings()

    with patch("src.main.ApplicationBuilder") as mock_builder_cls:
        mock_chain = MagicMock()
        mock_builder_cls.return_value = mock_chain
        mock_chain.token.return_value = mock_chain
        mock_chain.read_timeout.return_value = mock_chain
        mock_chain.write_timeout.return_value = mock_chain
        mock_chain.connect_timeout.return_value = mock_chain
        mock_chain.pool_timeout.return_value = mock_chain
        mock_chain.post_init.return_value = mock_chain

        mock_app = MagicMock()
        mock_app.bot_data = {}
        mock_chain.build.return_value = mock_app

        build_application(settings)

    assert mock_app.bot_data["settings"] is settings


# ---------------------------------------------------------------------------
# build_application — local server configuration
# ---------------------------------------------------------------------------


def test_build_application_uses_local_server_when_configured():
    """When TELEGRAM_LOCAL_SERVER_URL is set, base_url and local_mode are applied."""
    settings = make_settings(local_server_url="http://localhost:8081")

    with patch("src.main.ApplicationBuilder") as mock_builder_cls:
        mock_chain = MagicMock()
        mock_builder_cls.return_value = mock_chain
        mock_chain.token.return_value = mock_chain
        mock_chain.read_timeout.return_value = mock_chain
        mock_chain.write_timeout.return_value = mock_chain
        mock_chain.connect_timeout.return_value = mock_chain
        mock_chain.pool_timeout.return_value = mock_chain
        mock_chain.base_url.return_value = mock_chain
        mock_chain.base_file_url.return_value = mock_chain
        mock_chain.local_mode.return_value = mock_chain
        mock_chain.post_init.return_value = mock_chain

        mock_app = MagicMock()
        mock_app.bot_data = {}
        mock_chain.build.return_value = mock_app

        build_application(settings)

    mock_chain.base_url.assert_called_once_with("http://localhost:8081/bot")
    mock_chain.base_file_url.assert_called_once_with("http://localhost:8081/file/bot")
    mock_chain.local_mode.assert_called_once_with(True)


def test_build_application_no_local_server_by_default():
    """When TELEGRAM_LOCAL_SERVER_URL is None, local_mode is never called."""
    settings = make_settings(local_server_url=None)

    with patch("src.main.ApplicationBuilder") as mock_builder_cls:
        mock_chain = MagicMock()
        mock_builder_cls.return_value = mock_chain
        mock_chain.token.return_value = mock_chain
        mock_chain.read_timeout.return_value = mock_chain
        mock_chain.write_timeout.return_value = mock_chain
        mock_chain.connect_timeout.return_value = mock_chain
        mock_chain.pool_timeout.return_value = mock_chain
        mock_chain.post_init.return_value = mock_chain

        mock_app = MagicMock()
        mock_app.bot_data = {}
        mock_chain.build.return_value = mock_app

        build_application(settings)

    mock_chain.local_mode.assert_not_called()
    mock_chain.base_url.assert_not_called()


# ---------------------------------------------------------------------------
# post_init — dependency wiring
# ---------------------------------------------------------------------------


async def test_post_init_creates_cache_dir(tmp_path):
    """post_init must create settings.cache_dir and the tmp subdirectory."""
    cache_dir = tmp_path / "cache"
    settings = make_settings(cache_dir=cache_dir)

    mock_app = MagicMock()
    mock_app.bot_data = {"settings": settings}
    mock_app.bot.set_my_commands = AsyncMock()

    with (
        patch("src.main.create_cache", return_value=_fake_cache()),
        patch("src.main.AudioDownloader", return_value=MagicMock()),
        patch("src.main._start_heartbeat"),
    ):
        await post_init(mock_app)

    assert cache_dir.exists(), "cache_dir must be created by post_init"
    assert (cache_dir / "tmp").exists(), "cache_dir/tmp must be created by post_init"


async def test_post_init_wires_dependencies(tmp_path):
    """post_init must store 'cache' and 'downloader' into bot_data."""
    cache_dir = tmp_path / "cache"
    settings = make_settings(cache_dir=cache_dir)

    mock_app = MagicMock()
    mock_app.bot_data = {"settings": settings}
    mock_app.bot.set_my_commands = AsyncMock()

    fake_cache = _fake_cache()
    fake_downloader = MagicMock()

    with (
        patch("src.main.create_cache", return_value=fake_cache) as mock_create_cache,
        patch(
            "src.main.AudioDownloader", return_value=fake_downloader
        ) as mock_downloader_cls,
        patch("src.main._start_heartbeat"),
    ):
        await post_init(mock_app)

    # Cache was created from settings
    mock_create_cache.assert_called_once_with(settings)
    assert mock_app.bot_data["cache"] is fake_cache

    # Downloader was created with correct args
    mock_downloader_cls.assert_called_once()
    call_kwargs = mock_downloader_cls.call_args[1]
    assert call_kwargs["download_dir"] == cache_dir / "tmp"
    assert call_kwargs["max_file_size_bytes"] == 100 * 1024 * 1024
    assert mock_app.bot_data["downloader"] is fake_downloader


async def test_post_init_uses_settings_token_attribute(tmp_path):
    """post_init reads settings from bot_data — not from get_settings()."""
    cache_dir = tmp_path / "cache"
    settings = make_settings(cache_dir=cache_dir)

    mock_app = MagicMock()
    mock_app.bot_data = {"settings": settings}
    mock_app.bot.set_my_commands = AsyncMock()

    with (
        patch("src.main.create_cache", return_value=_fake_cache()),
        patch("src.main.AudioDownloader", return_value=MagicMock()),
        patch("src.main.get_settings") as mock_get_settings,
        patch("src.main._start_heartbeat"),
    ):
        await post_init(mock_app)

    # post_init must NOT call get_settings() — it reads from bot_data
    mock_get_settings.assert_not_called()


# ---------------------------------------------------------------------------
# build_application — pool timeout + error handler
# ---------------------------------------------------------------------------


def test_build_application_sets_pool_timeout():
    """build_application must apply settings.POOL_TIMEOUT_SECONDS to the builder."""
    settings = make_settings()
    settings.POOL_TIMEOUT_SECONDS = 12.5

    with patch("src.main.ApplicationBuilder") as mock_builder_cls:
        mock_chain = MagicMock()
        mock_builder_cls.return_value = mock_chain
        for attr in (
            "token",
            "read_timeout",
            "write_timeout",
            "connect_timeout",
            "pool_timeout",
            "post_init",
        ):
            getattr(mock_chain, attr).return_value = mock_chain
        mock_app = MagicMock()
        mock_app.bot_data = {}
        mock_chain.build.return_value = mock_app

        build_application(settings)

    mock_chain.pool_timeout.assert_called_once_with(12.5)


def test_build_application_takes_its_http_timeouts_from_settings():
    settings = make_settings(
        TELEGRAM_READ_TIMEOUT_SECONDS=11.0,
        TELEGRAM_WRITE_TIMEOUT_SECONDS=12.0,
        TELEGRAM_CONNECT_TIMEOUT_SECONDS=13.0,
    )

    with patch("src.main.ApplicationBuilder") as mock_builder_cls:
        mock_chain = MagicMock()
        mock_builder_cls.return_value = mock_chain
        for attr in (
            "token",
            "read_timeout",
            "write_timeout",
            "connect_timeout",
            "pool_timeout",
            "post_init",
        ):
            getattr(mock_chain, attr).return_value = mock_chain
        mock_chain.build.return_value.bot_data = {}

        build_application(settings)

    mock_chain.read_timeout.assert_called_once_with(11.0)
    mock_chain.write_timeout.assert_called_once_with(12.0)
    mock_chain.connect_timeout.assert_called_once_with(13.0)


async def test_error_handler_logs_the_error(caplog):
    """_error_handler logs context.error instead of swallowing it."""
    context = MagicMock()
    context.error = RuntimeError("kaboom")

    with caplog.at_level(logging.ERROR):
        await _error_handler(object(), context)

    assert "Unhandled error" in caplog.text


# ---------------------------------------------------------------------------
# Heartbeat watchdog
# ---------------------------------------------------------------------------


class TestHeartbeat:
    async def test_probe_returns_true_on_success(self):
        bot = MagicMock()
        bot.get_me = AsyncMock(return_value=MagicMock())
        assert await _heartbeat_probe(bot, timeout=1) is True

    async def test_probe_returns_false_on_error(self):
        bot = MagicMock()
        bot.get_me = AsyncMock(side_effect=TimedOut("pool exhausted"))
        assert await _heartbeat_probe(bot, timeout=1) is False

    def test_record_heartbeat_writes_timestamp(self, tmp_path, monkeypatch):
        hb = tmp_path / "heartbeat"
        monkeypatch.setattr("src.main.HEARTBEAT_PATH", hb)
        _record_heartbeat()
        assert float(hb.read_text()) > 0

    def test_heartbeat_age_none_when_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.main.HEARTBEAT_PATH", tmp_path / "absent")
        assert _heartbeat_age() is None

    def test_heartbeat_age_measures_staleness(self, tmp_path, monkeypatch):
        hb = tmp_path / "heartbeat"
        hb.write_text("x")
        monkeypatch.setattr("src.main.HEARTBEAT_PATH", hb)
        stale = time.time() - 200
        os.utime(hb, (stale, stale))
        age = _heartbeat_age()
        assert age is not None and age > 150

    async def test_loop_records_while_reachable(self, monkeypatch):
        """While getMe succeeds, the heartbeat is refreshed each cycle."""
        bot = MagicMock()
        bot.get_me = AsyncMock(return_value=MagicMock())
        record_calls = {"n": 0}

        def fake_record():
            record_calls["n"] += 1
            if record_calls["n"] >= 3:
                raise RuntimeError("stop loop")

        monkeypatch.setattr("src.main._record_heartbeat", fake_record)

        with pytest.raises(RuntimeError, match="stop loop"):
            await _heartbeat_loop(bot, interval=0, probe_timeout=1)

        assert record_calls["n"] == 3

    async def test_loop_does_not_record_on_failure(self, monkeypatch):
        """A failed probe must NOT refresh the heartbeat, so it goes stale and
        the off-loop watchdog can act."""
        bot = MagicMock()
        bot.get_me = AsyncMock(side_effect=TimedOut("pool exhausted"))
        record = MagicMock()
        monkeypatch.setattr("src.main._record_heartbeat", record)

        task = asyncio.create_task(_heartbeat_loop(bot, interval=0, probe_timeout=1))
        for _ in range(5):
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        record.assert_not_called()
        assert bot.get_me.call_count >= 1

    async def test_start_heartbeat_schedules_task_and_watchdog(self, monkeypatch):
        async def fake_loop(*_args, **_kwargs):
            return None

        monkeypatch.setattr("src.main._heartbeat_loop", fake_loop)
        monkeypatch.setattr("src.main._record_heartbeat", lambda: None)
        thread_cls = MagicMock()
        monkeypatch.setattr("src.main.threading.Thread", thread_cls)

        app = MagicMock()
        app.bot_data = {}
        settings = make_settings()
        settings.HEARTBEAT_INTERVAL_SECONDS = 30
        settings.HEARTBEAT_PROBE_TIMEOUT_SECONDS = 20
        settings.HEARTBEAT_MAX_FAILURES = 3

        _start_heartbeat(app, settings)

        task = app.bot_data["_heartbeat_task"]
        assert task is not None
        await task

        # Off-loop watchdog must be started as a daemon thread — this is what
        # recovers a fully wedged event loop.
        thread_cls.assert_called_once()
        assert thread_cls.call_args.kwargs.get("daemon") is True
        thread_cls.return_value.start.assert_called_once()
        # Deadline = interval*max_failures + probe_timeout; checks every interval.
        assert thread_cls.call_args.kwargs.get("args") == (30 * 3 + 20, 30)


# ---------------------------------------------------------------------------
# Slash-command menu (setMyCommands)
# ---------------------------------------------------------------------------


def _commands_app(editor_ids=()):
    settings = make_settings()
    settings.TIMESTAMP_EDITOR_IDS = list(editor_ids)
    app = MagicMock()
    app.bot = MagicMock()
    app.bot.set_my_commands = AsyncMock()
    app.bot_data = {"settings": settings}
    return app, settings


async def test_register_commands_publishes_the_public_menu():
    app, settings = _commands_app()

    await _register_commands(app, settings)

    app.bot.set_my_commands.assert_awaited_once()
    published = app.bot.set_my_commands.await_args.args[0]
    names = [c.command for c in published]
    assert names == ["start", "help", "refresh", "redownload", "chapters"]
    assert "timestamps" not in names, "editors-only command must not be public"
    assert all(c.description for c in published)


async def test_editors_additionally_see_timestamps():
    app, settings = _commands_app(editor_ids=[4242])

    await _register_commands(app, settings)

    assert app.bot.set_my_commands.await_count == 2
    scoped_call = app.bot.set_my_commands.await_args_list[1]
    names = [c.command for c in scoped_call.args[0]]
    assert "timestamps" in names
    assert scoped_call.kwargs["scope"].chat_id == 4242


async def test_public_failure_does_not_stop_startup():
    """A Telegram hiccup must not prevent the bot from running."""
    app, settings = _commands_app(editor_ids=[4242])
    app.bot.set_my_commands = AsyncMock(side_effect=NetworkError("down"))

    await _register_commands(app, settings)  # must not raise

    # The scoped call is skipped once the public one failed.
    assert app.bot.set_my_commands.await_count == 1


async def test_scoped_failure_is_tolerated():
    app, settings = _commands_app(editor_ids=[4242, 9999])
    app.bot.set_my_commands = AsyncMock(
        side_effect=[None, BadRequest("chat not found"), None]
    )

    await _register_commands(app, settings)  # must not raise

    assert app.bot.set_my_commands.await_count == 3


async def test_post_init_registers_the_menu(tmp_path):
    cache_dir = tmp_path / "cache"
    settings = make_settings(cache_dir=cache_dir)
    settings.TIMESTAMP_EDITOR_IDS = []

    mock_app = MagicMock()
    mock_app.bot_data = {"settings": settings}
    mock_app.bot.set_my_commands = AsyncMock()

    with (
        patch("src.main.create_cache", return_value=_fake_cache()),
        patch("src.main.AudioDownloader", return_value=MagicMock()),
        patch("src.main._start_heartbeat"),
    ):
        await post_init(mock_app)

    mock_app.bot.set_my_commands.assert_awaited_once()


# ---------------------------------------------------------------------------
# The scheduled stale-tmp sweep
# ---------------------------------------------------------------------------


def test_a_built_application_really_has_a_job_queue():
    """Without python-telegram-bot[job-queue], job_queue is None.

    The sweep is the only thing that reaps the .dl-* dirs a timed-out yt-dlp
    thread leaves behind, so losing the extra fills the cache volume instead
    of raising anything.
    """
    from telegram.ext import ApplicationBuilder

    app = ApplicationBuilder().token("1:AAA").build()

    assert app.job_queue is not None


async def test_post_init_schedules_the_sweep_and_runs_one_at_startup(tmp_path):
    cache_dir = tmp_path / "cache"
    settings = make_settings(cache_dir=cache_dir)

    mock_app = MagicMock()
    mock_app.bot_data = {"settings": settings}
    mock_app.bot.set_my_commands = AsyncMock()
    mock_app.job_queue.run_repeating = MagicMock()

    with (
        patch("src.main.create_cache", return_value=_fake_cache()),
        patch("src.main.AudioDownloader", return_value=MagicMock()),
        patch("src.main._start_heartbeat"),
        patch("src.main.cleanup_stale_tmp", return_value=0) as sweep,
    ):
        await post_init(mock_app)

    # Scheduled for later...
    scheduled = mock_app.job_queue.run_repeating.call_args
    assert scheduled.kwargs["name"] == "cleanup_stale_tmp"
    assert scheduled.kwargs["interval"] == settings.TMP_CLEANUP_INTERVAL_SECONDS
    # ...and run once now, because nothing cleaned up after the last process.
    assert sweep.await_count >= 1


async def test_post_init_refuses_to_start_without_a_job_queue(tmp_path):
    settings = make_settings(cache_dir=tmp_path / "cache")

    mock_app = MagicMock()
    mock_app.bot_data = {"settings": settings}
    mock_app.bot.set_my_commands = AsyncMock()
    mock_app.job_queue = None

    with (
        patch("src.main.create_cache", return_value=_fake_cache()),
        patch("src.main.AudioDownloader", return_value=MagicMock()),
        patch("src.main._start_heartbeat"),
        patch("src.main.cleanup_stale_tmp", return_value=0),
        pytest.raises(RuntimeError, match="job-queue"),
    ):
        await post_init(mock_app)


class TestHeartbeatSurvivesAFailedWrite:
    """A dead refresher means a restart loop with nothing in the log."""

    def test_a_failed_write_is_reported_not_raised(self, tmp_path, monkeypatch, caplog):
        import logging as _logging

        from src import main as main_module

        unwritable = tmp_path / "missing" / "heartbeat"
        monkeypatch.setattr(main_module, "HEARTBEAT_PATH", unwritable)

        with caplog.at_level(_logging.ERROR):
            assert main_module._record_heartbeat() is False

        assert "heartbeat" in caplog.text.lower()

    async def test_the_loop_keeps_going_after_a_failed_write(
        self, tmp_path, monkeypatch
    ):
        from src import main as main_module

        monkeypatch.setattr(main_module, "HEARTBEAT_PATH", tmp_path / "no" / "beat")
        monkeypatch.setattr(
            main_module, "_heartbeat_probe", AsyncMock(return_value=True)
        )

        task = asyncio.create_task(main_module._heartbeat_loop(MagicMock(), 0.01, 1.0))
        await asyncio.sleep(0.05)
        still_running = not task.done()
        task.cancel()

        assert still_running

    async def test_a_dying_refresher_is_logged(self, caplog):
        import logging as _logging

        from src import main as main_module

        async def boom() -> None:
            raise RuntimeError("heartbeat exploded")

        task = asyncio.create_task(boom())
        task.add_done_callback(main_module._log_heartbeat_exit)
        with caplog.at_level(_logging.CRITICAL):
            with contextlib.suppress(RuntimeError):
                await task
            await asyncio.sleep(0)

        assert "Heartbeat refresher died" in caplog.text


async def test_a_failing_startup_sweep_does_not_stop_the_bot(tmp_path):
    """A cache dir we cannot tidy is no reason to refuse to start."""
    settings = make_settings(cache_dir=tmp_path / "cache")

    mock_app = MagicMock()
    mock_app.bot_data = {"settings": settings}
    mock_app.bot.set_my_commands = AsyncMock()

    with (
        patch("src.main.create_cache", return_value=_fake_cache()),
        patch("src.main.AudioDownloader", return_value=MagicMock()),
        patch("src.main._start_heartbeat"),
        patch("src.main.cleanup_stale_tmp", side_effect=PermissionError("nope")),
    ):
        await post_init(mock_app)  # must not raise

    assert mock_app.bot_data["cache"] is not None


class TestUploadLinksAreSweptOnlyAtStartup:
    """A send can outlive TMP_MAX_AGE_SECONDS; the sweep must not race it."""

    async def _run_post_init(self, tmp_path):
        settings = make_settings(cache_dir=tmp_path / "cache")
        mock_app = MagicMock()
        mock_app.bot_data = {"settings": settings}
        mock_app.bot.set_my_commands = AsyncMock()
        swept: list[tuple[str, float]] = []

        async def record(directory, max_age_seconds):
            swept.append((directory.name, max_age_seconds))
            return 0

        with (
            patch("src.main.create_cache", return_value=_fake_cache()),
            patch("src.main.AudioDownloader", return_value=MagicMock()),
            patch("src.main._start_heartbeat"),
            patch("src.main.cleanup_stale_tmp", side_effect=record),
        ):
            await post_init(mock_app)
        return mock_app, swept, settings

    async def test_startup_sweeps_the_links_regardless_of_age(self, tmp_path):
        _, swept, _ = await self._run_post_init(tmp_path)

        uploads = [age for name, age in swept if name == ".uploads"]
        assert uploads, "the startup sweep skipped the upload links"
        assert all(age < 0 for age in uploads), (
            "links left by a crash are orphaned, so age must not spare them"
        )

    async def test_the_periodic_job_leaves_the_links_alone(self, tmp_path):
        mock_app, swept, settings = await self._run_post_init(tmp_path)
        swept.clear()

        job = mock_app.job_queue.run_repeating.call_args.args[0]
        with patch("src.main.cleanup_stale_tmp", side_effect=_recorder(swept)):
            await job(None)

        assert [name for name, _ in swept] == ["tmp", "s3_tmp"], swept


def _recorder(into):
    async def record(directory, max_age_seconds):
        into.append((directory.name, max_age_seconds))
        return 0

    return record


# ---------------------------------------------------------------------------
# Startup checks for settings that would otherwise fail hours later
# ---------------------------------------------------------------------------


class TestProxyCheck:
    """PROXY_URL is dialled once at startup; a dead one warns, never stops it."""

    async def test_a_listening_proxy_is_reachable(self, caplog):
        from src.main import _check_proxy

        server = await asyncio.start_server(
            lambda _r, w: w.close(), host="127.0.0.1", port=0
        )
        port = server.sockets[0].getsockname()[1]
        try:
            with caplog.at_level(logging.INFO):
                assert await _check_proxy(f"socks5://127.0.0.1:{port}") is True
        finally:
            server.close()
            await server.wait_closed()
        assert f"127.0.0.1:{port} is reachable" in caplog.text

    async def test_nothing_listening_warns_without_the_credentials(self, caplog):
        import socket

        from src.main import _check_proxy

        with socket.socket() as probe:  # a port that was free a moment ago
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        with caplog.at_level(logging.WARNING):
            ok = await _check_proxy(f"socks5://user:hunter2@127.0.0.1:{port}")

        assert ok is False
        assert f"127.0.0.1:{port} is not reachable" in caplog.text
        assert "hunter2" not in caplog.text

    async def test_a_proxy_that_never_answers_times_out(self, monkeypatch, caplog):
        from src.main import _check_proxy

        async def hang(*_args, **_kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr("src.main.asyncio.open_connection", hang)

        with caplog.at_level(logging.WARNING):
            assert await _check_proxy("http://proxy.invalid", timeout=0.01) is False

        assert "proxy.invalid:80 is not reachable" in caplog.text

    @pytest.mark.parametrize("url", ["socks5://:1080", "socks5://proxy.invalid:x"])
    async def test_an_unusable_address_warns(self, url, caplog):
        from src.main import _check_proxy

        with caplog.at_level(logging.WARNING):
            assert await _check_proxy(url) is False
        assert "no usable host and port" in caplog.text


async def _post_init_with(settings):
    mock_app = MagicMock()
    mock_app.bot_data = {"settings": settings}
    mock_app.bot.set_my_commands = AsyncMock()
    with (
        patch("src.main.create_cache", return_value=_fake_cache()),
        patch("src.main.AudioDownloader", return_value=MagicMock()),
        patch("src.main._start_heartbeat"),
        patch("src.main._check_proxy", AsyncMock(return_value=False)) as check,
    ):
        await post_init(mock_app)
    return mock_app, check


async def test_post_init_dials_the_proxy_and_starts_even_when_it_is_down(tmp_path):
    settings = make_settings(
        cache_dir=tmp_path / "cache", PROXY_URL="socks5://proxy.invalid:1080"
    )

    app, check = await _post_init_with(settings)

    check.assert_awaited_once_with("socks5://proxy.invalid:1080")
    assert "downloader" in app.bot_data, "startup must carry on"


async def test_post_init_probes_the_cache(tmp_path):
    cache = _fake_cache()
    mock_app = MagicMock()
    mock_app.bot_data = {"settings": make_settings(cache_dir=tmp_path / "cache")}
    mock_app.bot.set_my_commands = AsyncMock()
    with (
        patch("src.main.create_cache", return_value=cache),
        patch("src.main.AudioDownloader", return_value=MagicMock()),
        patch("src.main._start_heartbeat"),
    ):
        await post_init(mock_app)

    cache.probe.assert_awaited_once_with()


async def test_post_init_fails_when_the_cache_probe_fails(tmp_path, caplog):
    """A bad bucket or credentials stop the boot instead of failing later."""
    cache = _fake_cache()
    cache.probe.side_effect = RuntimeError("AccessDenied")
    mock_app = MagicMock()
    mock_app.bot_data = {"settings": make_settings(cache_dir=tmp_path / "cache")}
    with (
        patch("src.main.create_cache", return_value=cache),
        caplog.at_level(logging.ERROR),
        pytest.raises(RuntimeError, match="AccessDenied"),
    ):
        await post_init(mock_app)

    assert "Cache access check failed" in caplog.text
    assert "downloader" not in mock_app.bot_data


async def test_post_init_skips_the_proxy_check_without_a_proxy(tmp_path):
    _, check = await _post_init_with(make_settings(cache_dir=tmp_path / "cache"))

    check.assert_not_awaited()


class TestCookieJarStaysPrivate:
    """The jar holds a logged-in session; the cache is readable by its group."""

    def test_a_missing_jar_is_created_private_and_loadable(self, tmp_path):
        from yt_dlp.cookies import YoutubeDLCookieJar

        from src.main import _keep_cookie_jar_private

        jar = tmp_path / "cookies.txt"
        _keep_cookie_jar_private(jar)

        assert jar.stat().st_mode & 0o777 == 0o600
        YoutubeDLCookieJar(str(jar)).load()  # yt-dlp refuses a headerless jar

    def test_a_group_readable_jar_is_tightened_and_kept(self, tmp_path):
        from src.main import _keep_cookie_jar_private

        jar = tmp_path / "cookies.txt"
        jar.write_text("# Netscape HTTP Cookie File\nsession\n")
        jar.chmod(0o640)

        _keep_cookie_jar_private(jar)

        assert jar.stat().st_mode & 0o777 == 0o600
        assert "session" in jar.read_text()

    def test_a_failure_only_warns(self, tmp_path, caplog):
        from src.main import _keep_cookie_jar_private

        with caplog.at_level(logging.WARNING):
            _keep_cookie_jar_private(tmp_path / "missing-dir" / "cookies.txt")

        assert "Could not create COOKIES_FILE" in caplog.text

    async def test_post_init_makes_the_jar_private(self, tmp_path):
        jar = tmp_path / "cookies.txt"
        jar.write_text("# Netscape HTTP Cookie File\n")
        jar.chmod(0o644)

        await _post_init_with(
            make_settings(cache_dir=tmp_path / "cache", COOKIES_FILE=str(jar))
        )

        assert jar.stat().st_mode & 0o777 == 0o600


class TestConfigurationErrorAtStartup:
    def test_exits_with_a_config_code_naming_the_setting(
        self, tmp_path, monkeypatch, caplog
    ):
        from src import main as main_module

        def bad_settings():
            return make_settings(
                COOKIES_FILE=str(tmp_path / "no-such-dir" / "cookies.txt")
            )

        monkeypatch.setattr(main_module, "get_settings", bad_settings)
        build = MagicMock()
        monkeypatch.setattr(main_module, "build_application", build)

        with caplog.at_level(logging.CRITICAL), pytest.raises(SystemExit) as exit_:
            main_module.main()

        assert exit_.value.code == main_module.EXIT_CONFIG_ERROR
        assert "Configuration error" in caplog.text
        assert "COOKIES_FILE" in caplog.text
        assert "Traceback" not in caplog.text
        build.assert_not_called()

    def test_start_polling_preserves_queued_updates_after_restart(self, monkeypatch):
        from src import main as main_module

        monkeypatch.setattr(main_module, "get_settings", make_settings)
        app = MagicMock()
        monkeypatch.setattr(main_module, "build_application", lambda _s: app)
        monkeypatch.setattr(main_module, "setup_logging", lambda _level: None)

        main_module.main()

        app.run_polling.assert_called_once_with(drop_pending_updates=False)
