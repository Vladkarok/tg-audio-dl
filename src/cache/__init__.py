"""Cache layer: CompositeCache and create_cache factory."""

import logging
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
]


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
        # Not reentrant: none of the three calls another.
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

    async def _restore_chapters(self, video_id: str) -> None:
        """Bring the upstream chapters back with audio restored from S3.

        LRU dropped the disk sidecar together with the audio. A sidecar that
        is still there is at least as new as the S3 copy (both are written
        together, disk first), so it wins. Audio uploaded before chapters were
        stored in S3 has none there, and comes back without them as before.
        """
        try:
            if await self.disk.get_chapters(video_id) is not None:
                return
            chapters = await self.s3.get_chapters(video_id)
            if chapters is not None:
                await self.disk.store_chapters(video_id, chapters)
        except Exception:
            logger.warning(
                "CompositeCache: could not restore chapters for %s",
                video_id,
                exc_info=True,
            )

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
        """The disk sidecar, or S3's copy while the audio is only in S3.

        /chapters and /refresh read chapters without fetching the audio, so a
        track LRU dropped from disk would otherwise read as having none. The S3
        copy is not written to disk here (see get). With the audio on disk, a
        missing sidecar means no chapters, and S3 is not asked.
        """
        chapters = await self.disk.get_chapters(video_id)
        if chapters is not None or await self.disk.exists(video_id):
            return chapters
        try:
            return await self.s3.get_chapters(video_id)
        except Exception:
            logger.warning(
                "CompositeCache: could not read S3 chapters for %s",
                video_id,
                exc_info=True,
            )
            return None

    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        """Disk, then a copy in S3 for when LRU drops the disk sidecar.

        The S3 copy is best effort: a failure costs the chapters only if the
        audio is later evicted and restored from S3, which is what happened to
        every track before the copy existed.
        """
        await self.disk.store_chapters(video_id, chapters)
        try:
            await self.s3.store_chapters(video_id, chapters)
        except Exception as exc:
            logger.warning(
                "CompositeCache: S3 chapters store failed for %s (non-fatal): %s",
                video_id,
                exc,
            )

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
