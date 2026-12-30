"""Tests for src/cache/s3.py — Phase 3.

Uses moto to mock AWS S3 so no real credentials are needed.
"""

from pathlib import Path
from unittest.mock import MagicMock

import boto3
import botocore.exceptions
import pytest
from moto import mock_aws

from src.cache import CompositeCache
from src.cache.disk import DiskCache
from src.cache.s3 import S3Cache
from src.utils.media_files import AUDIO_EXTENSIONS, InvalidCacheKeyError

BUCKET = "test-audio-bucket"
REGION = "us-east-1"


@pytest.fixture
def source_file(tmp_path: Path) -> Path:
    f = tmp_path / "source.m4a"
    f.write_bytes(b"fake_audio_bytes_1234")
    return f


@pytest.fixture
def local_tmp(tmp_path: Path) -> Path:
    d = tmp_path / "s3_tmp"
    d.mkdir()
    return d


@pytest.fixture(autouse=True)
def aws_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide fake AWS credentials so moto does not complain."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)


def _make_bucket() -> boto3.client:
    """Create a moto-mocked bucket and return the client."""
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket=BUCKET)
    return s3


# ---------------------------------------------------------------------------
# put / get / exists / evict / total_size_bytes
# Helper: each test starts its own mock_aws context to avoid
# issues with pytest-asyncio + moto decorator interaction.
# ---------------------------------------------------------------------------


class TestS3CachePutGetExistsEvict:
    async def test_s3_put_uploads_to_bucket(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        with mock_aws():
            s3_client = _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)

            await cache.put("dQw4w9WgXcQ", source_file)

            response = s3_client.get_object(Bucket=BUCKET, Key="audio/dQw4w9WgXcQ.m4a")
            assert response["Body"].read() == source_file.read_bytes()

    async def test_s3_get_downloads_from_bucket(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)

            await cache.put("dQw4w9WgXcQ", source_file)
            result = await cache.get("dQw4w9WgXcQ")

            assert result is not None
            assert result.exists()
            assert result.read_bytes() == source_file.read_bytes()

    @pytest.mark.parametrize("ext", AUDIO_EXTENSIONS)
    async def test_s3_finds_every_audio_extension(
        self, local_tmp: Path, tmp_path: Path, ext: str
    ) -> None:
        """S3 can only HEAD names it can guess, so the shared list is all it tries."""
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            src = tmp_path / f"upload{ext}"
            src.write_bytes(b"audio")

            await cache.put("dQw4w9WgXcQ", src)
            result = await cache.get("dQw4w9WgXcQ")

            assert result is not None and result.suffix == ext

    async def test_s3_get_returns_none_for_missing(self, local_tmp: Path) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)

            result = await cache.get("missingVidX")
            assert result is None

    async def test_s3_exists_true(self, local_tmp: Path, source_file: Path) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)

            await cache.put("dQw4w9WgXcQ", source_file)
            assert await cache.exists("dQw4w9WgXcQ") is True

    async def test_s3_exists_false(self, local_tmp: Path) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)

            assert await cache.exists("missingVidX") is False

    async def test_s3_evict_deletes_object(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)

            await cache.put("dQw4w9WgXcQ", source_file)
            assert await cache.delete("dQw4w9WgXcQ") is True
            assert await cache.exists("dQw4w9WgXcQ") is False

    async def test_s3_delete_of_a_missing_object_is_confirmed(
        self, local_tmp: Path
    ) -> None:
        """Nothing there is as gone as it gets."""
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            assert await cache.delete("missingVidX") is True


class TestS3CacheChapters:
    """Upstream chapters live next to the audio, so a restore can bring them back."""

    CHAPTERS = ((0, "Intro"), (95, "Verse"))

    async def test_round_trip(self, local_tmp: Path) -> None:
        with mock_aws():
            s3_client = _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)

            await cache.store_chapters("dQw4w9WgXcQ", self.CHAPTERS)

            assert await cache.get_chapters("dQw4w9WgXcQ") == self.CHAPTERS
            obj = s3_client.get_object(
                Bucket=BUCKET, Key="audio/dQw4w9WgXcQ.chapters.json"
            )
            assert obj["ContentType"] == "application/json"

    async def test_audio_stored_before_chapters_were_has_none(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            await cache.put("dQw4w9WgXcQ", source_file)

            assert await cache.get_chapters("dQw4w9WgXcQ") is None

    async def test_an_unreadable_object_reads_as_none(self, local_tmp: Path) -> None:
        with mock_aws():
            s3_client = _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            s3_client.put_object(
                Bucket=BUCKET, Key="audio/dQw4w9WgXcQ.chapters.json", Body=b"{trunc"
            )

            assert await cache.get_chapters("dQw4w9WgXcQ") is None

    async def test_chapters_alone_are_not_audio(self, local_tmp: Path) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            await cache.store_chapters("dQw4w9WgXcQ", self.CHAPTERS)

            assert await cache.exists("dQw4w9WgXcQ") is False
            assert await cache.get("dQw4w9WgXcQ") is None

    async def test_delete_removes_them_with_the_audio(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            await cache.put("dQw4w9WgXcQ", source_file)
            await cache.store_chapters("dQw4w9WgXcQ", self.CHAPTERS)

            assert await cache.delete("dQw4w9WgXcQ") is True

            assert await cache.get_chapters("dQw4w9WgXcQ") is None

    async def test_composite_restores_them_through_real_s3(
        self, local_tmp: Path, tmp_path: Path
    ) -> None:
        """End to end: store, lose the disk copy to LRU, restore from S3."""
        with mock_aws():
            _make_bucket()
            s3 = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            disk = DiskCache(tmp_path / "disk", max_size_bytes=150)
            cache = CompositeCache(disk=disk, s3=s3)
            for vid in ("AAAAAAAAAAA", "BBBBBBBBBBB"):
                src = tmp_path / f"{vid}.m4a"
                src.write_bytes(b"X" * 100)
                await cache.put(vid, src)
                await cache.store_chapters(vid, self.CHAPTERS)
            assert await disk.exists("AAAAAAAAAAA") is False

            assert await cache.get("AAAAAAAAAAA") is not None
            assert await cache.get_chapters("AAAAAAAAAAA") == self.CHAPTERS

    async def test_new_audio_drops_the_old_chapters(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            await cache.put("dQw4w9WgXcQ", source_file)
            await cache.store_chapters("dQw4w9WgXcQ", self.CHAPTERS)

            await cache.put("dQw4w9WgXcQ", source_file)

            assert await cache.get_chapters("dQw4w9WgXcQ") is None

    async def test_old_chapters_go_before_the_new_audio_arrives(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        """A crash between the two calls must leave no chapters, not stale ones."""
        cache, mock_client = _make_cache_with_mock_client(local_tmp)

        await cache.put("dQw4w9WgXcQ", source_file)

        calls = [
            (name, kwargs.get("Key"))
            for name, _args, kwargs in mock_client.method_calls
            if name in ("delete_object", "upload_file")
        ]
        chapters_delete = calls.index(
            ("delete_object", "audio/dQw4w9WgXcQ.chapters.json")
        )
        assert chapters_delete < calls.index(("upload_file", None))

    async def test_a_failed_chapters_delete_still_uploads_the_audio(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.delete_object.side_effect = _make_client_error("500")

        await cache.put("dQw4w9WgXcQ", source_file)

        mock_client.upload_file.assert_called_once()

    async def test_a_failed_store_does_not_raise(self, local_tmp: Path) -> None:
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.put_object.side_effect = _make_client_error("403")
        await cache.store_chapters("dQw4w9WgXcQ", self.CHAPTERS)  # must not raise

    async def test_an_outage_is_distinct_from_a_missing_object(
        self, local_tmp: Path
    ) -> None:
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.get_object.side_effect = _make_client_error("503")
        with pytest.raises(botocore.exceptions.ClientError):
            await cache.get_chapters("dQw4w9WgXcQ")

    async def test_an_unconfirmed_chapters_delete_is_unconfirmed(
        self, local_tmp: Path
    ) -> None:
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.delete_object.side_effect = [None, _make_client_error("500")]
        assert await cache.delete("dQw4w9WgXcQ") is False


# ---------------------------------------------------------------------------
# Graceful error handling
# ---------------------------------------------------------------------------


def _make_client_error(code: str) -> botocore.exceptions.ClientError:
    return botocore.exceptions.ClientError(
        {"Error": {"Code": code, "Message": "test"}}, "TestOp"
    )


def _make_cache_with_mock_client(local_tmp: Path) -> tuple[S3Cache, MagicMock]:
    """Create an S3Cache with a mock _client, using mock_aws for construction."""
    with mock_aws():
        _make_bucket()
        cache = S3Cache(bucket="bucket", region=REGION, local_tmp_dir=local_tmp)
    mock_client = MagicMock()
    cache._client = mock_client
    return cache, mock_client


class TestS3CacheValidatesVideoId:
    """S3Cache rejects invalid video_id values before touching S3."""

    async def test_s3_rejects_invalid_video_id_get(self, local_tmp: Path) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            with pytest.raises(InvalidCacheKeyError):
                await cache.get("../evil")

    async def test_s3_rejects_invalid_video_id_put(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            with pytest.raises(InvalidCacheKeyError):
                await cache.put("../evil", source_file)

    async def test_s3_rejects_invalid_video_id_exists(self, local_tmp: Path) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            with pytest.raises(InvalidCacheKeyError):
                await cache.exists("has/slash")

    async def test_s3_rejects_invalid_video_id_delete(self, local_tmp: Path) -> None:
        with mock_aws():
            _make_bucket()
            cache = S3Cache(bucket=BUCKET, region=REGION, local_tmp_dir=local_tmp)
            with pytest.raises(InvalidCacheKeyError):
                await cache.delete("a" * 65)


class TestS3CacheGracefulErrors:
    async def test_s3_get_graceful_on_error(self, local_tmp: Path) -> None:
        """Generic Exception in get() → returns None."""
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.download_file.side_effect = Exception("network error")
        result = await cache.get("dQw4w9WgXcQ")
        assert result is None

    async def test_s3_get_client_error_non_404(self, local_tmp: Path) -> None:
        """Non-404 ClientError in get() → warning logged, returns None."""
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.download_file.side_effect = _make_client_error("403")
        result = await cache.get("dQw4w9WgXcQ")
        assert result is None

    async def test_s3_put_graceful_on_error(
        self, local_tmp: Path, source_file: Path
    ) -> None:
        """If S3 upload fails, put() logs a warning but does not raise."""
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.upload_file.side_effect = Exception("upload error")
        await cache.put("dQw4w9WgXcQ", source_file)  # must not raise
        assert source_file.exists(), "put uploads a copy; the file stays"

    async def test_s3_exists_client_error_non_404(self, local_tmp: Path) -> None:
        """Non-404 ClientError in exists() → warning logged, returns False."""
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.head_object.side_effect = _make_client_error("403")
        result = await cache.exists("dQw4w9WgXcQ")
        assert result is False

    async def test_s3_exists_generic_error(self, local_tmp: Path) -> None:
        """Generic Exception in exists() → returns False."""
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.head_object.side_effect = Exception("boom")
        result = await cache.exists("dQw4w9WgXcQ")
        assert result is False

    async def test_s3_delete_failure_is_reported_not_raised(
        self, local_tmp: Path
    ) -> None:
        """A failed delete must not read as "gone": evict keys off it."""
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.delete_object.side_effect = Exception("delete failed")
        assert await cache.delete("dQw4w9WgXcQ") is False

    async def test_s3_delete_unconfirmed_when_the_lookup_fails(
        self, local_tmp: Path
    ) -> None:
        cache, mock_client = _make_cache_with_mock_client(local_tmp)
        mock_client.head_object.side_effect = _make_client_error("403")
        assert await cache.delete("dQw4w9WgXcQ") is False
