"""Shared test doubles."""

from __future__ import annotations

import contextlib
import itertools
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from src.cache.base import CacheBackend
from src.cache.memory import InMemoryCache
from src.chapter_types import Chapters

_CACHE_METHODS = tuple(
    name
    for name, value in vars(CacheBackend).items()
    if callable(value) and not name.startswith("_")
)


def spy_cache(cache: InMemoryCache | None = None) -> InMemoryCache:
    """A real InMemoryCache whose interface methods are recording AsyncMocks.

    Each method still runs the real implementation (``wraps``), so a method a
    test did not stub behaves like an empty cache. Tests can still replace one
    method with their own AsyncMock, and assert on calls as before.
    """
    cache = cache if cache is not None else InMemoryCache()
    for name in _CACHE_METHODS:
        setattr(cache, name, AsyncMock(wraps=getattr(cache, name)))
    return cache


class FakeRemoteTier:
    """A RemoteTier holding objects in a dict, standing in for S3Cache.

    ``get`` writes a fresh temp copy each time, like S3Cache's download, so a
    test can tell the tier's copy from the one on disk. Set ``reachable`` to
    False to simulate an outage: reads miss, ``delete`` cannot confirm and
    ``probe`` raises.
    """

    def __init__(self, tmp_dir: Path) -> None:
        self._tmp_dir = tmp_dir
        self._objects: dict[str, tuple[str, bytes]] = {}
        self._chapters: dict[str, Chapters] = {}
        self._copies = itertools.count()
        self.reachable = True

    async def probe(self) -> None:
        if not self.reachable:
            raise ConnectionError("remote tier unreachable")

    async def get(self, video_id: str) -> Path | None:
        if not self.reachable or video_id not in self._objects:
            return None
        suffix, data = self._objects[video_id]
        self._tmp_dir.mkdir(parents=True, exist_ok=True)
        path = self._tmp_dir / f"{video_id}_{next(self._copies)}{suffix}"
        path.write_bytes(data)
        return path

    async def exists(self, video_id: str) -> bool:
        return self.reachable and video_id in self._objects

    async def put(self, video_id: str, file_path: Path) -> None:
        if self.reachable:
            self._objects[video_id] = (file_path.suffix, file_path.read_bytes())
            self._chapters.pop(video_id, None)

    async def delete(self, video_id: str) -> bool:
        if not self.reachable:
            return False
        self._objects.pop(video_id, None)
        self._chapters.pop(video_id, None)
        return True

    async def get_chapters(self, video_id: str) -> Chapters | None:
        return self._chapters.get(video_id) if self.reachable else None

    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        if self.reachable:
            self._chapters[video_id] = tuple(chapters)


class FakeYtdlp:
    """Stands in for the ``yt_dlp.YoutubeDL`` class, and writes files like it.

    Each ``extract_info`` call takes the next of *outcomes*, and the last one
    repeats: an info dict is returned, an exception is raised. A download
    writes only where its own ``outtmpl`` points: the audio (*ext* None writes
    none) and *sidecars*, or a ``.part`` file before an exception. A
    ``download=False`` call writes nothing. *events* go to the progress hooks.
    """

    def __init__(
        self,
        *outcomes: dict[str, Any] | Exception,
        ext: str | None = ".m4a",
        data: bytes = b"x" * 1024,
        sidecars: tuple[str, ...] = (),
        events: tuple[dict[str, Any], ...] = (),
    ) -> None:
        self._outcomes = list(outcomes)
        self._ext = ext
        self._data = data
        self._sidecars = sidecars
        self._events = events
        # The options of every YoutubeDL built, and each call's (url, download).
        self.opts: list[dict[str, Any]] = []
        self.calls: list[tuple[str, bool]] = []

    @property
    def dirs(self) -> list[Path]:
        """The directory each download was told to write into."""
        return [Path(o["outtmpl"]).parent for o in self.opts if "outtmpl" in o]

    @contextlib.contextmanager
    def __call__(self, opts: dict[str, Any]) -> Iterator[SimpleNamespace]:
        self.opts.append(opts)

        def extract_info(url: str, download: bool = True) -> dict[str, Any]:  # noqa: FBT001, FBT002
            self.calls.append((url, download))
            outcome = (
                self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
            )
            if download:
                self._write(opts, outcome)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        yield SimpleNamespace(extract_info=extract_info)

    def _write(self, opts: dict[str, Any], outcome: dict[str, Any] | Exception) -> None:
        out_dir = Path(opts["outtmpl"]).parent
        for event in self._events:
            for hook in opts["progress_hooks"]:
                hook(event)
        if isinstance(outcome, Exception):
            (out_dir / "interrupted.m4a.part").write_bytes(b"partial")
            return
        for suffix in self._sidecars:
            (out_dir / f"{outcome['id']}{suffix}").write_bytes(b"sidecar")
        if self._ext is not None:
            (out_dir / f"{outcome['id']}{self._ext}").write_bytes(self._data)
