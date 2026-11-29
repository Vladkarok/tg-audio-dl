"""The optional S3 tier behind the disk cache.

A RemoteTier, not a CacheBackend: CompositeCache is its only user, and it
stores the audio and its upstream chapters, nothing else. Uses the synchronous
``boto3`` client wrapped in ``asyncio.to_thread`` so that S3 I/O never blocks
the event loop. This pattern is also fully compatible with ``moto`` in tests.

All S3 errors are caught and logged; operations degrade gracefully (get →
None, put → nothing stored, exists → False, delete → False). Only probe raises.
"""

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import Callable
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

from src.chapter_types import Chapters
from src.utils.media_files import AUDIO_EXTENSIONS, validate_cache_key

logger = logging.getLogger(__name__)

_S3_KEY_PREFIX = "audio/"
_PROBE_KEY = f"{_S3_KEY_PREFIX}.probe-sentinel"

# The error codes that mean "no such object". HEAD answers a bare "404" (it has
# no body to carry a code); GET answers "NoSuchKey". Anything else is a real
# failure: a permissions problem or an outage, never an absence.
_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey"})


def _s3_key(video_id: str, suffix: str = ".m4a") -> str:
    return f"{_S3_KEY_PREFIX}{video_id}{suffix}"


def _chapters_key(video_id: str) -> str:
    """Where the upstream chapters live: next to the audio, same prefix.

    The same prefix keeps working under a bucket policy or lifecycle rule
    scoped to ``audio/*``. It cannot be mistaken for audio: the audio lookup
    only tries AUDIO_EXTENSIONS, and a cache key has no dots.
    """
    return _s3_key(video_id, ".chapters.json")


async def _run_blocking[**P, T](
    func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Run blocking work off the event loop.

    Kept as a small wrapper so tests can replace the thread offload strategy
    without patching ``asyncio`` globally.
    """
    return await asyncio.to_thread(func, *args, **kwargs)


class S3Cache:
    """S3-backed RemoteTier using boto3 wrapped with ``asyncio.to_thread``."""

    def __init__(self, bucket: str, region: str, local_tmp_dir: Path) -> None:
        self._bucket = bucket
        self._region = region
        self._local_tmp_dir = local_tmp_dir
        self._client = boto3.client("s3", region_name=region)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _find_s3_key(self, video_id: str) -> str | None:
        """Probe S3 for the first existing key across known audio extensions.

        Checks .m4a first (most common), then other formats. Returns the full
        S3 key or None if no object exists.
        """
        for ext in AUDIO_EXTENSIONS:
            key = _s3_key(video_id, ext)
            try:
                self._client.head_object(Bucket=self._bucket, Key=key)
                return key
            except ClientError as exc:
                if self._extract_error(exc)[0] in _NOT_FOUND_CODES:
                    continue
                # Unexpected error — stop probing
                raise
        return None

    @staticmethod
    def _extract_error(exc: ClientError) -> tuple[str, str]:
        """Extract error code and message from a ClientError."""
        error = exc.response.get("Error", {})
        return error.get("Code", ""), error.get("Message", "")

    # ------------------------------------------------------------------
    # Startup validation
    # ------------------------------------------------------------------

    async def probe(self) -> None:
        """Verify S3 credentials and object-level access. Raises on failure.

        Uses head_object on a known-absent sentinel key rather than
        head_bucket (which requires s3:ListBucket).  A 404 / NoSuchKey
        response confirms the client can reach the bucket and has object-
        level permissions; anything else (403 AccessDenied, network error,
        etc.) is re-raised so startup fails fast instead of silently
        degrading at runtime.  Works with least-privilege IAM policies that
        only grant GetObject/PutObject/DeleteObject/HeadObject.
        """

        def _check() -> None:
            try:
                self._client.head_object(Bucket=self._bucket, Key=_PROBE_KEY)
            except ClientError as exc:
                if self._extract_error(exc)[0] in _NOT_FOUND_CODES:
                    return  # bucket reachable; key simply doesn't exist
                raise  # 403 AccessDenied or unexpected error

        await _run_blocking(_check)

    # ------------------------------------------------------------------
    # RemoteTier interface
    # ------------------------------------------------------------------

    async def get(self, video_id: str) -> Path | None:
        """Download object from S3 to local_tmp_dir; return path or None."""
        validate_cache_key(video_id)

        def _download() -> Path | None:
            key = self._find_s3_key(video_id)
            if key is None:
                return None
            # Derive local extension from the discovered S3 key.
            # Use a unique temp name to prevent concurrent get() calls for
            # the same video_id from overwriting each other's partial download.
            suffix = Path(key).suffix
            tmp_name = f"{video_id}_{uuid.uuid4().hex[:8]}{suffix}"
            local_path = self._local_tmp_dir / tmp_name
            self._client.download_file(self._bucket, key, str(local_path))
            return local_path

        try:
            return await _run_blocking(_download)
        except ClientError as exc:
            code, msg = self._extract_error(exc)
            if code in _NOT_FOUND_CODES:
                return None
            logger.warning(
                "S3Cache.get failed for %s: code=%s msg=%s", video_id, code, msg
            )
            return None
        except Exception:
            logger.warning("S3Cache.get failed for %s", video_id, exc_info=True)
            return None

    async def put(self, video_id: str, file_path: Path) -> None:
        """Upload a copy of *file_path* to S3, preserving its extension."""
        validate_cache_key(video_id)
        key = _s3_key(video_id, file_path.suffix)

        def _upload() -> None:
            # Probe for stale variant *before* upload so the lookup sees
            # the old extension, not the new one (which has higher priority
            # and would shadow the old key in _find_s3_key).
            old_key = self._find_s3_key(video_id)
            # New audio, so chapters stored for the old one no longer apply.
            # A /redownload whose S3 delete failed leaves them behind, and a
            # new download that reports no chapters would never overwrite
            # them; a later restore would attach them to the new edit. They
            # go before the upload, so a crash in between leaves "no
            # chapters", which /refresh fetches again, rather than the old
            # edit's. S3 answers a delete of a missing key with success, so
            # a failure here is real; the audio is uploaded regardless.
            try:
                self._client.delete_object(
                    Bucket=self._bucket, Key=_chapters_key(video_id)
                )
            except ClientError:
                logger.warning(
                    "S3Cache.put could not drop old chapters for %s",
                    video_id,
                    exc_info=True,
                )
            # Upload first, then delete the old variant: there is always at
            # least one valid object (no availability gap for concurrent get).
            self._client.upload_file(str(file_path), self._bucket, key)
            if old_key is not None and old_key != key:
                with contextlib.suppress(ClientError):
                    self._client.delete_object(Bucket=self._bucket, Key=old_key)

        try:
            await _run_blocking(_upload)
        except ClientError as exc:
            code, msg = self._extract_error(exc)
            logger.warning(
                "S3Cache.put failed for %s: code=%s msg=%s", video_id, code, msg
            )
        except Exception:
            logger.warning("S3Cache.put failed for %s", video_id, exc_info=True)

    async def exists(self, video_id: str) -> bool:
        validate_cache_key(video_id)

        def _probe() -> bool:
            return self._find_s3_key(video_id) is not None

        try:
            return await _run_blocking(_probe)
        except ClientError as exc:
            code, msg = self._extract_error(exc)
            logger.warning(
                "S3Cache.exists failed for %s: code=%s msg=%s", video_id, code, msg
            )
            return False
        except Exception:
            logger.warning("S3Cache.exists failed for %s", video_id, exc_info=True)
            return False

    async def delete(self, video_id: str) -> bool:
        """Delete the audio and its chapters; True only if *definitely* gone.

        :meth:`exists` folds S3 errors into "does not exist". That is fine for
        the read paths, but a caller about to destroy irreplaceable local data
        on the strength of "S3 no longer has it" has to be able to tell a real
        absence from an outage. Only a delete that raised nothing counts.
        """
        validate_cache_key(video_id)

        def _delete() -> None:
            key = self._find_s3_key(video_id)
            if key is not None:
                self._client.delete_object(Bucket=self._bucket, Key=key)
            # Deleting a key that is not there succeeds, so no lookup first.
            self._client.delete_object(Bucket=self._bucket, Key=_chapters_key(video_id))

        try:
            await _run_blocking(_delete)
        except ClientError as exc:
            code, msg = self._extract_error(exc)
            logger.warning(
                "S3Cache.delete failed for %s: code=%s msg=%s", video_id, code, msg
            )
            return False
        except Exception:
            logger.warning("S3Cache.delete failed for %s", video_id, exc_info=True)
            return False
        return True

    async def get_chapters(self, video_id: str) -> Chapters | None:
        """Return the upstream chapters stored with the audio, or None.

        None for audio uploaded before chapters were stored here, as well as
        for an unreadable object or an outage: the track is then sent without
        chapters, exactly as it was before this was stored at all.
        """
        validate_cache_key(video_id)

        def _download() -> bytes:
            response = self._client.get_object(
                Bucket=self._bucket, Key=_chapters_key(video_id)
            )
            body: bytes = response["Body"].read()
            return body

        try:
            data = json.loads(await _run_blocking(_download))
            return tuple((int(start), str(title)) for start, title in data)
        except ClientError as exc:
            code, msg = self._extract_error(exc)
            if code not in _NOT_FOUND_CODES:
                logger.warning(
                    "S3Cache.get_chapters failed for %s: code=%s msg=%s",
                    video_id,
                    code,
                    msg,
                )
            return None
        except Exception:
            logger.warning(
                "S3Cache.get_chapters failed for %s", video_id, exc_info=True
            )
            return None

    async def store_chapters(self, video_id: str, chapters: Chapters) -> None:
        """Store upstream chapters next to the audio, best effort.

        The same JSON as the disk sidecar. Upstream chapters are what yt-dlp
        reported, the same for every bot instance, so unlike a file_id they
        can be shared through the bucket.
        """
        validate_cache_key(video_id)
        body = json.dumps(list(chapters)).encode()

        def _upload() -> None:
            self._client.put_object(
                Bucket=self._bucket,
                Key=_chapters_key(video_id),
                Body=body,
                ContentType="application/json",
            )

        try:
            await _run_blocking(_upload)
        except ClientError as exc:
            code, msg = self._extract_error(exc)
            logger.warning(
                "S3Cache.store_chapters failed for %s: code=%s msg=%s",
                video_id,
                code,
                msg,
            )
        except Exception:
            logger.warning(
                "S3Cache.store_chapters failed for %s", video_id, exc_info=True
            )
