"""Local filesystem LRU cache backend."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import shutil
import time
import uuid
from pathlib import Path

import aiofiles

from src.cache.base import CacheBackend, EntryTooLargeError, Eviction
from src.chapter_types import Chapters
from src.utils.media_files import (
    AUDIO_EXTENSIONS,
    is_cache_key,
    validate_audio_file,
    validate_cache_key,
)

CHUNK_SIZE = 256 * 1024  # 256 KB
# Telegram file_ids are Base64-encoded and may contain A-Z, a-z, 0-9, _, -, =, .
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_\-.=]{1,512}$")

# Sidecar suffixes dropped when LRU evicts the audio they belong to.
# ``.chapters.manual.json`` is deliberately NOT here: upstream chapters can be
# re-fetched from yt-dlp at any time, but hand-entered ones cannot be recovered
# from anywhere, so they outlive the audio and are reused when it is downloaded
# again. They are removed only by an explicit evict() (i.e. /redownload).
# evict_audio(), LRU eviction and a put of fresh audio drop exactly these.
_SIDECAR_SUFFIXES = frozenset((".fid", ".chapters.json", ".chapters.pending"))

# Schema version of the manual chapters sidecar envelope.
_MANUAL_CHAPTERS_VERSION = 1

logger = logging.getLogger(__name__)


class DiskCache(CacheBackend):
    """File-system backed cache with LRU eviction.

    Files are stored as ``{cache_dir}/{video_id}.{ext}`` where ext is the
    actual audio format (m4a, opus, webm, etc.).
    Access time (atime) is used to track LRU order.
    """

    def __init__(self, cache_dir: Path, max_size_bytes: int) -> None:
        self.cache_dir = cache_dir
        self._cache_root = cache_dir.resolve()
        self.max_size_bytes = max_size_bytes
        self._lock = asyncio.Lock()
        # Cross-device staging files currently being written, kept out of
        # _list_audio_files so LRU cannot count or delete an active copy.
        # Orphaned staging files from an earlier crash are not in this set
        # and are still reaped by LRU.
        self._staging: set[Path] = set()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _locate_audio(self, video_id: str) -> Path | None:
        """Find an existing cached audio file for *video_id*, any extension."""
        for ext in AUDIO_EXTENSIONS:
            candidate = self.cache_dir / f"{video_id}{ext}"
            # Guard against symlinks that escape the cache directory.
            if candidate.exists() and candidate.resolve().is_relative_to(
                self._cache_root
            ):
                return candidate
        return None

    def _fid_path(self, video_id: str) -> Path:
        return self.cache_dir / f"{video_id}.fid"

    def _chapters_path(self, video_id: str) -> Path:
        return self.cache_dir / f"{video_id}.chapters.json"

    def _manual_chapters_path(self, video_id: str) -> Path:
        return self.cache_dir / f"{video_id}.chapters.manual.json"

    @staticmethod
    def _atomic_write_text(path: Path, text: str) -> None:
        """Write *text* to *path* via a temp file + rename.

        A crash midway through a plain write leaves a truncated file that then
        parses as "no chapters", silently losing data that has no other copy.
        """
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(text)
            os.replace(tmp, path)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            raise

    def _ensure_cache_dir(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _list_audio_files(self) -> list[Path]:
        """Return all cached audio files (any supported extension)."""
        if not self.cache_dir.exists():
            return []
        result: list[Path] = []
        for ext in AUDIO_EXTENSIONS:
            result.extend(
                p for p in self.cache_dir.glob(f"*{ext}") if p not in self._staging
            )
        return result

    # ------------------------------------------------------------------
    # CacheBackend interface
    # ------------------------------------------------------------------

    async def get(self, video_id: str) -> Path | None:
        """Return cached path and update access time, or None if missing."""
        validate_cache_key(video_id)
        path = self._locate_audio(video_id)
        if path is None:
            return None
        # Update atime for LRU tracking
        os.utime(path, None)
        return path

    async def put(self, video_id: str, file_path: Path) -> Path:
        """Store fresh audio, dropping the sidecars of whatever it replaces."""
        return await self._store(video_id, file_path, fresh=True)

    async def restore(self, video_id: str, file_path: Path) -> Path:
        """Store another copy of the audio this cache already knew.

        For CompositeCache's backfill from S3. The sidecars still on disk
        describe this same audio, so unlike put it leaves them alone.
        """
        return await self._store(video_id, file_path, fresh=False)

    async def _store(self, video_id: str, file_path: Path, *, fresh: bool) -> Path:
        """Move or copy *file_path* into cache; trigger LRU eviction if needed.

        The returned path preserves the extension of *file_path*, and it
        exists: the new file is never a candidate for the eviction its own put
        triggers. A file larger than the whole budget is refused up front with
        EntryTooLargeError, because no eviction could make room for it.
        """
        validate_cache_key(video_id)
        validate_audio_file(file_path)
        size = file_path.stat().st_size
        if size > self.max_size_bytes:
            raise EntryTooLargeError(size, self.max_size_bytes)
        self._ensure_cache_dir()
        dest = self.cache_dir / f"{video_id}{file_path.suffix}"

        # Remember any existing variant with a different extension so we
        # can remove it *after* the new write succeeds (avoids cache loss
        # if the write fails due to ENOSPC, EACCES, etc.).
        old = self._locate_audio(video_id)
        stale = old if old is not None and old.suffix != file_path.suffix else None

        # Try atomic replace first (same filesystem); fall back to chunked copy.
        # os.replace() atomically overwrites the destination on both POSIX and
        # Windows — unlike os.rename() which raises FileExistsError on Windows
        # when the destination already exists.
        try:
            os.replace(file_path, dest)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            await self._copy_into_place(file_path, dest)

        # The new file is in place. No await until its old sidecars are gone,
        # so nobody can read them as if they belonged to it.
        if fresh:
            try:
                self._drop_sidecars(video_id)
            except OSError:
                logger.warning(
                    "DiskCache: could not drop the old sidecars of %s",
                    video_id,
                    exc_info=True,
                )

        # Now the stale variant can go too.
        if stale is not None:
            with contextlib.suppress(OSError):
                stale.unlink()

        # From here on the file has moved, so raising would hand the caller
        # back a source path that is gone. Eviction is only about the budget;
        # its failure must not undo a store that succeeded.
        with contextlib.suppress(OSError):
            # Stored counts as used. A long download keeps the atime it was
            # created with, older than entries read while it ran, and would be
            # the next put's first victim.
            os.utime(dest, None)
        try:
            await self.evict_lru_if_needed(keep=dest)
        except Exception:
            logger.warning(
                "DiskCache: LRU eviction failed after storing %s",
                dest.name,
                exc_info=True,
            )
        if not dest.exists():
            # Only another put's eviction, landing while this one waited for
            # its turn to evict, can get here.
            raise FileNotFoundError(f"{dest} was evicted while it was stored")
        return dest

    async def _copy_into_place(self, file_path: Path, dest: Path) -> None:
        """Move *file_path* to *dest* across filesystems.

        The copy goes to a temp file first, so an interrupted one never
        truncates the audio already at *dest*. The temp file keeps the audio
        suffix: one left by a crash counts towards the budget, and LRU evicts it.
        """
        tmp = self.cache_dir / f".tmp-{dest.stem}-{uuid.uuid4().hex}{dest.suffix}"
        self._staging.add(tmp)
        try:
            async with (
                aiofiles.open(file_path, "rb") as src_f,
                aiofiles.open(tmp, "wb") as dst_f,
            ):
                while chunk := await src_f.read(CHUNK_SIZE):
                    await dst_f.write(chunk)
            os.replace(tmp, dest)
        except BaseException:  # cancellation included
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        finally:
            self._staging.discard(tmp)
        with contextlib.suppress(OSError):
            file_path.unlink()

    async def exists(self, video_id: str) -> bool:
        validate_cache_key(video_id)
        return self._locate_audio(video_id) is not None

    async def evict(self, video_id: str) -> Eviction:
        """Remove the audio and every sidecar, hand-entered chapters included.

        Explicit eviction is the /redownload "clean reset" path: the upstream
        audio may be a different edit now, so hand-entered timestamps for the
        old one must not be silently reattached to it.
        """
        await self.evict_audio(video_id)
        with contextlib.suppress(FileNotFoundError):
            self._manual_chapters_path(video_id).unlink()
        return Eviction.COMPLETE

    async def evict_audio(self, video_id: str) -> None:
        """Remove the audio and the sidecars that go with it, as LRU does.

        Hand-entered chapters are kept. CompositeCache uses this when it cannot
        confirm the remote copy is gone, so they are still there when that copy
        is restored.
        """
        validate_cache_key(video_id)
        path = self._locate_audio(video_id)
        if path is not None:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        self._drop_sidecars(video_id)

    def _drop_sidecars(self, video_id: str) -> None:
        """Delete the sidecars that go with the audio.

        One that cannot be deleted does not keep the others: every one is
        tried, then the last failure is raised.
        """
        failure: OSError | None = None
        for suffix in _SIDECAR_SUFFIXES:
            try:
                (self.cache_dir / f"{video_id}{suffix}").unlink(missing_ok=True)
            except OSError as exc:
                failure = exc
        if failure is not None:
            raise failure

    async def probe(self) -> None:
        """Nothing to check: the directory is created on the first write."""

    async def get_file_id(self, video_id: str) -> str | None:
        """Return stored Telegram file_id or None if not stored."""
        validate_cache_key(video_id)
        path = self._fid_path(video_id)
        if not path.exists():
            return None
        return path.read_text().strip()

    async def store_file_id(self, video_id: str, file_id: str) -> None:
        """Persist a Telegram file_id for the given video_id."""
        validate_cache_key(video_id)
        if not _FILE_ID_RE.fullmatch(file_id):
            logger.warning("store_file_id: invalid file_id %r, skipping", file_id)
            return
        self._ensure_cache_dir()
        self._fid_path(video_id).write_text(file_id)

    async def find_by_file_id(self, file_id: str) -> str | None:
        """Return the video_id a stored Telegram file_id belongs to, or None.

        Scans the ``.fid`` sidecars. The cache holds at most a few hundred
        entries and this runs once per /timestamps reply, so a reverse index
        would be extra state to keep in sync for no measurable gain.

        Only the most recent file_id per track is stored, so a reply to an
        older message (one sent before a /redownload replaced the sidecar) does
        not resolve. Callers report that and ask for the URL instead, which is
        why this returns None rather than guessing.
        """
        if not _FILE_ID_RE.fullmatch(file_id) or not self.cache_dir.exists():
            return None
        matches: list[str] = []
        for path in self.cache_dir.glob("*.fid"):
            try:
                if path.read_text().strip() != file_id:
                    continue
            except OSError:
                continue
            candidate = path.name[: -len(".fid")]
            if is_cache_key(candidate):
                matches.append(candidate)

        if len(matches) > 1:
            # Two tracks claiming one file_id means the sidecars disagree with
            # Telegram. Guessing would write chapters onto the wrong track.
            logger.warning(
                "find_by_file_id: %d video_ids share one file_id (%s)",
                len(matches),
                ", ".join(sorted(matches)),
            )
            return None
        return matches[0] if matches else None

    def pending_chapters(self, video_id: str) -> Path:
        """Restore marker tied to this audio, dropped on replacement or LRU."""
        validate_cache_key(video_id)
        return self.cache_dir / f"{video_id}.chapters.pending"

    async def get_chapters(self, video_id: str) -> Chapters | None:
        """Return cached chapters from JSON sidecar, or None."""
        validate_cache_key(video_id)
        path = self._chapters_path(video_id)
        if not path.exists():
            return None
        try:
            text = path.read_text()
            data = json.loads(text)
            return tuple((int(s), str(t)) for s, t in data)
        except Exception:
            logger.debug("Could not read chapters for %s", video_id, exc_info=True)
            return None

    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        """Persist chapters as a JSON sidecar file."""
        validate_cache_key(video_id)
        self._ensure_cache_dir()
        data = json.dumps(list(chapters))
        self._atomic_write_text(self._chapters_path(video_id), data)

    async def get_manual_chapters(self, video_id: str) -> Chapters | None:
        """Return hand-entered chapters, or None when none are stored.

        An empty tuple is a valid stored value (an intentional "no chapters"
        override) and is distinct from None.
        """
        validate_cache_key(video_id)
        path = self._manual_chapters_path(video_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
            return tuple((int(s), str(t)) for s, t in data["chapters"])
        except Exception:
            logger.warning(
                "Could not read manual chapters for %s", video_id, exc_info=True
            )
            return None

    async def store_manual_chapters(self, video_id: str, chapters: Chapters) -> None:
        """Persist hand-entered chapters, replacing any previous set."""
        validate_cache_key(video_id)
        self._ensure_cache_dir()
        data = json.dumps(
            {
                "version": _MANUAL_CHAPTERS_VERSION,
                "updated_at": int(time.time()),
                "chapters": list(chapters),
            }
        )
        self._atomic_write_text(self._manual_chapters_path(video_id), data)

    async def delete_manual_chapters(self, video_id: str) -> bool:
        """Remove hand-entered chapters. Returns True if any were stored."""
        validate_cache_key(video_id)
        try:
            self._manual_chapters_path(video_id).unlink()
        except FileNotFoundError:
            return False
        return True

    async def total_size_bytes(self) -> int:
        paths = self._list_audio_files()
        total = 0
        for p in paths:
            try:
                stat = p.stat()
                total += stat.st_size
            except FileNotFoundError:
                pass
        return total

    # ------------------------------------------------------------------
    # LRU eviction
    # ------------------------------------------------------------------

    async def evict_lru_if_needed(self, *, keep: Path | None = None) -> None:
        """Delete oldest-accessed files until total size is within budget.

        *keep* is never deleted: it is the file the calling put just stored
        and is about to return. put refuses anything larger than the budget,
        so evicting everything else always gets under it.
        """
        async with self._lock:
            total = await self.total_size_bytes()
            if total <= self.max_size_bytes:
                return

            # Collect (atime, path) for all cached audio files
            paths = self._list_audio_files()
            stats: list[tuple[float, Path]] = []
            for p in paths:
                try:
                    stat = p.stat()
                    stats.append((stat.st_atime, p))
                except FileNotFoundError:
                    pass

            # Oldest first
            stats.sort(key=lambda x: x[0])

            for _atime, path in stats:
                if total <= self.max_size_bytes:
                    break
                if path == keep:
                    continue
                try:
                    size = path.stat().st_size
                    path.unlink()
                    total -= size
                    logger.info("DiskCache: evicted %s (LRU)", path.name)
                    self._drop_sidecars(path.stem)
                except FileNotFoundError:
                    pass


# ---------------------------------------------------------------------------
# Stale tmp cleanup
# ---------------------------------------------------------------------------


def _newest_mtime(path: Path) -> float:
    """Return the most recent mtime of *path* and, for a dir, its descendants.

    A directory's own mtime only changes when entries are added/removed/renamed,
    not when an existing file inside it is appended to. A lingering yt-dlp worker
    streaming into a long-lived ``.part`` could therefore look stale by the dir's
    mtime alone. Walking the tree and taking the newest child mtime ensures an
    actively-written dir is never reaped mid-download.
    """
    newest = path.stat().st_mtime
    if path.is_dir():
        for child in path.rglob("*"):
            with contextlib.suppress(OSError):
                newest = max(newest, child.stat().st_mtime)
    return newest


async def cleanup_stale_tmp(tmp_dir: Path, max_age_seconds: float) -> int:
    """Delete entries in *tmp_dir* older than *max_age_seconds*. Returns count.

    Removes both stale files and stale subdirectories. The latter reaps
    orphaned per-download ``.dl-*`` dirs (see
    :class:`src.downloader.client.AudioDownloader`) left behind when a timed-out
    yt-dlp worker thread keeps writing after its coroutine was abandoned. A dir
    is only removed once *nothing inside it* has been touched within the age
    window (see :func:`_newest_mtime`), so an in-flight download is never reaped.
    """
    if not tmp_dir.exists():
        return 0
    now = time.time()
    deleted = 0
    for entry in tmp_dir.iterdir():
        try:
            is_dir = entry.is_dir()
            age_ref = _newest_mtime(entry) if is_dir else entry.stat().st_mtime
            if now - age_ref <= max_age_seconds:
                continue
            if is_dir:
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()
            deleted += 1
            logger.debug("cleanup_stale_tmp: removed %s", entry.name)
        except FileNotFoundError:
            pass
    if deleted:
        logger.info("cleanup_stale_tmp: removed %d stale entr(ies)", deleted)
    return deleted
