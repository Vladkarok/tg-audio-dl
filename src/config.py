import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from pydantic import ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# The user-id list settings are comma-separated ("1,2"), not JSON. NoDecode
# stops pydantic-settings from JSON-decoding them in every env source (real
# environment variables and the .env file alike); parse_allowed_user_ids
# below turns the raw string into a list.
_UserIdList = Annotated[list[int], NoDecode]

_MIB = 1024 * 1024
_GIB = 1024 * _MIB


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    TELEGRAM_BOT_TOKEN: str
    TELEGRAM_LOCAL_SERVER_URL: str | None = None

    CACHE_DIR: Path = Path("./cache")
    CACHE_MAX_SIZE_GB: float = 5.0

    S3_ENABLED: bool = False
    S3_BUCKET: str | None = None
    AWS_ACCESS_KEY_ID: str | None = None
    AWS_SECRET_ACCESS_KEY: str | None = None
    AWS_REGION: str = "us-east-1"

    PROXY_URL: str | None = None
    GEO_PROXY_URL: str | None = None
    COOKIES_FILE: str | None = None

    MAX_FILE_SIZE_MB: int = 2000
    ALLOWED_USER_IDS: _UserIdList = []
    # Who may write hand-entered chapter timestamps with /timestamps. Unlike
    # ALLOWED_USER_IDS (empty = everyone), this one is fail-closed: empty means
    # nobody can edit. Manual chapters are stored per video_id and shown to
    # every user who requests that track, so write access is not something to
    # hand out by default.
    TIMESTAMP_EDITOR_IDS: _UserIdList = []
    LOG_LEVEL: str = "INFO"
    PLAYLIST_MAX_TRACKS: int = 50
    RATE_LIMIT_PER_MINUTE: int = 5
    DOWNLOAD_TIMEOUT_SECONDS: int = 1800
    TMP_MAX_AGE_SECONDS: int = 3600
    TMP_CLEANUP_INTERVAL_SECONDS: int = 900
    # Chapter overflow rendering. When True (default), tracks whose chapter list
    # overflows the 1024-char caption are sent as paginated chapter pages with
    # inline navigation buttons, and the /chapters command is available. Set to
    # False to fall back to the legacy multi-message chapter index.
    CHAPTER_PAGES_ENABLED: bool = True
    # Try YouTube without its player JS first: about 3.5 s faster per new
    # track. Falls back on its own; false turns the shortcut off entirely.
    YOUTUBE_SKIP_PLAYER_JS: bool = True

    # Telegram Bot API HTTP timeouts: the defaults for every call the bot
    # makes, next to the pool timeout below so all four live in one place.
    # Sending audio overrides read/write with its own, in bot/delivery.py.
    TELEGRAM_READ_TIMEOUT_SECONDS: float = 300.0
    TELEGRAM_WRITE_TIMEOUT_SECONDS: float = 300.0
    TELEGRAM_CONNECT_TIMEOUT_SECONDS: float = 30.0
    # Telegram HTTPX connection pool: how long a request waits for a free
    # connection before failing instead of blocking forever.
    POOL_TIMEOUT_SECONDS: float = 20.0

    # Liveness watchdog. The bot periodically proves it can reach Telegram
    # (getMe) and refreshes a heartbeat file the Docker healthcheck reads.
    # After this many consecutive failures it force-exits so the container
    # restart policy can recover a wedged event loop / exhausted pool.
    HEARTBEAT_INTERVAL_SECONDS: int = 30
    HEARTBEAT_PROBE_TIMEOUT_SECONDS: int = 20
    HEARTBEAT_MAX_FAILURES: int = 3

    # Derived values. Settings holds what an operator writes in .env; the code
    # wants bytes and directories. Converting here, once, means a call site
    # cannot get a unit wrong and a new setting adds a property rather than
    # another conversion at each place that reads it.

    @property
    def max_file_size_bytes(self) -> int:
        """MAX_FILE_SIZE_MB in bytes, a megabyte being 1024 * 1024."""
        return self.MAX_FILE_SIZE_MB * _MIB

    @property
    def cache_max_size_bytes(self) -> int:
        """CACHE_MAX_SIZE_GB in bytes (GiB); truncated, since it is a budget."""
        return int(self.CACHE_MAX_SIZE_GB * _GIB)

    @property
    def tmp_dir(self) -> Path:
        """Where downloads are written before they are moved into the cache."""
        return self.CACHE_DIR / "tmp"

    @property
    def s3_tmp_dir(self) -> Path:
        """Where tracks fetched from S3 land before the disk cache adopts them."""
        return self.CACHE_DIR / "s3_tmp"

    @property
    def upload_links_dir(self) -> Path:
        """The per-send hardlinks bot/delivery.py makes (its _UPLOAD_LINK_DIR).

        delivery builds the same directory from the track's parent, which is
        CACHE_DIR; the name has to stay in step with it.
        """
        return self.CACHE_DIR / ".uploads"

    @field_validator(
        "TELEGRAM_LOCAL_SERVER_URL",
        "PROXY_URL",
        "GEO_PROXY_URL",
        "S3_BUCKET",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "COOKIES_FILE",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @field_validator("ALLOWED_USER_IDS", "TIMESTAMP_EDITOR_IDS", mode="before")
    @classmethod
    def parse_allowed_user_ids(cls, v: Any) -> list[int]:
        if v is None or v == "":
            return []
        if isinstance(v, str):
            stripped = v.strip()
            if stripped == "":
                return []
            # Handle JSON array syntax: [] or [123, 456]
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, list):
                        return [int(uid) for uid in parsed]
                except json.JSONDecodeError, ValueError:
                    pass
            return [int(uid.strip()) for uid in stripped.split(",") if uid.strip()]
        if isinstance(v, list):
            return [int(uid) for uid in v]
        return []

    @field_validator("CACHE_MAX_SIZE_GB")
    @classmethod
    def validate_cache_max_size(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("CACHE_MAX_SIZE_GB must be positive")
        return v

    @field_validator("RATE_LIMIT_PER_MINUTE")
    @classmethod
    def validate_rate_limit(cls, v: int) -> int:
        if v < 1:
            raise ValueError("RATE_LIMIT_PER_MINUTE must be at least 1")
        return v

    @field_validator("MAX_FILE_SIZE_MB")
    @classmethod
    def validate_max_file_size(cls, v: int) -> int:
        if v < 1:
            raise ValueError("MAX_FILE_SIZE_MB must be at least 1")
        return v

    @field_validator("PLAYLIST_MAX_TRACKS")
    @classmethod
    def validate_playlist_max_tracks(cls, v: int) -> int:
        if v < 1:
            raise ValueError("PLAYLIST_MAX_TRACKS must be at least 1")
        return v

    @field_validator("DOWNLOAD_TIMEOUT_SECONDS")
    @classmethod
    def validate_download_timeout(cls, v: int) -> int:
        if v < 1:
            raise ValueError("DOWNLOAD_TIMEOUT_SECONDS must be at least 1")
        return v

    @field_validator("TMP_MAX_AGE_SECONDS")
    @classmethod
    def validate_tmp_max_age(cls, v: int) -> int:
        if v < 60:
            raise ValueError("TMP_MAX_AGE_SECONDS must be at least 60")
        return v

    @field_validator("TMP_CLEANUP_INTERVAL_SECONDS")
    @classmethod
    def validate_tmp_cleanup_interval(cls, v: int) -> int:
        if v < 60:
            raise ValueError("TMP_CLEANUP_INTERVAL_SECONDS must be at least 60")
        return v

    @field_validator(
        "TELEGRAM_READ_TIMEOUT_SECONDS",
        "TELEGRAM_WRITE_TIMEOUT_SECONDS",
        "TELEGRAM_CONNECT_TIMEOUT_SECONDS",
        "POOL_TIMEOUT_SECONDS",
    )
    @classmethod
    def validate_http_timeout(cls, v: float, info: ValidationInfo) -> float:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive")
        return v

    @field_validator("HEARTBEAT_INTERVAL_SECONDS")
    @classmethod
    def validate_heartbeat_interval(cls, v: int) -> int:
        if v < 5:
            raise ValueError("HEARTBEAT_INTERVAL_SECONDS must be at least 5")
        return v

    @field_validator("HEARTBEAT_PROBE_TIMEOUT_SECONDS")
    @classmethod
    def validate_heartbeat_probe_timeout(cls, v: int) -> int:
        if v < 1:
            raise ValueError("HEARTBEAT_PROBE_TIMEOUT_SECONDS must be at least 1")
        return v

    @field_validator("HEARTBEAT_MAX_FAILURES")
    @classmethod
    def validate_heartbeat_max_failures(cls, v: int) -> int:
        if v < 1:
            raise ValueError("HEARTBEAT_MAX_FAILURES must be at least 1")
        return v

    @field_validator("LOG_LEVEL")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = v.upper()
        if upper not in valid:
            raise ValueError(f"LOG_LEVEL must be one of {valid}")
        return upper

    @field_validator("TELEGRAM_LOCAL_SERVER_URL")
    @classmethod
    def validate_local_server_url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not v.startswith(("http://", "https://")):
            raise ValueError(
                "TELEGRAM_LOCAL_SERVER_URL must start with http:// or https://"
            )
        return v

    @field_validator("PROXY_URL", "GEO_PROXY_URL")
    @classmethod
    def validate_proxy_url(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is None:
            return v
        valid_schemes = ("http://", "https://", "socks4://", "socks5://")
        if not v.startswith(valid_schemes):
            raise ValueError(
                f"{info.field_name} must start with http://, https://, socks4://, or socks5://"
            )
        return v

    @field_validator("COOKIES_FILE")
    @classmethod
    def validate_cookies_file(cls, v: str | None) -> str | None:
        """Refuse to start on a cookies file yt-dlp cannot use.

        yt-dlp skips a cookies file it cannot read without a word, then
        writes the jar back to that path when each call ends. Under the
        read-only container that write fails, so a typo here fails every
        download, forever, with an error that never names this setting.

        A file that does not exist yet is fine when its directory is
        writable: yt-dlp creates it on the first save.
        """
        if v is None:
            return v
        path = Path(v)
        if path.exists():
            if not path.is_file():
                raise ValueError(f"COOKIES_FILE {v} is not a file")
            if not os.access(path, os.R_OK | os.W_OK):
                raise ValueError(
                    f"COOKIES_FILE {v} must be readable and writable by the bot: "
                    "yt-dlp rewrites it after every call"
                )
            return v
        parent = path.parent
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            raise ValueError(
                f"COOKIES_FILE {v} does not exist, and the bot cannot create it "
                f"in {parent}: yt-dlp writes the jar there after every call"
            )
        return v

    @field_validator("TELEGRAM_BOT_TOKEN")
    @classmethod
    def validate_bot_token(cls, v: str) -> str:
        if not v or v.strip() == "":
            raise ValueError("TELEGRAM_BOT_TOKEN must be set to a real token")
        return v

    @model_validator(mode="after")
    def validate_s3_config(self) -> Settings:
        if self.S3_ENABLED and not self.S3_BUCKET:
            raise ValueError("S3_BUCKET must be set when S3_ENABLED=True")
        # AWS keys are optional — boto3 falls back to its credential chain
        # (IAM roles, instance profiles, env vars, ~/.aws/credentials, etc.)
        return self

    @model_validator(mode="after")
    def validate_tmp_age_vs_timeout(self) -> Settings:
        if self.TMP_MAX_AGE_SECONDS <= self.DOWNLOAD_TIMEOUT_SECONDS:
            raise ValueError(
                f"TMP_MAX_AGE_SECONDS ({self.TMP_MAX_AGE_SECONDS}) must be greater "
                f"than DOWNLOAD_TIMEOUT_SECONDS ({self.DOWNLOAD_TIMEOUT_SECONDS}) "
                "to avoid deleting files that are still being downloaded"
            )
        return self


def describe_validation_error(exc: ValidationError) -> str:
    """Name each invalid setting and what is wrong with it, on one line.

    Not ``str(exc)``, which quotes every input value: PROXY_URL carries the
    proxy's credentials, and a malformed token is still the token. Whatever
    prints this (startup logs, the deploy smoke check) ends up in places
    secrets should not.
    """
    problems = []
    for error in exc.errors(include_url=False, include_input=False):
        where = ".".join(str(part) for part in error["loc"]) or "settings"
        problems.append(f"{where}: {error['msg']}")
    return "; ".join(problems)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
