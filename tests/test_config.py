"""Tests for src/config.py - written FIRST (TDD RED phase)."""

import os
from pathlib import Path

import pytest
from pydantic import ValidationError


class TestConfigLoadsFromEnv:
    """test_config_loads_from_env: Settings loads with valid BOT_TOKEN."""

    def test_loads_with_required_token(self, monkeypatch):
        """Settings should load successfully when TELEGRAM_BOT_TOKEN is set."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABC-test-token")

        from src.config import Settings

        settings = Settings()
        assert settings.TELEGRAM_BOT_TOKEN == "123456:ABC-test-token"

    def test_token_value_is_exact(self, monkeypatch):
        """Token value should match exactly what was set in env."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "9876543:XYZ-another-token")

        from src.config import Settings

        settings = Settings()
        assert settings.TELEGRAM_BOT_TOKEN == "9876543:XYZ-another-token"


class TestConfigMissingTokenRaises:
    """test_config_missing_token_raises: ValidationError when TELEGRAM_BOT_TOKEN missing."""

    def test_raises_validation_error_without_token(self, monkeypatch):
        """Settings should raise ValidationError when TELEGRAM_BOT_TOKEN is absent."""
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

        from src.config import Settings

        with pytest.raises(ValidationError) as exc_info:
            Settings(_env_file=None)

        errors = exc_info.value.errors()
        field_names = [e["loc"][0] for e in errors]
        assert "TELEGRAM_BOT_TOKEN" in field_names

    def test_empty_string_token_raises(self, monkeypatch):
        """Settings should raise ValidationError when TELEGRAM_BOT_TOKEN is empty string."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")

        from src.config import Settings

        with pytest.raises(ValidationError):
            Settings()


class TestConfigDefaults:
    """test_config_defaults: CACHE_DIR, S3_ENABLED, MAX_FILE_SIZE_MB defaults are correct."""

    @pytest.fixture(autouse=True)
    def set_required_token(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")

    def test_cache_dir_default(self):
        """CACHE_DIR should default to Path('./cache')."""
        from src.config import Settings

        settings = Settings()
        assert settings.CACHE_DIR == Path("./cache")

    def test_s3_enabled_default_false(self):
        """S3_ENABLED should default to False."""
        from src.config import Settings

        settings = Settings()
        assert settings.S3_ENABLED is False

    def test_max_file_size_mb_default(self):
        """MAX_FILE_SIZE_MB should default to 2000."""
        from src.config import Settings

        settings = Settings()
        assert settings.MAX_FILE_SIZE_MB == 2000

    def test_cache_max_size_gb_default(self):
        """CACHE_MAX_SIZE_GB should default to 5.0."""
        from src.config import Settings

        settings = Settings()
        assert settings.CACHE_MAX_SIZE_GB == 5.0

    def test_allowed_user_ids_default_empty(self):
        """ALLOWED_USER_IDS should default to empty list."""
        from src.config import Settings

        settings = Settings()
        assert settings.ALLOWED_USER_IDS == []

    def test_log_level_default(self):
        """LOG_LEVEL should default to 'INFO'."""
        from src.config import Settings

        settings = Settings()
        assert settings.LOG_LEVEL == "INFO"

    def test_playlist_max_tracks_default(self):
        """PLAYLIST_MAX_TRACKS should default to 50."""
        from src.config import Settings

        settings = Settings()
        assert settings.PLAYLIST_MAX_TRACKS == 50

    def test_rate_limit_per_minute_default(self):
        """RATE_LIMIT_PER_MINUTE should default to 5."""
        from src.config import Settings

        settings = Settings()
        assert settings.RATE_LIMIT_PER_MINUTE == 5

    def test_aws_region_default(self):
        """AWS_REGION should default to 'us-east-1'."""
        from src.config import Settings

        settings = Settings()
        assert settings.AWS_REGION == "us-east-1"

    def test_telegram_local_server_url_default_none(self, monkeypatch):
        """TELEGRAM_LOCAL_SERVER_URL should default to None when not configured."""
        monkeypatch.delenv("TELEGRAM_LOCAL_SERVER_URL", raising=False)

        from src.config import Settings

        settings = Settings(_env_file=None)
        assert settings.TELEGRAM_LOCAL_SERVER_URL is None

    def test_s3_bucket_default_none(self):
        """S3_BUCKET should default to None."""
        from src.config import Settings

        settings = Settings()
        assert settings.S3_BUCKET is None

    def test_aws_access_key_default_none(self):
        """AWS_ACCESS_KEY_ID should default to None."""
        from src.config import Settings

        settings = Settings()
        assert settings.AWS_ACCESS_KEY_ID is None

    def test_aws_secret_key_default_none(self):
        """AWS_SECRET_ACCESS_KEY should default to None."""
        from src.config import Settings

        settings = Settings()
        assert settings.AWS_SECRET_ACCESS_KEY is None

    def test_chapter_pages_default_true(self):
        """Chapter pages are the default overflow rendering."""
        from src.config import Settings

        settings = Settings()
        assert settings.CHAPTER_PAGES_ENABLED is True


class TestConfigAllowedUsersParsed:
    """test_config_allowed_users_parsed: "123,456" string parses to [123, 456]."""

    @pytest.fixture(autouse=True)
    def set_required_token(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")

    def test_comma_separated_ids_parsed(self, monkeypatch):
        """ALLOWED_USER_IDS='123,456' should parse to [123, 456]."""
        monkeypatch.setenv("ALLOWED_USER_IDS", "123,456")

        from src.config import Settings

        settings = Settings()
        assert settings.ALLOWED_USER_IDS == [123, 456]

    def test_single_user_id_parsed(self, monkeypatch):
        """ALLOWED_USER_IDS='999' should parse to [999]."""
        monkeypatch.setenv("ALLOWED_USER_IDS", "999")

        from src.config import Settings

        settings = Settings()
        assert settings.ALLOWED_USER_IDS == [999]

    def test_three_user_ids_parsed(self, monkeypatch):
        """ALLOWED_USER_IDS='1,2,3' should parse to [1, 2, 3]."""
        monkeypatch.setenv("ALLOWED_USER_IDS", "1,2,3")

        from src.config import Settings

        settings = Settings()
        assert settings.ALLOWED_USER_IDS == [1, 2, 3]

    def test_empty_allowed_user_ids_is_empty_list(self, monkeypatch):
        """ALLOWED_USER_IDS='' should produce []."""
        monkeypatch.setenv("ALLOWED_USER_IDS", "")

        from src.config import Settings

        settings = Settings()
        assert settings.ALLOWED_USER_IDS == []

    def test_user_ids_are_integers(self, monkeypatch):
        """Parsed user IDs should be integers, not strings."""
        monkeypatch.setenv("ALLOWED_USER_IDS", "100,200")

        from src.config import Settings

        settings = Settings()
        assert all(isinstance(uid, int) for uid in settings.ALLOWED_USER_IDS)


_USER_ID_LIST_CASES = [
    ("ALLOWED_USER_IDS", "1,2", [1, 2]),
    ("ALLOWED_USER_IDS", "", []),
    ("TIMESTAMP_EDITOR_IDS", "7", [7]),
    ("TIMESTAMP_EDITOR_IDS", "[3, 4]", [3, 4]),
]


class TestUserIdListsParseTheSameFromEveryEnvSource:
    """A real env var and a line in the .env file give the same list.

    Regression: the comma-separated parser used to cover only real env vars, so
    ALLOWED_USER_IDS=1,2 or an empty ALLOWED_USER_IDS= in .env raised
    SettingsError and TIMESTAMP_EDITOR_IDS=7 in .env became [].
    """

    @pytest.fixture(autouse=True)
    def clear_list_vars(self, monkeypatch):
        monkeypatch.delenv("ALLOWED_USER_IDS", raising=False)
        monkeypatch.delenv("TIMESTAMP_EDITOR_IDS", raising=False)

    @pytest.mark.parametrize(("name", "raw", "expected"), _USER_ID_LIST_CASES)
    def test_real_env_var(self, monkeypatch, name, raw, expected):
        from src.config import Settings

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:dummy")
        monkeypatch.setenv(name, raw)

        settings = Settings(_env_file=None)
        assert getattr(settings, name) == expected

    @pytest.mark.parametrize(("name", "raw", "expected"), _USER_ID_LIST_CASES)
    def test_dotenv_file(self, tmp_path, name, raw, expected):
        from src.config import Settings

        env_file = tmp_path / ".env"
        env_file.write_text(f"TELEGRAM_BOT_TOKEN=123:dummy\n{name}={raw}\n")

        settings = Settings(_env_file=env_file)
        assert getattr(settings, name) == expected


class TestConfigOverrideFromEnv:
    """Settings values can be overridden via environment variables."""

    @pytest.fixture(autouse=True)
    def set_required_token(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")

    def test_cache_dir_can_be_overridden(self, monkeypatch):
        """CACHE_DIR env var should override the default."""
        monkeypatch.setenv("CACHE_DIR", "/tmp/my_cache")

        from src.config import Settings

        settings = Settings()
        assert settings.CACHE_DIR == Path("/tmp/my_cache")

    def test_s3_enabled_can_be_set_true(self, monkeypatch):
        """S3_ENABLED=true should set the flag to True."""
        monkeypatch.setenv("S3_ENABLED", "true")
        monkeypatch.setenv("S3_BUCKET", "my-bucket")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAIOSFODNN7EXAMPLE")
        monkeypatch.setenv(
            "AWS_SECRET_ACCESS_KEY", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        )

        from src.config import Settings

        settings = Settings()
        assert settings.S3_ENABLED is True

    def test_chapter_pages_can_be_disabled(self, monkeypatch):
        """CHAPTER_PAGES_ENABLED=false falls back to the legacy index."""
        monkeypatch.setenv("CHAPTER_PAGES_ENABLED", "false")

        from src.config import Settings

        settings = Settings()
        assert settings.CHAPTER_PAGES_ENABLED is False

    def test_local_server_url_can_be_set(self, monkeypatch):
        """TELEGRAM_LOCAL_SERVER_URL should accept a URL string."""
        monkeypatch.setenv("TELEGRAM_LOCAL_SERVER_URL", "http://localhost:8081")

        from src.config import Settings

        settings = Settings()
        assert settings.TELEGRAM_LOCAL_SERVER_URL == "http://localhost:8081"

    def test_max_file_size_can_be_overridden(self, monkeypatch):
        """MAX_FILE_SIZE_MB env var should override the default."""
        monkeypatch.setenv("MAX_FILE_SIZE_MB", "500")

        from src.config import Settings

        settings = Settings()
        assert settings.MAX_FILE_SIZE_MB == 500


def test_local_server_url_must_have_scheme(monkeypatch):
    """TELEGRAM_LOCAL_SERVER_URL without http/https scheme must raise."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("TELEGRAM_LOCAL_SERVER_URL", "localhost:8081")

    from src.config import Settings

    with pytest.raises((ValidationError, ValueError)):
        Settings()


def test_max_file_size_must_be_positive(monkeypatch):
    """MAX_FILE_SIZE_MB=0 would reject every download → must raise."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("MAX_FILE_SIZE_MB", "0")

    from src.config import Settings

    with pytest.raises((ValidationError, ValueError)):
        Settings()


def test_playlist_max_tracks_must_be_positive(monkeypatch):
    """PLAYLIST_MAX_TRACKS=0 would make every playlist look empty → must raise."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("PLAYLIST_MAX_TRACKS", "0")

    from src.config import Settings

    with pytest.raises((ValidationError, ValueError)):
        Settings()


def test_local_server_url_valid_http(monkeypatch):
    """TELEGRAM_LOCAL_SERVER_URL with http:// scheme must be accepted."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("TELEGRAM_LOCAL_SERVER_URL", "http://localhost:8081")

    from src.config import Settings

    s = Settings()
    assert s.TELEGRAM_LOCAL_SERVER_URL == "http://localhost:8081"


def test_local_server_url_valid_https(monkeypatch):
    """TELEGRAM_LOCAL_SERVER_URL with https:// scheme must be accepted."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("TELEGRAM_LOCAL_SERVER_URL", "https://bot-api.example.com")

    from src.config import Settings

    s = Settings()
    assert s.TELEGRAM_LOCAL_SERVER_URL == "https://bot-api.example.com"


def test_config_s3_enabled_without_bucket_raises(monkeypatch):
    """S3_ENABLED=true without S3_BUCKET must raise a validation error."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("S3_ENABLED", "true")
    monkeypatch.delenv("S3_BUCKET", raising=False)

    from src.config import Settings

    with pytest.raises((ValidationError, ValueError)):
        Settings()


def test_config_s3_enabled_without_aws_keys_accepted(monkeypatch):
    """S3_ENABLED=true with S3_BUCKET but no AWS keys should succeed.

    boto3 falls back to its credential chain (IAM roles, instance profiles, etc.)
    """
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("S3_ENABLED", "true")
    monkeypatch.setenv("S3_BUCKET", "my-bucket")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)

    from src.config import Settings

    s = Settings()
    assert s.S3_ENABLED is True
    assert s.S3_BUCKET == "my-bucket"
    assert s.AWS_ACCESS_KEY_ID is None


# ---------------------------------------------------------------------------
# PROXY_URL scheme validation
# ---------------------------------------------------------------------------


class TestProxyUrlValidation:
    def test_geo_proxy_is_optional_and_independent(self, monkeypatch):
        from src.config import Settings

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("GEO_PROXY_URL", "")
        assert Settings().GEO_PROXY_URL is None
        monkeypatch.setenv("GEO_PROXY_URL", "socks5://alternate.test:1080")
        settings = Settings()
        assert settings.GEO_PROXY_URL == "socks5://alternate.test:1080"
        assert settings.PROXY_URL is None
        monkeypatch.setenv("GEO_PROXY_URL", "ftp://alternate.test")
        with pytest.raises(ValidationError, match="GEO_PROXY_URL"):
            Settings()

    def test_proxy_url_socks5_accepted(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("PROXY_URL", "socks5://user:pass@host:1080")
        from src.config import Settings

        s = Settings()
        assert s.PROXY_URL == "socks5://user:pass@host:1080"

    def test_proxy_url_http_accepted(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("PROXY_URL", "http://proxy:8080")
        from src.config import Settings

        s = Settings()
        assert s.PROXY_URL == "http://proxy:8080"

    def test_proxy_url_https_accepted(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("PROXY_URL", "https://proxy:8443")
        from src.config import Settings

        s = Settings()
        assert s.PROXY_URL == "https://proxy:8443"

    def test_proxy_url_socks4_accepted(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("PROXY_URL", "socks4://host:1080")
        from src.config import Settings

        s = Settings()
        assert s.PROXY_URL == "socks4://host:1080"

    def test_proxy_url_invalid_scheme_rejected(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("PROXY_URL", "ftp://host:21")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_proxy_url_empty_string_becomes_none(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("PROXY_URL", "")
        from src.config import Settings

        s = Settings()
        assert s.PROXY_URL is None


class TestCookiesFileValidation:
    def test_cookies_file_empty_string_becomes_none(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("COOKIES_FILE", "")
        from src.config import Settings

        s = Settings()
        assert s.COOKIES_FILE is None

    def test_cookies_file_path_is_preserved(self, monkeypatch, tmp_path):
        cookies = tmp_path / "cookies.txt"
        cookies.write_text("# Netscape HTTP Cookie File\n")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("COOKIES_FILE", str(cookies))
        from src.config import Settings

        s = Settings()
        assert s.COOKIES_FILE == str(cookies)

    def test_a_cookies_file_yt_dlp_can_create_is_accepted(self, monkeypatch, tmp_path):
        """yt-dlp creates a missing jar on its first save, so this works today."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("COOKIES_FILE", str(tmp_path / "cookies.txt"))
        from src.config import Settings

        assert Settings().COOKIES_FILE == str(tmp_path / "cookies.txt")

    def test_a_missing_cookies_file_in_a_missing_dir_fails_naming_the_setting(
        self, monkeypatch, tmp_path
    ):
        """A typo used to reach yt-dlp, which skips the file without a word."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("COOKIES_FILE", str(tmp_path / "cahce" / "cookies.txt"))
        from src.config import Settings

        with pytest.raises(ValidationError, match="COOKIES_FILE .* does not exist"):
            Settings()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can write anything")
    def test_a_missing_cookies_file_in_a_read_only_dir_is_refused(
        self, monkeypatch, tmp_path
    ):
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("COOKIES_FILE", str(locked / "cookies.txt"))
        from src.config import Settings

        try:
            with pytest.raises(ValidationError, match="cannot create it"):
                Settings()
        finally:
            locked.chmod(0o700)

    def test_a_directory_is_not_a_cookies_file(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("COOKIES_FILE", str(tmp_path))
        from src.config import Settings

        with pytest.raises(ValidationError, match="COOKIES_FILE"):
            Settings()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can write anything")
    def test_a_read_only_cookies_file_is_refused(self, monkeypatch, tmp_path):
        """yt-dlp writes the jar back after every call, so read-only fails too."""
        cookies = tmp_path / "cookies.txt"
        cookies.write_text("# Netscape HTTP Cookie File\n")
        cookies.chmod(0o400)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("COOKIES_FILE", str(cookies))
        from src.config import Settings

        with pytest.raises(ValidationError, match="readable and writable"):
            Settings()


# ---------------------------------------------------------------------------
# Numeric field validators
# ---------------------------------------------------------------------------


class TestNumericValidators:
    @pytest.fixture(autouse=True)
    def set_required_token(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")

    def test_cache_max_size_gb_zero_rejected(self, monkeypatch):
        monkeypatch.setenv("CACHE_MAX_SIZE_GB", "0")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_cache_max_size_gb_negative_rejected(self, monkeypatch):
        monkeypatch.setenv("CACHE_MAX_SIZE_GB", "-1")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_cache_max_size_gb_positive_accepted(self, monkeypatch):
        monkeypatch.setenv("CACHE_MAX_SIZE_GB", "2.5")
        from src.config import Settings

        s = Settings()
        assert s.CACHE_MAX_SIZE_GB == 2.5

    def test_rate_limit_zero_rejected(self, monkeypatch):
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "0")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_rate_limit_negative_rejected(self, monkeypatch):
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "-5")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_rate_limit_positive_accepted(self, monkeypatch):
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "10")
        from src.config import Settings

        s = Settings()
        assert s.RATE_LIMIT_PER_MINUTE == 10

    def test_download_timeout_default(self):
        from src.config import Settings

        s = Settings()
        assert s.DOWNLOAD_TIMEOUT_SECONDS == 1800

    def test_download_timeout_zero_rejected(self, monkeypatch):
        monkeypatch.setenv("DOWNLOAD_TIMEOUT_SECONDS", "0")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_download_timeout_custom_accepted(self, monkeypatch):
        monkeypatch.setenv("DOWNLOAD_TIMEOUT_SECONDS", "900")
        from src.config import Settings

        s = Settings()
        assert s.DOWNLOAD_TIMEOUT_SECONDS == 900

    def test_tmp_max_age_too_low_rejected(self, monkeypatch):
        monkeypatch.setenv("TMP_MAX_AGE_SECONDS", "10")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_tmp_max_age_valid_accepted(self, monkeypatch):
        monkeypatch.setenv("TMP_MAX_AGE_SECONDS", "7200")
        from src.config import Settings

        s = Settings()
        assert s.TMP_MAX_AGE_SECONDS == 7200

    def test_tmp_cleanup_interval_too_low_rejected(self, monkeypatch):
        monkeypatch.setenv("TMP_CLEANUP_INTERVAL_SECONDS", "0")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_tmp_cleanup_interval_valid_accepted(self, monkeypatch):
        monkeypatch.setenv("TMP_CLEANUP_INTERVAL_SECONDS", "300")
        from src.config import Settings

        s = Settings()
        assert s.TMP_CLEANUP_INTERVAL_SECONDS == 300


class TestHeartbeatAndPoolConfig:
    """Connection-pool timeout and liveness-watchdog settings."""

    @pytest.fixture(autouse=True)
    def _set_token(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")

    def test_defaults(self):
        from src.config import Settings

        s = Settings()
        assert s.POOL_TIMEOUT_SECONDS == 20.0
        # The literals build_application used before they became settings.
        assert s.TELEGRAM_READ_TIMEOUT_SECONDS == 300.0
        assert s.TELEGRAM_WRITE_TIMEOUT_SECONDS == 300.0
        assert s.TELEGRAM_CONNECT_TIMEOUT_SECONDS == 30.0
        assert s.HEARTBEAT_INTERVAL_SECONDS == 30
        assert s.HEARTBEAT_PROBE_TIMEOUT_SECONDS == 20
        assert s.HEARTBEAT_MAX_FAILURES == 3

    def test_pool_timeout_must_be_positive(self, monkeypatch):
        monkeypatch.setenv("POOL_TIMEOUT_SECONDS", "0")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    @pytest.mark.parametrize(
        "name",
        [
            "TELEGRAM_READ_TIMEOUT_SECONDS",
            "TELEGRAM_WRITE_TIMEOUT_SECONDS",
            "TELEGRAM_CONNECT_TIMEOUT_SECONDS",
        ],
    )
    def test_telegram_timeouts_must_be_positive(self, monkeypatch, name):
        monkeypatch.setenv(name, "0")
        from src.config import Settings

        with pytest.raises(ValidationError, match=name):
            Settings()

    def test_heartbeat_interval_too_low_rejected(self, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_INTERVAL_SECONDS", "1")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_heartbeat_probe_timeout_too_low_rejected(self, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_PROBE_TIMEOUT_SECONDS", "0")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_heartbeat_max_failures_too_low_rejected(self, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_MAX_FAILURES", "0")
        from src.config import Settings

        with pytest.raises((ValidationError, ValueError)):
            Settings()

    def test_valid_overrides_accepted(self, monkeypatch):
        monkeypatch.setenv("POOL_TIMEOUT_SECONDS", "5.5")
        monkeypatch.setenv("HEARTBEAT_INTERVAL_SECONDS", "15")
        monkeypatch.setenv("HEARTBEAT_PROBE_TIMEOUT_SECONDS", "10")
        monkeypatch.setenv("HEARTBEAT_MAX_FAILURES", "5")
        from src.config import Settings

        s = Settings()
        assert s.POOL_TIMEOUT_SECONDS == 5.5
        assert s.HEARTBEAT_INTERVAL_SECONDS == 15
        assert s.HEARTBEAT_PROBE_TIMEOUT_SECONDS == 10
        assert s.HEARTBEAT_MAX_FAILURES == 5


class TestDerivedValues:
    """The units and directories the code reads, computed from what .env says."""

    @pytest.fixture(autouse=True)
    def _set_token(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")

    def _settings(self, **values):
        from src.config import Settings

        return Settings(_env_file=None, **values)

    def test_file_size_limit_in_bytes(self):
        assert self._settings(MAX_FILE_SIZE_MB=2000).max_file_size_bytes == (
            2000 * 1024 * 1024
        )

    def test_cache_budget_in_bytes_truncates_a_fractional_size(self):
        s = self._settings(CACHE_MAX_SIZE_GB=0.5)
        assert s.cache_max_size_bytes == 512 * 1024 * 1024
        assert isinstance(s.cache_max_size_bytes, int)

    def test_working_dirs_live_under_the_cache_dir(self, tmp_path):
        s = self._settings(CACHE_DIR=tmp_path)
        assert s.tmp_dir == tmp_path / "tmp"
        assert s.s3_tmp_dir == tmp_path / "s3_tmp"
        assert s.upload_links_dir == tmp_path / ".uploads"

    def test_derived_values_follow_an_override(self, tmp_path):
        """Properties, not fields frozen at load time."""
        s = self._settings(CACHE_DIR=tmp_path, MAX_FILE_SIZE_MB=1)
        s.CACHE_DIR = tmp_path / "elsewhere"
        s.MAX_FILE_SIZE_MB = 2
        assert s.tmp_dir == tmp_path / "elsewhere" / "tmp"
        assert s.max_file_size_bytes == 2 * 1024 * 1024


class TestDescribeValidationError:
    def test_names_the_setting_and_leaves_the_value_out(self, monkeypatch):
        from src.config import Settings, describe_validation_error

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")
        monkeypatch.setenv("PROXY_URL", "ftp://user:hunter2@proxy:21")

        with pytest.raises(ValidationError) as exc_info:
            Settings(_env_file=None)

        described = describe_validation_error(exc_info.value)
        assert described.startswith("PROXY_URL: ")
        assert "hunter2" not in described
        assert "hunter2" in str(exc_info.value), "the reason this helper exists"

    def test_a_cross_field_error_is_attributed_to_settings(self, monkeypatch):
        from src.config import Settings, describe_validation_error

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")
        monkeypatch.setenv("S3_ENABLED", "true")

        with pytest.raises(ValidationError) as exc_info:
            Settings(_env_file=None)

        assert describe_validation_error(exc_info.value).startswith(
            "settings: Value error, S3_BUCKET must be set"
        )
