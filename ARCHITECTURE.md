# Architecture

How a Telegram message becomes an audio file in a chat, and where each rule lives.

Start here if you are changing behaviour. [GLOSSARY.md](GLOSSARY.md) defines the
nouns. [DEPLOY.md](DEPLOY.md) covers running it.

## The shape of a request

```
Telegram update
      │
      ▼
 bot/handlers.py ──── admit() ───▶ bot/guard.py      who may ask, how often,
      │                                              the progress message
      │
      ├─ which chapters? ────────▶ bot/chapters.py ──▶ cache/
      │
      ├─ need the audio? ────────▶ downloader/client.py ──▶ yt-dlp
      │                                   │
      │                                   └─▶ downloader/failures.py
      │                                       what the failure means
      │
      └─ send it ────────────────▶ bot/delivery.py ──▶ cache/ (file_id)
                                        │
                                        └─▶ bot/captions.py
                                            what the message says
```

Handlers decide *what* happens. They own no rules of their own: each rule lives
in the module named for it, and a handler reads as the sequence of steps a
person would describe.

## Modules

### The bot

| Module | Owns |
|---|---|
| `bot/handlers.py` | One function per command. Sequencing only. |
| `bot/guard.py` | The allowlist, the rate limit, URL extraction, the progress message and its error state. `admit()` returns a `Request` or nothing. |
| `bot/deps.py` | The typed `BotDeps` every handler reads instead of indexing `bot_data`. |
| `bot/chapters.py` | Which chapters a track shows. A hand-entered set beats the uploader's; an empty hand-entered set means "no chapters". |
| `bot/delivery.py` | Everything about sending audio: resend by `file_id` or upload, write the new `file_id` back, follow-up index messages, progress steps. |
| `bot/captions.py` | What the message says. Caption tiers and chapter pages. |
| `bot/progress.py` | The live status message. One edit at a time, debounced. |
| `bot/timestamps.py` | Parsing a pasted timestamp list. |
| `bot/commands.py` | The slash commands, listed once: the "/" menu and the /help text are both built from it. |
| `bot/media.py` | Reading tags and cover art from a file. |

### Downloading

| Module | Owns |
|---|---|
| `downloader/url_parser.py` | Recognising a supported URL and normalising it. |
| `downloader/client.py` | Running yt-dlp: options, retries, per-track isolation. |
| `downloader/failures.py` | Turning a yt-dlp error into one `FailureKind`, and the error we raise for it. |

### Storage

`cache/base.py` defines `CacheBackend`. `create_cache()` returns `DiskCache`, or
`CompositeCache` (disk in front of S3) when S3 is enabled. `InMemoryCache` exists
for tests; `tests/test_cache_contract.py` holds every `CacheBackend` to the same
behaviour.

`S3Cache` is not a `CacheBackend` but a `RemoteTier`, the narrower interface
`CompositeCache` needs behind the disk: its `delete` tells "gone" from "could
not reach S3". `utils/media_files.py` owns the cache key check and the audio
extensions, which every tier shares.

A cached track is an audio file plus **sidecars** next to it: the Telegram
`file_id`, the uploader's chapters, and any hand-entered chapters. S3 keeps a
copy of the uploader's chapters next to the audio, so a track LRU dropped from
disk comes back with them. An explicit evict returns an `Eviction`: `PARTIAL`
when the S3 copy could not be confirmed gone, in which case the hand-entered
chapters are kept.

### Shared

`utils/keyed_lock.py` is one lock per key, created on demand and dropped when
nobody holds it. `utils/sanitize.py` cleans titles and filenames.

## Decisions worth knowing

**A track is locked from cache check to upload, not just during the download.**
Two requests for the same uncached URL must not both download it. The second
waits and then finds the entry the first cached, complete rather than
half-written. The lock is reentrant, so a handler that already holds a track can
call anything that takes it again; without that, the constraint spread into the
interfaces of everything in between.

**Hand-entered chapters outlive the audio.** LRU eviction keeps them, so a track
downloaded again still shows the curated list. Only an explicit `/redownload`
drops them, because the new audio may be a different edit.

**Chapter page buttons are only sent when the chapters are stored.** The buttons
rebuild their pages from the cache, so a button whose callback would find
nothing is never sent.

**A failure is classified once.** `classify()` turns a yt-dlp message into
`UNAVAILABLE`, `GEO_BLOCKED`, `TRANSIENT` or `PERMANENT`, and everything
downstream reads `.kind` rather than matching the text again.

**Progress edits are bounded to one in flight.** A slow Bot API piling up edit
calls exhausted the HTTPX connection pool once and took the bot down. Every
edit, error messages included, goes through the same guarded path.

**The bot does not upload bytes.** It gives the local Bot API server a
`file://` path and that server reads the file. python-telegram-bot reads an
open handle fully into memory, which a long track does not fit into. Both
containers therefore mount the cache at the same path.

**Merging to `master` does not deploy.** Deployment is a `v*` tag. The yt-dlp
updater tags on its own only when `master` holds nothing else unreleased.

## Measuring

Every request logs one `request {json}` line with where its time and
resources went (`src/telemetry.py`). Handlers open the event; the downloader
and delivery add their phases to it through a context variable, so no
interface carries it. [docs/LOOP.md](docs/LOOP.md) covers the benchmark that
runs a checkout on the production host and how a change is judged.

## Tests

`pytest`, about a thousand of them, with the coverage gate at 80%. Two conventions worth
keeping:

- Tests go through a module's interface. Where a seam exists, they swap the
  adapter rather than patching internals: handler tests run against a real
  `InMemoryCache`, not a mock cache.
- `tests/test_cache_contract.py` runs one set of checks against every cache
  adapter, so the test double cannot drift from the real one.

```bash
uv run pytest          # tests
uv run ruff check src/ tests/
uv run mypy src/       # strict
```
