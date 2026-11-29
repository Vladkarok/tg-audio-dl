"""docker-compose.yml restates a few things the code also knows.

The bot healthcheck re-implements the watchdog deadline in a one-line Python
script, with the heartbeat defaults and path written out as literals. Nothing
but these tests keeps those copies in step with src/config.py and src/main.py.
"""

from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from src.config import Settings
from src.main import HEARTBEAT_PATH

_COMPOSE = Path(__file__).resolve().parent.parent / "docker-compose.yml"
_HEARTBEAT_SETTINGS = (
    "HEARTBEAT_INTERVAL_SECONDS",
    "HEARTBEAT_MAX_FAILURES",
    "HEARTBEAT_PROBE_TIMEOUT_SECONDS",
)


def _healthcheck_script() -> str:
    """The bot healthcheck's ``python -c`` body, folded the way YAML folds it."""
    lines = _COMPOSE.read_text().splitlines()
    start = next(
        i for i, line in enumerate(lines) if line.strip().startswith('python -c "')
    )
    block = []
    for line in lines[start:]:
        block.append(line.strip())
        if line.rstrip().endswith('"'):
            break
    folded = " ".join(block)  # a `>-` scalar joins its lines with one space
    prefix = 'python -c "'
    assert folded.startswith(prefix) and folded.endswith('"'), folded
    return folded[len(prefix) : -1]


def _run_healthcheck(heartbeat: Path) -> int:
    script = _healthcheck_script().replace(str(HEARTBEAT_PATH), str(heartbeat))
    env = {k: v for k, v in os.environ.items() if k not in _HEARTBEAT_SETTINGS}
    return subprocess.run(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-c", script], env=env, check=False, timeout=30
    ).returncode


class TestHealthcheckMatchesTheCode:
    def test_heartbeat_defaults_match_settings(self) -> None:
        defaults = dict(
            re.findall(
                r"os\.getenv\('(HEARTBEAT_\w+)','([^']*)'\)", _healthcheck_script()
            )
        )
        assert sorted(defaults) == sorted(_HEARTBEAT_SETTINGS)
        for name, literal in defaults.items():
            assert float(literal) == Settings.model_fields[name].default, name

    def test_reads_the_heartbeat_file_the_bot_writes(self) -> None:
        paths = re.findall(r"pathlib\.Path\('([^']+)'\)", _healthcheck_script())
        assert paths == [str(HEARTBEAT_PATH)]


class TestHealthcheckReadsTheMtime:
    """The same signal as main._heartbeat_age, never the file's contents."""

    def test_fresh_heartbeat_is_healthy(self, tmp_path: Path) -> None:
        beat = tmp_path / "beat"
        beat.write_text(str(time.time()))
        assert _run_healthcheck(beat) == 0

    def test_truncated_but_fresh_heartbeat_is_healthy(self, tmp_path: Path) -> None:
        """A half-written file used to make float() raise: unhealthy, wrongly."""
        beat = tmp_path / "beat"
        beat.write_text("")
        assert _run_healthcheck(beat) == 0

    def test_stale_heartbeat_is_unhealthy(self, tmp_path: Path) -> None:
        beat = tmp_path / "beat"
        beat.write_text(str(time.time()))  # contents claim fresh; mtime wins
        stale = time.time() - 3600
        os.utime(beat, (stale, stale))
        assert _run_healthcheck(beat) == 1

    def test_missing_heartbeat_is_unhealthy(self, tmp_path: Path) -> None:
        assert _run_healthcheck(tmp_path / "absent") == 1


def test_no_lan_address_is_hardcoded() -> None:
    """The repo is public, and a LAN IP is one deployment's, not everyone's."""
    text = _COMPOSE.read_text()
    for literal in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
        assert ipaddress.ip_address(literal).is_loopback, literal
    assert "host.docker.internal:${HOST_DOCKER_INTERNAL:-host-gateway}" in text
