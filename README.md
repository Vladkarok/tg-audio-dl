# tg-audio-dl

A self-hosted Telegram bot that downloads audio from YouTube and SoundCloud and sends it as an audio file.

## Features

- **YouTube & SoundCloud** — single tracks, playlists, Shorts, radio mixes, SoundCloud sets
- **2 GB uploads** via local Telegram Bot API server (bypasses the 50 MB limit)
- **Smart caching** — disk LRU cache + optional S3; Telegram `file_id` resend for instant repeat requests
- **Live progress** — step-by-step status message (downloading → converting → uploading)
- **Native M4A** — no re-encoding, embedded thumbnail and metadata
- **Hardened Docker** — rootless (UID 10001), `cap_drop: ALL`, read-only filesystem, resource limits
- **Access control** — user allowlist + per-user rate limiting
- **Hand-entered chapters** — `/timestamps` applies a pasted timestamp list to tracks the uploader never timestamped, by URL or by replying to an audio message already in the chat

## Quick start

```bash
cp .env.example .env
# fill in TELEGRAM_BOT_TOKEN, TELEGRAM_API_ID, TELEGRAM_API_HASH
# IMPORTANT: set ALLOWED_USER_IDS to restrict access (empty = public bot)
mkdir -p cache && sudo chown 10001:10001 cache && sudo chmod 750 cache
docker compose up -d
```

## Deployment

See [DEPLOY.md](DEPLOY.md) for VPS deployment with GitHub Actions CI/CD.
Deploy by pushing a version tag — the image is published to GHCR with both a pinned version tag and `latest`:
```bash
git tag v1.2.3 && git push origin v1.2.3
```

Merging to `master` does not deploy. A scheduled workflow takes new yt-dlp
releases and deploys them on its own only when `master` has nothing else
unreleased; otherwise it commits the bump and fails the run so you tag by hand.
Details in [DEPLOY.md](DEPLOY.md#automated-yt-dlp-releases).

## Configuration

| Variable | Default | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Bot token from @BotFather |
| `TELEGRAM_API_ID` | — | From my.telegram.org/apps |
| `TELEGRAM_API_HASH` | — | From my.telegram.org/apps |
| `TELEGRAM_LOCAL_SERVER_URL` | `None` | Local Bot API server URL (set automatically in Docker) |
| `CACHE_DIR` | `./cache` | Directory for cached audio files |
| `CACHE_MAX_SIZE_GB` | `5.0` | Max disk cache size |
| `MAX_FILE_SIZE_MB` | `2000` | Maximum size in MiB. Uploads allow 60 s plus transfer time at 2 MiB/s (about 17 Mbit/s), minimum 300 s. At 2000 MiB this gives 1060 s. Slower uplinks may time out. |
| `ALLOWED_USER_IDS` | `[]` | Allowlist (empty = public); comma-separated or JSON array |
| `TIMESTAMP_EDITOR_IDS` | `[]` | Who may set chapter timestamps by hand with `/timestamps`. Fail-closed: empty = nobody |
| `RATE_LIMIT_PER_MINUTE` | `5` | Requests per user per minute |
| `PLAYLIST_MAX_TRACKS` | `50` | Max tracks from a playlist |
| `CHAPTER_PAGES_ENABLED` | `true` | Render overflowing chapter lists as paginated pages with inline nav buttons (and enable `/chapters`). Set `false` for the legacy multi-message chapter index |
| `LOG_LEVEL` | `INFO` | Logging level (DEBUG/INFO/WARNING/ERROR/CRITICAL) |
| `PROXY_URL` | `None` | SOCKS5/HTTP proxy for yt-dlp (required on datacenter IPs); see [DEPLOY.md](DEPLOY.md). Dialled once at startup: unreachable logs a warning, it does not stop the bot |
| `GEO_PROXY_URL` | `None` | Optional trusted HTTP(S) or SOCKS4/5 proxy in another region. Only a geo-blocked track download (including a playlist entry) gets one extra attempt. Metadata and playlist discovery keep the normal route. Identical proxy URLs disable fallback. |
| `COOKIES_FILE` | `None` | Netscape cookies file for yt-dlp, path inside the bot container. yt-dlp writes it back, so startup fails unless it is readable and writable, or missing in a writable directory. The bot keeps it mode 0600 |
| `HOST_DOCKER_INTERNAL` | `host-gateway` | What `host.docker.internal` resolves to in the bot container (read by docker-compose, not the bot). Set the host's LAN IP when the proxy listens only there |
| `TELEGRAM_READ_TIMEOUT_SECONDS` | `300` | Bot API read timeout |
| `TELEGRAM_WRITE_TIMEOUT_SECONDS` | `300` | Bot API write timeout |
| `TELEGRAM_CONNECT_TIMEOUT_SECONDS` | `30` | Bot API connect timeout |
| `S3_ENABLED` | `false` | Enable S3 secondary cache. Use `/refresh` on older cached tracks to copy existing chapters to S3 even when unchanged. |
| `S3_BUCKET` | — | S3 bucket name (required if S3_ENABLED=true) |
| `AWS_ACCESS_KEY_ID` | — | AWS credentials for S3 |
| `AWS_SECRET_ACCESS_KEY` | — | AWS credentials for S3 |
| `AWS_REGION` | `us-east-1` | AWS region for S3 |

## Development

```bash
uv sync                      # Python 3.15, pinned by uv.lock
uv run pytest                # 776 tests, coverage gate at 80%
uv run ruff check src/ tests/
uv run mypy src/             # strict
```

[ARCHITECTURE.md](ARCHITECTURE.md) explains how a message becomes an audio file
and which module owns which rule. [GLOSSARY.md](GLOSSARY.md) defines the terms
the code uses.

## Tech stack

Python 3.15 · python-telegram-bot · yt-dlp · pydantic-settings · boto3 · mutagen · Docker

## License

[MIT](LICENSE)
