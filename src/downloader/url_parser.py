"""YouTube and SoundCloud URL parser and normalizer.

YouTube classification rules (in priority order):
1. RADIO_MIX  — list=RD*, list=RDMM*, or start_radio=1 with a v= param
2. PLAYLIST   — /playlist?list=PL* (no v=)
3. SINGLE     — v= with list=PL*/FL*/UU* (user shared specific video)
4. SINGLE     — bare v=, youtu.be/<id>, shorts/<id>, live/<id>,
                embed/<id>, v/<id> (incl. youtube-nocookie.com)

SoundCloud classification rules:
1. PLAYLIST   — /artist/sets/setname
2. SINGLE     — /artist/track  (non-reserved path)
3. SINGLE     — on.soundcloud.com/<shortcode>

Security: raw URLs are never passed to a shell.
          malformed / non-YouTube / non-SoundCloud URLs return None, never raise.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TypeGuard
from urllib.parse import parse_qs, unquote, urlparse

# ---------------------------------------------------------------------------
# Public data model
# ---------------------------------------------------------------------------


class URLType(Enum):
    SINGLE = auto()
    PLAYLIST = auto()
    RADIO_MIX = auto()


class Platform(Enum):
    YOUTUBE = "youtube"
    SOUNDCLOUD = "soundcloud"


@dataclass(frozen=True)
class ParsedURL:
    url_type: URLType
    # The cache key, under a name that predates SoundCloud: read cache_key.
    video_id: str | None
    playlist_id: str | None
    canonical_url: str
    platform: Platform = field(default=Platform.YOUTUBE)

    @property
    def cache_key(self) -> str | None:
        """The id this track is stored under, or None when the URL cannot say.

        A YouTube video id, or ``sc_<slug>`` for SoundCloud, whose own numeric
        id yt-dlp only reveals after a download. None for a playlist, which is
        many tracks, and for an ``on.soundcloud.com`` short link, whose slug is
        unknown until it is resolved. One rule for every platform, so no
        caller has to know which of them names a track how.
        """
        return self.video_id


# ---------------------------------------------------------------------------
# Internal constants — YouTube
# ---------------------------------------------------------------------------

# Accepted YouTube hostnames (exact match required — no suffix tricks)
_YOUTUBE_HOSTS: frozenset[str] = frozenset(
    {
        "www.youtube.com",
        "youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtube-nocookie.com",
        "youtube-nocookie.com",
    }
)

# Regex to find candidate YouTube URLs inside free-form text. Case-insensitive
# so URLs with an uppercased scheme/host are still extracted (the video id is
# extracted case-sensitively later by parse_youtube_url).
_YT_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube(?:-nocookie)?\.com|youtu\.be)(?::\d+)?"
    r"(?:/[^\s\"'<>]*)?"
    r"(?:\?[^\s\"'<>]*)?",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Internal constants — SoundCloud
# ---------------------------------------------------------------------------

_SOUNDCLOUD_HOSTS: frozenset[str] = frozenset(
    {
        "soundcloud.com",
        "www.soundcloud.com",
    }
)

# Path segments that are user-profile pages, not downloadable tracks
_SC_RESERVED_PATHS: frozenset[str] = frozenset(
    {
        "likes",
        "reposts",
        "followers",
        "following",
        "tracks",
        "albums",
        "sets",
        "popular-tracks",
        "comments",
    }
)

# Regex to find candidate SoundCloud URLs inside free-form text (case-insensitive).
_SC_URL_RE = re.compile(
    r"https?://(?:www\.)?soundcloud\.com(?::\d+)?(?:/[^\s\"'<>]*)?"
    r"|https?://on\.soundcloud\.com(?::\d+)?(?:/[^\s\"'<>]*)?",
    re.IGNORECASE,
)

# Regex for safe cache key characters
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


# ---------------------------------------------------------------------------
# Private helpers — both platforms
# ---------------------------------------------------------------------------


def _bare_host(netloc: str) -> str:
    """Return *netloc* without its port, lowercased, for matching an allowlist.

    urlparse leaves an explicit port in netloc (``youtube.com:443``), which
    URLs copied from browser dev-tools or proxies carry. Hostnames are
    case-insensitive, and the allowlists are lowercase.
    """
    host = netloc.rsplit(":", 1)[0] if ":" in netloc else netloc
    return host.lower()


# ---------------------------------------------------------------------------
# Private helpers — YouTube
# ---------------------------------------------------------------------------


def _first_param(params: dict[str, list[str]], key: str) -> str | None:
    """Return first value for *key* from parse_qs result, or None."""
    values = params.get(key)
    return values[0] if values else None


def _extract_video_id_from_path(path: str) -> str | None:
    """Extract video ID from path-based YouTube URLs.

    Handles /shorts/<id>, /live/<id>, /embed/<id>, /v/<id>, and the bare
    youtu.be/<id> form. All carry the 11-char video ID in the same position.

    ``/embed/videoseries`` is the playlist-embed sentinel, not a video — it
    happens to be 11 url-safe chars but maps to no real video, so it returns
    None and is handled as a playlist by the caller.
    """
    prefixed_match = re.fullmatch(r"/(?:shorts|live|embed|v)/([A-Za-z0-9_-]{11})", path)
    if prefixed_match:
        vid = prefixed_match.group(1)
        return None if vid == "videoseries" else vid
    bare_match = re.fullmatch(r"/([A-Za-z0-9_-]{11})", path)
    if bare_match:
        return bare_match.group(1)
    return None


def youtube_watch_url(video_id: str) -> str:
    """The canonical watch URL for a YouTube video id."""
    return f"https://www.youtube.com/watch?v={video_id}"


def _make_canonical_playlist(playlist_id: str) -> str:
    return f"https://www.youtube.com/playlist?list={playlist_id}"


def _is_valid_video_id(vid: str | None) -> TypeGuard[str]:
    """YouTube video IDs are exactly 11 URL-safe base64 characters."""
    if not vid:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{11}", vid))


def _is_valid_playlist_id(pid: str | None) -> TypeGuard[str]:
    """Validate YouTube playlist IDs against known prefixes.

    No ``RD`` prefix: a ``list=RD...`` is classified as a radio mix before
    playlists are considered, so it never reaches this check.
    """
    if not pid:
        return False
    return bool(re.fullmatch(r"(?:PL|FL|UU|OLAK5)[A-Za-z0-9_-]{10,80}", pid))


# ---------------------------------------------------------------------------
# Private helpers — SoundCloud
# ---------------------------------------------------------------------------


def _make_sc_video_id(artist: str, track: str) -> str:
    """Derive a stable cache key from SoundCloud artist/track slugs.

    Result is always safe for our filesystem cache: [A-Za-z0-9_-], max 64 chars.
    A short hash of the full slug is appended so two long slugs sharing the same
    truncated prefix don't collide onto one cache entry (wrong audio served).
    """
    raw = f"sc_{artist}_{track}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    safe = _SAFE_ID_RE.sub("_", raw)
    # 53 + "_" + 10 = 64 chars max, within the [A-Za-z0-9_-]{1,64} cache key rule.
    return f"{safe[:53]}_{digest}"


# ---------------------------------------------------------------------------
# Public API — YouTube
# ---------------------------------------------------------------------------


def parse_youtube_url(raw_url: str) -> ParsedURL | None:
    """Parse and classify a YouTube URL.

    Returns None if the input is not a recognised YouTube URL.
    Never raises; malformed input is silently rejected.
    """
    if not raw_url:
        return None

    try:
        parsed = urlparse(raw_url)
    except Exception:  # noqa: BLE001
        return None

    if _bare_host(parsed.netloc) not in _YOUTUBE_HOSTS:
        return None

    try:
        params = parse_qs(parsed.query, keep_blank_values=False)
    except Exception:  # noqa: BLE001
        return None

    # Normalise a trailing slash so /embed/<id>/ matches like /embed/<id>
    path = parsed.path.rstrip("/")

    video_id: str | None = _first_param(params, "v")
    list_id: str | None = _first_param(params, "list")

    if not video_id:
        video_id = _extract_video_id_from_path(path)

    # 1. RADIO_MIX
    is_radio = (list_id is not None and list_id.startswith("RD")) or (
        _first_param(params, "start_radio") == "1"
    )
    if is_radio:
        if not _is_valid_video_id(video_id):
            return None
        return ParsedURL(
            url_type=URLType.RADIO_MIX,
            video_id=video_id,
            playlist_id=None,
            canonical_url=youtube_watch_url(video_id),
            platform=Platform.YOUTUBE,
        )

    # 2. PLAYLIST — /playlist?list=... or the /embed/videoseries?list=... embed
    is_playlist_path = path == "/playlist" or path == "/embed/videoseries"
    is_playlist = (
        is_playlist_path and list_id and not video_id and _is_valid_playlist_id(list_id)
    )
    if is_playlist and list_id is not None:
        return ParsedURL(
            url_type=URLType.PLAYLIST,
            video_id=None,
            playlist_id=list_id,
            canonical_url=_make_canonical_playlist(list_id),
            platform=Platform.YOUTUBE,
        )

    # 3. SINGLE
    if _is_valid_video_id(video_id):
        return ParsedURL(
            url_type=URLType.SINGLE,
            video_id=video_id,
            playlist_id=None,
            canonical_url=youtube_watch_url(video_id),
            platform=Platform.YOUTUBE,
        )

    return None


# ---------------------------------------------------------------------------
# Public API — SoundCloud
# ---------------------------------------------------------------------------


def parse_soundcloud_url(raw_url: str) -> ParsedURL | None:
    """Parse and classify a SoundCloud URL.

    Returns None if the input is not a recognised SoundCloud URL.
    Never raises; malformed input is silently rejected.
    """
    if not raw_url:
        return None

    try:
        parsed = urlparse(raw_url)
    except Exception:  # noqa: BLE001
        return None

    host = _bare_host(parsed.netloc)

    # on.soundcloud.com short URLs — can't derive slug, no video_id
    if host == "on.soundcloud.com":
        path = parsed.path.rstrip("/")
        if not re.fullmatch(r"/[A-Za-z0-9]{5,20}", path):
            return None
        return ParsedURL(
            url_type=URLType.SINGLE,
            video_id=None,
            playlist_id=None,
            canonical_url=raw_url,
            platform=Platform.SOUNDCLOUD,
        )

    if host not in _SOUNDCLOUD_HOSTS:
        return None

    # Decode before splitting so percent-encoded slashes (%2F) cannot fold a
    # private token segment (e.g. /artist/track%2Fs-TOKEN) into the cache key.
    path = unquote(parsed.path).rstrip("/")
    parts = [p for p in path.split("/") if p]

    if len(parts) < 2:
        # Just /artist or root — not downloadable
        return None

    artist = parts[0]

    # /artist/sets/setname → PLAYLIST
    if parts[1] == "sets" and len(parts) >= 3:
        set_name = parts[2]
        return ParsedURL(
            url_type=URLType.PLAYLIST,
            video_id=None,
            playlist_id=f"{artist}/sets/{set_name}",
            canonical_url=raw_url,
            platform=Platform.SOUNDCLOUD,
        )

    # /artist/track → SINGLE (skip reserved profile-page paths)
    track = parts[1]
    if track in _SC_RESERVED_PATHS:
        return None

    video_id = _make_sc_video_id(artist, track)
    return ParsedURL(
        url_type=URLType.SINGLE,
        video_id=video_id,
        playlist_id=None,
        canonical_url=raw_url,
        platform=Platform.SOUNDCLOUD,
    )


# ---------------------------------------------------------------------------
# Public API — combined extractor
# ---------------------------------------------------------------------------

# Per platform: the regex that finds its URLs in free text, and the parser for
# one of them. A new platform is one row here.
_PLATFORMS: dict[
    Platform, tuple[re.Pattern[str], Callable[[str], ParsedURL | None]]
] = {
    Platform.YOUTUBE: (_YT_URL_RE, parse_youtube_url),
    Platform.SOUNDCLOUD: (_SC_URL_RE, parse_soundcloud_url),
}


def parse_platform_url(platform: Platform, raw_url: str) -> ParsedURL | None:
    """Parse *raw_url* as a URL of *platform*, or return None.

    For a URL whose platform is already known, such as a playlist entry: it is
    keyed exactly like the same URL sent on its own.
    """
    _finder, parse = _PLATFORMS[platform]
    return parse(raw_url)


def extract_media_urls(text: str) -> list[ParsedURL]:
    """Extract and parse all YouTube and SoundCloud URLs found in *text*.

    Returns a list of ParsedURL objects in order of appearance.
    Unrecognised URLs are silently skipped.
    """
    if not text:
        return []

    found: list[tuple[int, ParsedURL]] = []
    for finder, parse in _PLATFORMS.values():
        for match in finder.finditer(text):
            # Strip one trailing paren, from a markdown link.
            parsed = parse(match.group(0).removesuffix(")"))
            if parsed is not None:
                found.append((match.start(), parsed))

    # Order of appearance in the text, whichever platform each URL is on.
    found.sort(key=lambda item: item[0])
    return [parsed for _position, parsed in found]
