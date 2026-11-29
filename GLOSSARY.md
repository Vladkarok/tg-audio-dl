# Glossary

The words this codebase uses, and what each one means here. Where two words
could mean the same thing, only the one listed is used.

**Track** — one piece of audio the bot can send. A YouTube video or a SoundCloud
track. Not "video", because half the sources are not videos.

**Cache key** — the id a track is stored under. A YouTube video id, or a
`sc_<slug>` for SoundCloud, whose numeric id yt-dlp only reveals after a
download. `ParsedURL.cache_key` names it, and it is `None` for a playlist and
for a short link that has not been resolved yet.

**Sidecar** — a small file stored next to a cached track: its Telegram
`file_id`, the uploader's chapters, or hand-entered chapters. With S3 enabled,
only the uploader's chapters also get a copy in S3; the `file_id` belongs to
one bot, and hand-entered chapters stay on disk.

**Chapters** — a list of `(start_second, title)`. A track has up to two sets:

- **upstream chapters**, the ones yt-dlp reported;
- **manual chapters**, the ones an editor entered with `/timestamps`.

**Displayed chapters** — what the user actually sees: the manual set if there is
one, otherwise the upstream set. A manual set that is empty is a deliberate
"this track has no chapters" and hides the upstream set.

**Caption** — the text under an audio message. Telegram caps it at 1024
characters, which is why the next two entries exist.

**Caption tier** — which of four renderings a chapter list gets when it does not
fit: inline, numbered, index messages, or index messages only.

**Chapter page** — the default rendering for a long list: the caption shows one
page and inline buttons move between pages. The buttons rebuild each page from
the cache, so they are only sent when the chapters are stored.

**Index message** — a follow-up message holding chapters that did not fit in the
caption, sent as a reply to the audio.

**file_id** — Telegram's handle for a file it already has. Resending by
`file_id` skips the upload entirely. It belongs to one bot instance, so it is
never stored in S3.

**Editor** — a user in `TIMESTAMP_EDITOR_IDS`, allowed to set manual chapters.
Fail-closed: an empty list means nobody. The plain allowlist
(`ALLOWED_USER_IDS`) is the opposite, fail-open: empty means everybody.

**Failure kind** — what a failed yt-dlp call means: `UNAVAILABLE` (gone for
everyone), `GEO_BLOCKED` (this region may not fetch it), `TRANSIENT` (worth
retrying), `PERMANENT` (anything else). Decided once, in
`downloader/failures.py`.

**Media lock** — the per-track lock held from the cache check through the
upload, so two requests for one uncached track do not both download it.

**Isolation dir** — the private `.dl-<token>` directory one download writes
into, so a timed-out yt-dlp thread that is still running cannot collide with a
fresh request for the same track.

**Probe** — a cheap metadata-only yt-dlp call, no audio. Used by `/refresh`,
`/timestamps` and the playlist entry listing.

**Request** — an admitted command: a permitted user, their message, and the
bot's dependencies. What `guard.admit()` returns.
