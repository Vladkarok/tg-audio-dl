"""YouTube JS challenge solving, and the post-deploy smoke check around it.

yt-dlp needs a supported JavaScript runtime plus the yt-dlp-ejs solver
scripts at the exact version it was released with. When either is missing it
only logs a warning and quietly loses formats, so these tests check the locked
environment for real and pin down that the post-deploy smoke check fails on a
broken one instead of passing.

The smoke check also has to ask yt-dlp what the bot asks it: the same options
builder, the same settings. A hand-built copy once dropped cookiefile and
socket_timeout and passed while real extractions failed.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import logging
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yt_dlp

from src.config import Settings, get_settings
from src.downloader.client import _js_runtimes, _Purpose, _ydl_options

_SMOKE_TEST_PATH = Path(__file__).resolve().parent.parent / "scripts" / "smoke_test.py"


@pytest.fixture
def smoke() -> ModuleType:
    """scripts/smoke_test.py loaded as a module (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location("smoke_test", _SMOKE_TEST_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_runtime(tmp_path: Path, name: str, version_output: str) -> Path:
    exe = tmp_path / name
    exe.write_text(f"#!/bin/sh\necho '{version_output}'\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    try:
        subprocess.run([str(exe)], check=True, capture_output=True)  # noqa: S603
    except PermissionError:
        pytest.skip("temp dir is mounted noexec")
    return exe


class TestLockedEnvironment:
    def test_locked_runtime_and_ejs_pass_the_smoke_check(
        self, smoke: ModuleType
    ) -> None:
        """The deno and yt-dlp-ejs from uv.lock are what yt-dlp accepts."""
        assert smoke.check_js_challenge_solver() == 0

    def test_ejs_matches_the_pin_in_yt_dlp_metadata(self, smoke: ModuleType) -> None:
        wanted = smoke._required_ejs_version()
        assert wanted is not None, "yt-dlp no longer pins yt-dlp-ejs in its extras"
        assert importlib.metadata.version("yt-dlp-ejs") == wanted

    @pytest.mark.parametrize("purpose", list(_Purpose))
    def test_every_kind_of_call_names_the_runtimes(
        self, tmp_path: Path, purpose: _Purpose
    ) -> None:
        opts = _ydl_options(
            purpose,
            proxy_url=None,
            cookies_file=None,
            socket_timeout=30,
            output_dir=tmp_path,
        )
        assert opts["js_runtimes"] == _js_runtimes()
        assert _js_runtimes() is not _js_runtimes()


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell-script runtime")
class TestSmokeCheckFailsLoudly:
    def test_missing_runtime_fails(self, smoke: ModuleType, tmp_path: Path) -> None:
        missing = tmp_path / "no-such-deno"
        assert smoke.check_js_challenge_solver({"deno": {"path": str(missing)}}) == 1

    def test_unsupported_runtime_version_fails(
        self,
        smoke: ModuleType,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Debian's node 20 is the case that slipped through before."""
        node = _fake_runtime(tmp_path, "node", "v20.19.2")
        assert smoke.check_js_challenge_solver({"node": {"path": str(node)}}) == 1
        assert "node-20.19.2" in capsys.readouterr().out

    def test_supported_runtime_version_passes(
        self, smoke: ModuleType, tmp_path: Path
    ) -> None:
        node = _fake_runtime(tmp_path, "node", "v22.0.0")
        assert smoke.check_js_challenge_solver({"node": {"path": str(node)}}) == 0

    def test_ejs_version_mismatch_fails(
        self, smoke: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(smoke.importlib.metadata, "version", lambda _: "0.0.1")
        assert smoke.check_js_challenge_solver() == 1

    def test_ejs_not_installed_fails(
        self, smoke: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def not_installed(name: str) -> str:
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(smoke.importlib.metadata, "version", not_installed)
        assert smoke.check_js_challenge_solver() == 1

    def test_no_ejs_pin_in_yt_dlp_metadata_fails(
        self, smoke: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(smoke.importlib.metadata, "requires", lambda _: [])
        assert smoke.check_js_challenge_solver() == 1


@pytest.fixture
def configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings with a proxy and a cookies file, the two the old copy dropped."""
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        PROXY_URL="socks5://proxy.invalid:1080",
        COOKIES_FILE=str(cookies),
    )


class _RecordingYDL:
    """Stands in for yt_dlp.YoutubeDL; remembers the options it was given."""

    seen: list[dict[str, Any]] = []
    result: dict[str, Any] | Exception = {}

    def __init__(self, opts: dict[str, Any]) -> None:
        self.seen.append(dict(opts))

    def __enter__(self) -> _RecordingYDL:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def extract_info(self, _url: str, download: bool) -> dict[str, Any]:
        assert download is False
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class TestSmokeCheckAsksWhatTheBotAsks:
    def test_metadata_options_are_the_bots_own(
        self, smoke: ModuleType, configured: Settings
    ) -> None:
        opts = smoke.metadata_options(configured)

        bots = _ydl_options(
            _Purpose.METADATA,
            proxy_url=configured.PROXY_URL,
            cookies_file=configured.COOKIES_FILE,
            socket_timeout=opts["socket_timeout"],
        )
        # The logger is a fresh object per call; what it does is checked below.
        mine = {k: v for k, v in opts.items() if k not in ("no_warnings", "logger")}
        theirs = {k: v for k, v in bots.items() if k not in ("no_warnings", "logger")}
        assert mine == theirs
        assert opts["cookiefile"] == configured.COOKIES_FILE
        assert opts["proxy"] == "socks5://proxy.invalid:1080"

    def test_warnings_are_shown_redacted(
        self,
        smoke: ModuleType,
        configured: Settings,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Warnings explain a degraded run; the deploy log must not get the proxy."""
        opts = smoke.metadata_options(configured)
        assert opts["no_warnings"] is False

        with caplog.at_level(logging.WARNING):
            opts["logger"].warning("retrying via socks5://proxy.invalid:1080")

        assert "retrying via <proxy>" in caplog.text
        assert "proxy.invalid" not in caplog.text

    def test_a_wedged_network_fails_the_check_in_bounded_time(
        self, smoke: ModuleType, configured: Settings
    ) -> None:
        timeout = smoke.metadata_options(configured)["socket_timeout"]
        assert 0 < timeout <= 60

    def test_extraction_runs_with_those_options(
        self,
        smoke: ModuleType,
        configured: Settings,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(_RecordingYDL, "seen", [])
        monkeypatch.setattr(
            _RecordingYDL, "result", {"title": "Me at the zoo", "formats": []}
        )
        monkeypatch.setattr(yt_dlp, "YoutubeDL", _RecordingYDL)

        assert smoke.check_extraction(configured) == 0
        (seen,) = _RecordingYDL.seen
        expected = smoke.metadata_options(configured)
        # The logger is a fresh object per call; everything else must match.
        assert {k: v for k, v in seen.items() if k != "logger"} == {
            k: v for k, v in expected.items() if k != "logger"
        }

    def test_a_failed_extraction_counts(
        self,
        smoke: ModuleType,
        configured: Settings,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(_RecordingYDL, "seen", [])
        monkeypatch.setattr(_RecordingYDL, "result", OSError("cookies unreadable"))
        monkeypatch.setattr(yt_dlp, "YoutubeDL", _RecordingYDL)

        assert smoke.check_extraction(configured) == 1


class TestSmokeCheckReadsTheBotsSettings:
    @pytest.fixture(autouse=True)
    def _fresh_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.chdir(tmp_path)
        get_settings.cache_clear()
        yield
        get_settings.cache_clear()

    def test_a_proxy_set_only_in_dotenv_is_seen(
        self, smoke: ModuleType, tmp_path: Path
    ) -> None:
        """Run outside the container, os.environ knows nothing of .env."""
        (tmp_path / ".env").write_text(
            "TELEGRAM_BOT_TOKEN=test-token-123\nPROXY_URL=socks5://proxy.invalid:1080\n"
        )

        settings = smoke.load_settings()

        assert settings is not None
        assert settings.PROXY_URL == "socks5://proxy.invalid:1080"

    def test_invalid_settings_fail_without_printing_secrets(
        self,
        smoke: ModuleType,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        (tmp_path / ".env").write_text(
            "TELEGRAM_BOT_TOKEN=test-token-123\n"
            "PROXY_URL=ftp://user:hunter2@proxy.invalid:21\n"
        )

        assert smoke.load_settings() is None
        out = capsys.readouterr().out
        assert "PROXY_URL" in out
        assert "hunter2" not in out


def test_runs_when_piped_in_on_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """scripts/deploy.sh runs `python3 - < smoke_test.py`: no __file__ there.

    The script then finds `src` through the working directory, which in the
    image is /app.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    namespace: dict[str, Any] = {"__name__": "piped_smoke_test"}

    exec(compile(_SMOKE_TEST_PATH.read_text(), "<stdin>", "exec"), namespace)  # noqa: S102

    assert namespace["_APP_ROOT"] == tmp_path
    assert sys.path[0] == str(tmp_path)
