"""Cache layer: CompositeCache and create_cache factory."""

import contextlib
import logging
from collections.abc import AsyncIterator
from contextvars import ContextVar
from pathlib import Path

from src.cache.base import CacheBackend, Eviction, RemoteTier
from src.cache.disk import DiskCache
from src.cache.s3 import S3Cache
from src.chapter_types import Chapters
from src.config import Settings
from src.utils.keyed_lock import KeyedLock

logger = logging.getLogger(__name__)

__all__ = [
    "CacheBackend",
    "CompositeCache",
    "DiskCache",
    "Eviction",
    "RemoteTier",
    "S3Cache",
    "create_cache",
    "request_files",
]


# A request may read tags, resend by file_id, or exit before it uploads.
# Release any temporary audio on all those paths, including cancellation.
_request_files: ContextVar[set[Path] | None] = ContextVar("request_files", default=None)


@contextlib.asynccontextmanager
async def request_files() -> AsyncIterator[None]:
    files: set[Path] = set()
    token = _request_files.set(files)
    try:
        yield
    finally:
        _request_files.reset(token)
        for path in files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "Could not remove temporary audio %s", path, exc_info=True
                )


class CompositeCache(CacheBackend):
    """Two-tier cache: disk (L1) + a RemoteTier, in production S3 (L2).

    * get  — disk first; on miss fall back to S3 and backfill disk, keeping
      the sidecars still there.
    * put  — write to disk AND S3 (S3 failure is non-fatal).
    * exists — disk first, then S3.
    * evict  — both layers; hand-entered chapters only once S3 confirms.
    * probe — S3's, so a bad bucket or credentials fail the startup.
    * total_size_bytes — the disk tier, the one the size budget governs.
    * upstream chapters — disk, and a copy in S3 that a backfill restores.
    * file_ids and hand-entered chapters — disk only.

    The second tier is still called ``s3`` because src/main.py reads
    ``cache.s3`` today.
    """

    def __init__(self, disk: DiskCache, s3: RemoteTier) -> None:
        self.disk = disk
        self.s3 = s3
        # What changes a track's audio, one at a time per video_id: a backfill,
        # a put or an evict. Two misses must not both download it from S3, and
        # a backfill must not put back the old audio after a put or an evict.
        # Chapter writes and restores share this lock with audio changes.
        self._key_locks = KeyedLock()

    async def get(self, video_id: str) -> Path | None:
        # L1: disk
        path = await self.disk.get(video_id)
        if path is not None:
            return path

        # L2: S3, one backfill at a time per video_id.
        async with self._key_locks.hold(video_id):
            # Re-check disk: a backfill or a put may have finished meanwhile.
            path = await self.disk.get(video_id)
            if path is not None:
                return path

            path = await self.s3.get(video_id)
            if path is not None:
                files = _request_files.get()
                if files is not None:
                    files.add(path)  # unique S3 temp path, never the disk destination
                try:
                    path = await self.disk.restore(video_id, path)
                except Exception as exc:
                    logger.warning(
                        "CompositeCache: disk backfill failed for %s: %s",
                        video_id,
                        exc,
                    )
                    # Usually still the S3 temp copy, which can be sent. A restore
                    # that failed after moving it leaves nothing to send.
                    if not path.exists():
                        return None
                else:
                    # Only next to audio that made it to disk: LRU walks audio
                    # files, so a sidecar with nothing beside it stays forever.
                    await self._restore_chapters(video_id)

        return path

    async def _restore_chapters(self, video_id: str) -> Chapters | None:
        """Called under the key lock. Leave a retry marker only on failure."""
        try:
            local = await self.disk.get_chapters(video_id)
            if local is not None:
                return local
            pending = self.disk.pending_chapters(video_id)
            pending.touch()
            chapters = await self.s3.get_chapters(video_id)
            # LRU for another key can evict this audio during the GET.
            if chapters is not None and await self.disk.exists(video_id):
                await self.disk.store_chapters(video_id, chapters)
            pending.unlink(missing_ok=True)
            return chapters
        except Exception:
            logger.warning("Could not restore chapters for %s", video_id, exc_info=True)
            return None

    async def put(self, video_id: str, file_path: Path) -> Path:
        async with self._key_locks.hold(video_id):
            # Always write to disk first — this is our authoritative return value.
            disk_path = await self.disk.put(video_id, file_path)

            # Best-effort S3 upload — failure must not crash the bot.
            # Use disk_path (not file_path) because disk.put may have renamed it.
            try:
                await self.s3.put(video_id, disk_path)
            except Exception as exc:
                logger.warning(
                    "CompositeCache: S3 put failed for %s (non-fatal): %s",
                    video_id,
                    exc,
                )

        return disk_path

    async def exists(self, video_id: str) -> bool:
        if await self.disk.exists(video_id):
            return True
        return await self.s3.exists(video_id)

    async def probe(self) -> None:
        await self.s3.probe()

    async def evict(self, video_id: str) -> Eviction:
        # S3 first, and only drop hand-entered chapters once the S3 copy is
        # confirmed gone. They cannot be re-fetched from anywhere, so destroying
        # them while an old copy of the audio survives in S3 turns a partial
        # reset into a one-way loss. delete() reports the difference between a
        # real deletion and an outage; exists() cannot, because it answers "no"
        # for both.
        async with self._key_locks.hold(video_id):
            if not await self.s3.delete(video_id):
                logger.warning(
                    "CompositeCache: could not confirm S3 eviction of %s — keeping "
                    "hand-entered chapters",
                    video_id,
                )
                await self.disk.evict_audio(video_id)
                return Eviction.PARTIAL
            return await self.disk.evict(video_id)

    async def total_size_bytes(self) -> int:
        """The disk tier only: the budget LRU enforces is a disk budget.

        S3 has no budget, and summing it needs a bucket listing nothing
        else does.
        """
        return await self.disk.total_size_bytes()

    async def get_file_id(self, video_id: str) -> str | None:
        """Delegate to disk cache (file_ids are local to this bot instance)."""
        return await self.disk.get_file_id(video_id)

    async def store_file_id(self, video_id: str, file_id: str) -> None:
        """Delegate to disk cache (file_ids are local to this bot instance)."""
        await self.disk.store_file_id(video_id, file_id)

    async def get_chapters(self, video_id: str) -> Chapters | None:
        async with self._key_locks.hold(video_id):
            chapters = await self.disk.get_chapters(video_id)
            if chapters is not None:
                return chapters
            if await self.disk.exists(video_id):
                # A fresh download with no chapters must never pick up an
                # older remote sidecar. Retry only an interrupted restore.
                if self.disk.pending_chapters(video_id).exists():
                    return await self._restore_chapters(video_id)
                return None
            try:
                return await self.s3.get_chapters(video_id)
            except Exception:
                logger.warning(
                    "Could not read S3 chapters for %s", video_id, exc_info=True
                )
                return None

    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        async with self._key_locks.hold(video_id):
            await self.disk.store_chapters(video_id, chapters)
            self.disk.pending_chapters(video_id).unlink(missing_ok=True)
            await self._replicate_chapters(video_id, chapters)

    async def sync_chapters(self, video_id: str) -> None:
        """Copy legacy disk chapters on /refresh, using the latest disk set."""
        async with self._key_locks.hold(video_id):
            chapters = await self.disk.get_chapters(video_id)
            if chapters is not None:
                await self._replicate_chapters(video_id, chapters)

    async def _replicate_chapters(self, video_id: str, chapters: Chapters) -> None:
        try:
            await self.s3.store_chapters(video_id, chapters)
        except Exception:
            logger.warning("Could not copy chapters for %s", video_id, exc_info=True)

    async def find_by_file_id(self, file_id: str) -> str | None:
        """Delegate to disk cache (file_ids are local to this bot instance)."""
        return await self.disk.find_by_file_id(file_id)

    # Hand-entered chapters stay on disk. LRU never drops them, so audio
    # restored from S3 finds them where they were; a copy in S3 would only add
    # a second place a partial reset has to reason about.
    async def get_manual_chapters(self, video_id: str) -> Chapters | None:
        return await self.disk.get_manual_chapters(video_id)

    async def store_manual_chapters(self, video_id: str, chapters: Chapters) -> None:
        await self.disk.store_manual_chapters(video_id, chapters)

    async def delete_manual_chapters(self, video_id: str) -> bool:
        return await self.disk.delete_manual_chapters(video_id)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def create_cache(settings: Settings) -> CacheBackend:
    """Return the appropriate CacheBackend based on *settings*.

    * ``S3_ENABLED=False``  →  :class:`DiskCache`
    * ``S3_ENABLED=True``   →  :class:`CompositeCache` (disk + S3)
    """
    disk = DiskCache(
        cache_dir=settings.CACHE_DIR,
        max_size_bytes=settings.cache_max_size_bytes,
    )

    if not settings.S3_ENABLED:
        return disk

    if settings.S3_BUCKET is None:
        raise RuntimeError("S3_BUCKET must be set when S3_ENABLED=True")
    settings.s3_tmp_dir.mkdir(parents=True, exist_ok=True)
    s3 = S3Cache(
        bucket=settings.S3_BUCKET,
        region=settings.AWS_REGION,
        local_tmp_dir=settings.s3_tmp_dir,
    )
    return CompositeCache(disk=disk, s3=s3)
