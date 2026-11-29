"""Shared pytest fixtures and configuration."""

import asyncio

import pytest


@pytest.fixture(autouse=True)
def clear_env_vars(monkeypatch):
    """Remove any real environment variables that could interfere with config tests."""
    vars_to_clear = [
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_LOCAL_SERVER_URL",
        "CACHE_DIR",
        "CACHE_MAX_SIZE_GB",
        "S3_ENABLED",
        "S3_BUCKET",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_REGION",
        "MAX_FILE_SIZE_MB",
        "ALLOWED_USER_IDS",
        "LOG_LEVEL",
        "PLAYLIST_MAX_TRACKS",
        "RATE_LIMIT_PER_MINUTE",
        "PROXY_URL",
        "DOWNLOAD_TIMEOUT_SECONDS",
        "TMP_MAX_AGE_SECONDS",
        "TMP_CLEANUP_INTERVAL_SECONDS",
        "POOL_TIMEOUT_SECONDS",
        "HEARTBEAT_INTERVAL_SECONDS",
        "HEARTBEAT_PROBE_TIMEOUT_SECONDS",
        "HEARTBEAT_MAX_FAILURES",
        "COOKIES_FILE",
        "TELEGRAM_READ_TIMEOUT_SECONDS",
        "TELEGRAM_WRITE_TIMEOUT_SECONDS",
        "TELEGRAM_CONNECT_TIMEOUT_SECONDS",
    ]
    for var in vars_to_clear:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def no_real_retry_delays(monkeypatch, request):
    """Collapse the download retry backoff so no test sleeps for it.

    The production delays are deliberately long (see _RETRY_DELAYS_SECONDS):
    a transient YouTube block outlives a few seconds, so the retries have to.
    Tests assert the retry *behaviour*; the values themselves are pinned by
    TestRetryBackoffValues rather than by making the suite wait for them.
    """
    if "TestRetryBackoffValues" in request.node.nodeid:
        return  # that class asserts the real values

    from src.downloader import client as downloader_module

    monkeypatch.setattr(
        downloader_module,
        "_RETRY_DELAYS_SECONDS",
        (0.0,) * len(downloader_module._RETRY_DELAYS_SECONDS),
    )


@pytest.fixture(autouse=True)
def patch_blocking_io_helpers(monkeypatch, request):
    """Keep tests deterministic without relying on real executor teardown.

    In this environment, executor-backed asyncio helpers can leave pytest
    hanging during loop shutdown. Most tests only need blocking work to happen
    eventually, not on a real worker thread.
    """
    from src.cache import s3 as s3_module
    from src.downloader import client as downloader_module

    async def _inline(func, /, *args, **kwargs):
        return func(*args, **kwargs)

    async def _delayed(func, /, *args, **kwargs):
        await asyncio.sleep(5)
        return func(*args, **kwargs)

    helper = (
        _delayed
        if "tests/test_downloader.py::TestDownloadTimeout::" in request.node.nodeid
        else _inline
    )

    monkeypatch.setattr(s3_module, "_run_blocking", helper)
    monkeypatch.setattr(downloader_module, "_run_blocking", helper)


@pytest.fixture(autouse=True)
def no_finish_delay(monkeypatch):
    """Skip the pause before a finished progress message is deleted.

    The pause is for people reading the chat; tests assert the sequence, not
    the wait. Patching the module constant keeps asyncio.sleep untouched.
    """
    from src.bot import delivery

    monkeypatch.setattr(delivery, "FINISH_DELAY_SECONDS", 0.0)
