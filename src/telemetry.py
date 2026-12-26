"""One structured log line per request, with where the time and resources went.

A handler opens a :class:`RequestEvent` with :func:`request`; code further down
(the downloader, delivery) adds to it through :func:`record` and :func:`note`
without the event being passed through every interface. The event lives in a
context variable, which ``asyncio`` tasks and ``asyncio.to_thread`` both copy,
so yt-dlp's progress hook in its worker thread sees the same event.

When the block ends the event is logged once as ``request {json}``.
``scripts/request_stats.py`` summarises those lines from the production log,
and ``scripts/bench.py`` collects the same events, through :func:`capture`,
into a benchmark result.

Outside a request every helper is a no-op, so code that records phases works
the same in tests and scripts that never open an event.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import resource
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

_current: contextvars.ContextVar[RequestEvent | None] = contextvars.ContextVar(
    "request_event", default=None
)


def _cpu_seconds(who: int) -> float:
    usage = resource.getrusage(who)
    return usage.ru_utime + usage.ru_stime


def _peak_rss_mb() -> float:
    # ru_maxrss is in KiB on Linux. A high-water mark for the whole process:
    # it only grows, so a request can raise it but never lower it.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def ytdlp_version() -> str | None:
    try:
        from yt_dlp.version import __version__
    except ImportError:  # pragma: no cover - yt-dlp is a hard dependency
        return None
    return str(__version__)


@dataclass
class RequestEvent:
    """What happened during one request. Seconds and bytes, never text a user sent."""

    command: str
    started: float = field(default_factory=time.monotonic)
    # Phase name -> seconds. A phase recorded twice (a playlist's tracks, a
    # retried attempt) adds up.
    phases: dict[str, float] = field(default_factory=dict)
    # Everything else: cache hit or miss, the send path, sizes, the outcome.
    fields: dict[str, Any] = field(default_factory=dict)
    _cpu_self: float = field(default_factory=lambda: _cpu_seconds(resource.RUSAGE_SELF))
    _cpu_children: float = field(
        default_factory=lambda: _cpu_seconds(resource.RUSAGE_CHILDREN)
    )

    def record(self, phase: str, seconds: float) -> None:
        self.phases[phase] = self.phases.get(phase, 0.0) + seconds

    def note(self, key: str, value: Any) -> None:
        self.fields[key] = value

    def add(self, key: str, amount: float) -> None:
        self.fields[key] = self.fields.get(key, 0) + amount

    def finish(self) -> dict[str, Any]:
        """The event as a JSON-ready dict, with totals measured now."""
        return {
            "command": self.command,
            **self.fields,
            "total_s": round(time.monotonic() - self.started, 3),
            "phases": {k: round(v, 3) for k, v in self.phases.items()},
            # Python's own CPU (the bot, yt-dlp's extraction, mutagen) and the
            # CPU of finished child processes (ffmpeg, deno). Process-wide, so
            # two overlapping requests each see the other's share.
            "cpu_self_s": round(_cpu_seconds(resource.RUSAGE_SELF) - self._cpu_self, 3),
            "cpu_children_s": round(
                _cpu_seconds(resource.RUSAGE_CHILDREN) - self._cpu_children, 3
            ),
            "peak_rss_mb": round(_peak_rss_mb(), 1),
            "ytdlp": ytdlp_version(),
        }


@contextlib.contextmanager
def capture(command: str, **fields: Any) -> Iterator[RequestEvent]:
    """Make an event current for the block and hand it over, without logging it.

    An exception escaping the block is noted as the outcome and re-raised. A
    block that sets no outcome of its own ends as ``ok``. Blocks nest: the
    event that was current before is again afterwards.
    """
    event = RequestEvent(command=command, fields=dict(fields))
    token = _current.set(event)
    try:
        yield event
    except BaseException as exc:
        event.fields.setdefault("outcome", f"exception:{type(exc).__name__}")
        raise
    finally:
        _current.reset(token)
        event.fields.setdefault("outcome", "ok")


@contextlib.contextmanager
def request(command: str, **fields: Any) -> Iterator[RequestEvent]:
    """:func:`capture` an event for one request and log it when the block ends."""
    event: RequestEvent | None = None
    try:
        with capture(command, **fields) as event:
            yield event
    finally:
        if event is not None:
            _log(event)


def _log(event: RequestEvent) -> None:
    try:
        logger.info("request %s", json.dumps(event.finish(), sort_keys=True))
    except Exception:  # telemetry must never break a request
        logger.warning("Could not log the request event", exc_info=True)


def current() -> RequestEvent | None:
    return _current.get()


def record(phase: str, seconds: float) -> None:
    """Add *seconds* to *phase* of the current request, if there is one."""
    event = _current.get()
    if event is not None:
        event.record(phase, seconds)


def note(key: str, value: Any) -> None:
    """Set *key* on the current request, if there is one."""
    event = _current.get()
    if event is not None:
        event.note(key, value)


def add(key: str, amount: float) -> None:
    """Add *amount* to the counter *key* on the current request, if there is one."""
    event = _current.get()
    if event is not None:
        event.add(key, amount)


@contextlib.contextmanager
def timed(phase: str) -> Iterator[None]:
    """Record how long the block took as *phase*, even when it raises."""
    start = time.monotonic()
    try:
        yield
    finally:
        record(phase, time.monotonic() - start)
