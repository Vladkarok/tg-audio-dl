"""Tests for src/downloader/url_parser.py.

Each URL form the parsers accept is one row: the raw URL and the whole
ParsedURL it must become, so a row asserts the type, ids, canonical URL and
platform at once. A rejected form is a row in the matching None table. A new
form is a new row. The classes after the tables cover what a row cannot say:
properties every SoundCloud cache key shares, and extract_media_urls, which
finds URLs in free text.
"""

import re

import pytest

from src.downloader.url_parser import (
    ParsedURL,
    Platform,
    URLType,
    extract_media_urls,
    parse_platform_url,
    parse_soundcloud_url,
    parse_youtube_url,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

VIDEO_ID = "dQw4w9WgXcQ"
OTHER_VIDEO_ID = "AbCdEfG1234"
PLAYLIST_ID = "PLxxxxxxxxxxxxxxxxxxxxx"
RADIO_ID = "RDdQw4w9WgXcQ"
RADIO_MM_ID = "RDMMdQw4w9WgXcQ"

SC_ARTIST = "rick-astley"
SC_TRACK = "never-gonna-give-you-up"
SC_SET = "greatest-hits"
SC_TRACK_URL = f"https://soundcloud.com/{SC_ARTIST}/{SC_TRACK}"
# Pinned: a cache key that changes orphans every track already stored under it.
SC_TRACK_KEY = "sc_rick-astley_never-gonna-give-you-up_b5c006e333"


def canonical_single(vid: str) -> str:
    return f"https://www.youtube.com/watch?v={vid}"


def canonical_playlist(pid: str) -> str:
    return f"https://www.youtube.com/playlist?list={pid}"


def yt_single(vid: str = VIDEO_ID) -> ParsedURL:
    return ParsedURL(
        url_type=URLType.SINGLE,
        video_id=vid,
        playlist_id=None,
        canonical_url=canonical_single(vid),
        platform=Platform.YOUTUBE,
    )


def yt_radio(vid: str = VIDEO_ID) -> ParsedURL:
    """A mix is downloaded as its seed video, so it canonicalises to that video."""
    return ParsedURL(
        url_type=URLType.RADIO_MIX,
        video_id=vid,
        playlist_id=None,
        canonical_url=canonical_single(vid),
        platform=Platform.YOUTUBE,
    )


def yt_playlist(pid: str = PLAYLIST_ID) -> ParsedURL:
    return ParsedURL(
        url_type=URLType.PLAYLIST,
        video_id=None,
        playlist_id=pid,
        canonical_url=canonical_playlist(pid),
        platform=Platform.YOUTUBE,
    )


def sc_single(url: str, key: str | None) -> ParsedURL:
    """SoundCloud keeps the URL as sent; *key* is None for a short link."""
    return ParsedURL(
        url_type=URLType.SINGLE,
        video_id=key,
        playlist_id=None,
        canonical_url=url,
        platform=Platform.SOUNDCLOUD,
    )


def sc_set(url: str, playlist_id: str) -> ParsedURL:
    return ParsedURL(
        url_type=URLType.PLAYLIST,
        video_id=None,
        playlist_id=playlist_id,
        canonical_url=url,
        platform=Platform.SOUNDCLOUD,
    )


def _watch(query: str) -> str:
    return f"https://www.youtube.com/watch?{query}"


# ===========================================================================
# parse_youtube_url — every accepted form
# ===========================================================================

YOUTUBE_FORMS = [
    # The standard watch URL, and the hosts that serve it.
    pytest.param(_watch(f"v={VIDEO_ID}"), yt_single(), id="watch"),
    pytest.param(
        f"https://music.youtube.com/watch?v={VIDEO_ID}", yt_single(), id="music-host"
    ),
    pytest.param(f"https://m.youtube.com/watch?v={VIDEO_ID}", yt_single(), id="mobile"),
    pytest.param(
        f"https://WWW.YOUTUBE.COM/watch?v={VIDEO_ID}", yt_single(), id="uppercase-host"
    ),
    pytest.param(
        f"https://www.youtube.com:443/watch?v={VIDEO_ID}", yt_single(), id="port-443"
    ),
    # Tracking parameters never reach the canonical URL.
    pytest.param(_watch(f"v={VIDEO_ID}&si=somevalue"), yt_single(), id="watch-si"),
    pytest.param(
        _watch(f"v={VIDEO_ID}&feature=youtu.be"), yt_single(), id="watch-feature"
    ),
    pytest.param(_watch(f"v={VIDEO_ID}&index=3"), yt_single(), id="watch-index"),
    pytest.param(_watch(f"v={VIDEO_ID}&t=42"), yt_single(), id="watch-timestamp"),
    pytest.param(
        _watch(f"v={VIDEO_ID}&si=abc&feature=share&index=2&t=10"),
        yt_single(),
        id="watch-all-tracking",
    ),
    pytest.param(
        _watch(f"v={VIDEO_ID}&si=abc&feature=share"),
        yt_single(),
        id="watch-si-feature",
    ),
    # youtu.be short links.
    pytest.param(f"https://youtu.be/{VIDEO_ID}", yt_single(), id="youtu.be"),
    pytest.param(f"https://YouTu.be/{VIDEO_ID}", yt_single(), id="youtu.be-mixed-case"),
    pytest.param(
        f"https://youtu.be/{VIDEO_ID}?si=abc123tracking", yt_single(), id="youtu.be-si"
    ),
    pytest.param(
        f"https://youtu.be/{VIDEO_ID}?si=abc123", yt_single(), id="youtu.be-short-si"
    ),
    pytest.param(
        f"https://youtu.be/{VIDEO_ID}?si=tracking", yt_single(), id="youtu.be-si-word"
    ),
    pytest.param(
        f"https://youtu.be/{VIDEO_ID}?si=tracking123",
        yt_single(),
        id="youtu.be-si-word-digits",
    ),
    # Path forms that carry the id in the path.
    pytest.param(
        f"https://www.youtube.com/shorts/{VIDEO_ID}", yt_single(), id="shorts"
    ),
    pytest.param(f"https://www.youtube.com/live/{VIDEO_ID}", yt_single(), id="live"),
    pytest.param(
        f"https://www.youtube.com/live/{VIDEO_ID}?si=abc", yt_single(), id="live-si"
    ),
    pytest.param(
        f"https://www.youtube.com/live/{VIDEO_ID}/", yt_single(), id="live-slash"
    ),
    pytest.param(f"https://www.youtube.com/embed/{VIDEO_ID}", yt_single(), id="embed"),
    pytest.param(
        f"https://www.youtube.com/embed/{VIDEO_ID}/", yt_single(), id="embed-slash"
    ),
    pytest.param(f"https://www.youtube.com/v/{VIDEO_ID}", yt_single(), id="old-v-path"),
    pytest.param(
        f"https://www.youtube-nocookie.com/embed/{VIDEO_ID}",
        yt_single(),
        id="nocookie",
    ),
    pytest.param(
        f"https://youtube-nocookie.com/embed/{VIDEO_ID}",
        yt_single(),
        id="nocookie-bare-host",
    ),
    # start_radio is a radio trigger only when it is 1.
    pytest.param(
        f"https://www.youtube.com/embed/{VIDEO_ID}?start_radio=0",
        yt_single(),
        id="start-radio-0",
    ),
    pytest.param(_watch(f"v={VIDEO_ID}&start_radio=1"), yt_radio(), id="start-radio-1"),
    # Radio mixes: list=RD*, list=RDMM*, with or without start_radio.
    pytest.param(
        _watch(f"v={VIDEO_ID}&list={RADIO_ID}&start_radio=1"),
        yt_radio(),
        id="radio-start-radio",
    ),
    pytest.param(
        _watch(f"v={VIDEO_ID}&list={RADIO_MM_ID}"), yt_radio(), id="radio-rdmm"
    ),
    pytest.param(_watch(f"v={VIDEO_ID}&list={RADIO_ID}"), yt_radio(), id="radio-rd"),
    pytest.param(
        _watch(f"v={VIDEO_ID}&list={RADIO_ID}&start_radio=1&rv=XyZ"),
        yt_radio(),
        id="radio-rv",
    ),
    pytest.param(
        _watch(f"v={OTHER_VIDEO_ID}&list=RD{OTHER_VIDEO_ID}&start_radio=1&rv=XyZ"),
        yt_radio(OTHER_VIDEO_ID),
        id="radio-realistic",
    ),
    # A whole playlist, and its embed.
    pytest.param(
        f"https://www.youtube.com/playlist?list={PLAYLIST_ID}",
        yt_playlist(),
        id="playlist",
    ),
    pytest.param(
        f"https://www.youtube.com/embed/videoseries?list={PLAYLIST_ID}",
        yt_playlist(),
        id="embed-videoseries",
    ),
    pytest.param(
        f"https://www.youtube-nocookie.com/embed/videoseries?list={PLAYLIST_ID}",
        yt_playlist(),
        id="nocookie-videoseries",
    ),
    # A video shared from inside a list is that video, not the whole list.
    pytest.param(
        _watch(f"v={VIDEO_ID}&list={PLAYLIST_ID}"), yt_single(), id="video-in-pl"
    ),
    pytest.param(
        _watch(f"v={VIDEO_ID}&list=FLxxxxxxxxxxxxxxxxxxxxx"),
        yt_single(),
        id="video-in-liked",
    ),
    pytest.param(
        _watch(f"v={VIDEO_ID}&list=UUxxxxxxxxxxxxxxxxxxxxx"),
        yt_single(),
        id="video-in-uploads",
    ),
    pytest.param(
        f"https://www.youtube.com/embed/{VIDEO_ID}?list={PLAYLIST_ID}",
        yt_single(),
        id="embed-in-pl",
    ),
]


@pytest.mark.parametrize(("raw", "expected"), YOUTUBE_FORMS)
def test_youtube_url_form(raw: str, expected: ParsedURL) -> None:
    assert parse_youtube_url(raw) == expected


NOT_YOUTUBE = [
    pytest.param("", id="empty"),
    pytest.param("just some text", id="plain-text"),
    pytest.param("just some text without a url", id="sentence"),
    pytest.param("not_a_url_at_all", id="identifier"),
    pytest.param("http://", id="scheme-only"),
    pytest.param("https://", id="https-scheme-only"),
    pytest.param("://broken", id="no-scheme"),
    pytest.param("https://google.com", id="other-site"),
    pytest.param("https://vimeo.com/123456789", id="vimeo"),
    pytest.param("https://twitter.com/user/status/12345", id="twitter"),
    pytest.param("https://www.youtube.com.evil.com/watch?v=abc", id="lookalike-host"),
    pytest.param("https://youtube.com", id="no-path"),
    pytest.param("https://www.youtube.com/watch", id="watch-without-v"),
    pytest.param("https://www.youtube.com/watch?v=", id="empty-v"),
    pytest.param("https://www.youtube.com/watch?list=PLabc", id="list-without-v"),
    pytest.param("https://www.youtube.com/embed/videoseries", id="videoseries-no-list"),
    # A mix needs a seed video to be downloaded as.
    pytest.param(_watch("start_radio=1&list=RDsomething"), id="radio-without-v"),
    # A list=RD* is a mix before it is a playlist, so the playlist path does
    # not accept it either.
    pytest.param(
        f"https://www.youtube.com/playlist?list={RADIO_ID}", id="rd-on-playlist-path"
    ),
]


@pytest.mark.parametrize("raw", NOT_YOUTUBE)
def test_not_a_youtube_url(raw: str) -> None:
    assert parse_youtube_url(raw) is None


def test_parsed_url_is_frozen() -> None:
    result = parse_youtube_url(_watch(f"v={VIDEO_ID}"))
    with pytest.raises((AttributeError, TypeError)):
        result.video_id = "different_id"  # type: ignore[misc]


# ===========================================================================
# parse_soundcloud_url — every accepted form
# ===========================================================================

SOUNDCLOUD_FORMS = [
    pytest.param(SC_TRACK_URL, sc_single(SC_TRACK_URL, SC_TRACK_KEY), id="track"),
    pytest.param(
        f"https://www.soundcloud.com/{SC_ARTIST}/{SC_TRACK}",
        sc_single(f"https://www.soundcloud.com/{SC_ARTIST}/{SC_TRACK}", SC_TRACK_KEY),
        id="www-host",
    ),
    pytest.param(
        f"https://soundcloud.com:443/{SC_ARTIST}/{SC_TRACK}",
        sc_single(f"https://soundcloud.com:443/{SC_ARTIST}/{SC_TRACK}", SC_TRACK_KEY),
        id="port-443",
    ),
    pytest.param(
        "https://SoundCloud.com/artist/track",
        sc_single("https://SoundCloud.com/artist/track", "sc_artist_track_50267b9aa7"),
        id="mixed-case-host",
    ),
    pytest.param(
        f"https://soundcloud.com/{'a' * 40}/{'b' * 40}",
        sc_single(
            f"https://soundcloud.com/{'a' * 40}/{'b' * 40}",
            "sc_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_bbbbbbbbb_c44b9dac98",
        ),
        id="long-slugs-truncated",
    ),
    pytest.param(
        f"https://soundcloud.com/{SC_ARTIST}/sets/{SC_SET}",
        sc_set(
            f"https://soundcloud.com/{SC_ARTIST}/sets/{SC_SET}",
            f"{SC_ARTIST}/sets/{SC_SET}",
        ),
        id="set",
    ),
    # A short link has no key until a download resolves it.
    pytest.param(
        "https://on.soundcloud.com/AbCdEf",
        sc_single("https://on.soundcloud.com/AbCdEf", None),
        id="short-link",
    ),
]


@pytest.mark.parametrize(("raw", "expected"), SOUNDCLOUD_FORMS)
def test_soundcloud_url_form(raw: str, expected: ParsedURL) -> None:
    assert parse_soundcloud_url(raw) == expected


NOT_SOUNDCLOUD = [
    pytest.param("", id="empty"),
    pytest.param("   ", id="blank"),
    pytest.param("not a url", id="plain-text"),
    pytest.param("://broken", id="no-scheme"),
    pytest.param("http://", id="scheme-only"),
    pytest.param("https://youtube.com/watch?v=abc", id="other-site"),
    pytest.param(f"https://soundcloud.com/{SC_ARTIST}", id="artist-page"),
    # Profile pages under an artist, not tracks.
    *(
        pytest.param(f"https://soundcloud.com/{SC_ARTIST}/{page}", id=f"/{page}")
        for page in ("likes", "reposts", "followers", "following", "tracks", "albums")
    ),
]


@pytest.mark.parametrize("raw", NOT_SOUNDCLOUD)
def test_not_a_soundcloud_url(raw: str) -> None:
    assert parse_soundcloud_url(raw) is None


@pytest.mark.parametrize(
    ("raw", "cache_key"),
    [
        pytest.param(_watch(f"v={VIDEO_ID}"), VIDEO_ID, id="youtube-video"),
        pytest.param(
            _watch(f"v={VIDEO_ID}&list={RADIO_ID}"), VIDEO_ID, id="youtube-mix"
        ),
        pytest.param(
            f"https://www.youtube.com/playlist?list={PLAYLIST_ID}",
            None,
            id="youtube-playlist",
        ),
        pytest.param(SC_TRACK_URL, SC_TRACK_KEY, id="soundcloud-track"),
        pytest.param(
            f"https://soundcloud.com/{SC_ARTIST}/sets/{SC_SET}",
            None,
            id="soundcloud-set",
        ),
        pytest.param("https://on.soundcloud.com/AbCdEf", None, id="short-link"),
    ],
)
def test_cache_key_names_the_track_or_nothing(raw: str, cache_key: str | None) -> None:
    """One rule whatever the platform: a key when the URL names one track."""
    [parsed] = extract_media_urls(raw)
    assert parsed.cache_key == cache_key


@pytest.mark.parametrize(
    ("platform", "raw", "expected"),
    [
        pytest.param(
            Platform.YOUTUBE, _watch(f"v={VIDEO_ID}"), yt_single(), id="youtube"
        ),
        pytest.param(
            Platform.SOUNDCLOUD,
            SC_TRACK_URL,
            sc_single(SC_TRACK_URL, SC_TRACK_KEY),
            id="soundcloud",
        ),
        pytest.param(
            Platform.SOUNDCLOUD, _watch(f"v={VIDEO_ID}"), None, id="wrong-platform"
        ),
    ],
)
def test_parse_platform_url_uses_that_platform_s_parser(
    platform: Platform, raw: str, expected: ParsedURL | None
) -> None:
    assert parse_platform_url(platform, raw) == expected


def test_soundcloud_parser_never_raises_on_a_non_string() -> None:
    assert parse_soundcloud_url(None) is None  # type: ignore[arg-type]


class TestSoundCloudCacheKey:
    """What every SoundCloud key must be, whatever the slugs."""

    KEYED = [
        SC_TRACK_URL,
        "https://SoundCloud.com/artist/track",
        f"https://soundcloud.com/{'a' * 40}/{'b' * 40}",
    ]

    @pytest.mark.parametrize("url", KEYED)
    def test_key_is_a_safe_sc_prefixed_cache_key(self, url: str) -> None:
        key = parse_soundcloud_url(url).video_id
        assert key is not None
        assert key.startswith("sc_")
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key)

    def test_key_names_the_artist(self) -> None:
        key = parse_soundcloud_url(SC_TRACK_URL).video_id
        assert SC_ARTIST in key or SC_ARTIST.replace("-", "_") in key

    def test_long_slugs_sharing_prefix_do_not_collide(self) -> None:
        """Two slugs sharing the same 64-char prefix get distinct cache keys."""
        artist = "a" * 60
        r1 = parse_soundcloud_url(f"https://soundcloud.com/{artist}/track-one-xxxxx")
        r2 = parse_soundcloud_url(f"https://soundcloud.com/{artist}/track-two-yyyyy")
        assert r1.video_id != r2.video_id
        assert len(r1.video_id) <= 64 and len(r2.video_id) <= 64


# ===========================================================================
# URLType enum completeness
# ===========================================================================


class TestURLTypeEnum:
    def test_single_enum_exists(self):
        assert URLType.SINGLE is not None

    def test_playlist_enum_exists(self):
        assert URLType.PLAYLIST is not None

    def test_radio_mix_enum_exists(self):
        assert URLType.RADIO_MIX is not None

    def test_enum_values_are_distinct(self):
        values = {URLType.SINGLE, URLType.PLAYLIST, URLType.RADIO_MIX}
        assert len(values) == 3


# ===========================================================================
# extract_media_urls — YouTube-only extraction
# ===========================================================================


def _extract_youtube_only(text: str) -> list[ParsedURL]:
    """Helper: extract only YouTube URLs from text."""
    return [u for u in extract_media_urls(text) if u.platform == Platform.YOUTUBE]


class TestExtractYouTubeURLs:
    """Tests for extract_media_urls(text) filtering YouTube results."""

    def test_single_url_embedded_in_sentence(self):
        text = f"Hey, check this out: https://www.youtube.com/watch?v={VIDEO_ID} it's great!"
        results = _extract_youtube_only(text)
        assert len(results) == 1
        assert results[0].url_type == URLType.SINGLE
        assert results[0].video_id == VIDEO_ID

    def test_multiple_urls_in_text(self):
        text = (
            f"First: https://www.youtube.com/watch?v={VIDEO_ID} "
            f"and also https://youtu.be/AbCdEfG1234"
        )
        results = _extract_youtube_only(text)
        assert len(results) == 2
        video_ids = {r.video_id for r in results}
        assert VIDEO_ID in video_ids
        assert "AbCdEfG1234" in video_ids

    def test_no_urls_returns_empty_list(self):
        text = "There are no YouTube links in this message at all."
        results = _extract_youtube_only(text)
        assert results == []

    def test_text_that_is_a_url(self):
        text = f"https://www.youtube.com/watch?v={VIDEO_ID}"
        results = _extract_youtube_only(text)
        assert len(results) == 1
        assert results[0].video_id == VIDEO_ID

    def test_live_url_extracted_from_text(self):
        text = f"watch live: https://www.youtube.com/live/{VIDEO_ID} now"
        results = _extract_youtube_only(text)
        assert len(results) == 1
        assert results[0].video_id == VIDEO_ID

    def test_nocookie_url_extracted_from_text(self):
        text = f"embed https://www.youtube-nocookie.com/embed/{VIDEO_ID} here"
        results = _extract_youtube_only(text)
        assert len(results) == 1
        assert results[0].video_id == VIDEO_ID

    def test_non_youtube_urls_excluded(self):
        text = "Go to https://google.com and also https://vimeo.com/123 not YouTube"
        results = _extract_youtube_only(text)
        assert results == []

    def test_mixed_youtube_and_non_youtube(self):
        text = f"See https://google.com and https://youtu.be/{VIDEO_ID} for details"
        results = _extract_youtube_only(text)
        assert len(results) == 1
        assert results[0].video_id == VIDEO_ID

    def test_playlist_url_extracted(self):
        text = f"Full album: https://www.youtube.com/playlist?list={PLAYLIST_ID}"
        results = _extract_youtube_only(text)
        assert len(results) == 1
        assert results[0].url_type == URLType.PLAYLIST
        assert results[0].playlist_id == PLAYLIST_ID

    def test_radio_url_extracted(self):
        text = f"Radio: https://www.youtube.com/watch?v={VIDEO_ID}&list={RADIO_ID}"
        results = _extract_youtube_only(text)
        assert len(results) == 1
        assert results[0].url_type == URLType.RADIO_MIX

    def test_duplicate_urls_both_returned(self):
        """Same URL twice -> two ParsedURL objects (dedup is caller's concern)."""
        url = f"https://www.youtube.com/watch?v={VIDEO_ID}"
        text = f"{url} and again {url}"
        results = _extract_youtube_only(text)
        assert len(results) == 2

    def test_empty_text_returns_empty_list(self):
        results = _extract_youtube_only("")
        assert results == []

    def test_returns_list_type(self):
        results = _extract_youtube_only("no urls here")
        assert isinstance(results, list)

    def test_youtu_be_with_tracking_extracted_and_normalized(self):
        text = f"Listen: https://youtu.be/{VIDEO_ID}?si=trackingABC cool right?"
        results = _extract_youtube_only(text)
        assert len(results) == 1
        assert results[0].canonical_url == canonical_single(VIDEO_ID)


# ===========================================================================
# Platform enum
# ===========================================================================


class TestPlatformEnum:
    def test_youtube_enum_exists(self):
        assert Platform.YOUTUBE is not None

    def test_soundcloud_enum_exists(self):
        assert Platform.SOUNDCLOUD is not None

    def test_parsed_youtube_url_has_youtube_platform(self):
        result = parse_youtube_url(f"https://www.youtube.com/watch?v={VIDEO_ID}")
        assert result.platform == Platform.YOUTUBE


# ===========================================================================
# extract_media_urls — combined YouTube + SoundCloud
# ===========================================================================


class TestExtractMediaURLs:
    def test_extracts_youtube_url(self):
        text = f"https://www.youtube.com/watch?v={VIDEO_ID}"
        results = extract_media_urls(text)
        assert len(results) == 1
        assert results[0].platform == Platform.YOUTUBE

    def test_extracts_soundcloud_url(self):
        text = f"https://soundcloud.com/{SC_ARTIST}/{SC_TRACK}"
        results = extract_media_urls(text)
        assert len(results) == 1
        assert results[0].platform == Platform.SOUNDCLOUD

    def test_extracts_both_in_one_message(self):
        text = (
            f"YT: https://www.youtube.com/watch?v={VIDEO_ID} "
            f"SC: https://soundcloud.com/{SC_ARTIST}/{SC_TRACK}"
        )
        results = extract_media_urls(text)
        assert len(results) == 2
        platforms = {r.platform for r in results}
        assert Platform.YOUTUBE in platforms
        assert Platform.SOUNDCLOUD in platforms

    def test_empty_text_returns_empty(self):
        assert extract_media_urls("") == []

    def test_unrelated_url_returns_empty(self):
        assert extract_media_urls("https://google.com") == []

    def test_soundcloud_playlist_extracted(self):
        text = f"https://soundcloud.com/{SC_ARTIST}/sets/{SC_SET}"
        results = extract_media_urls(text)
        assert len(results) == 1
        assert results[0].url_type == URLType.PLAYLIST


# ===========================================================================
# extract_media_urls — ordering by position of appearance
# ===========================================================================


class TestExtractMediaUrlsOrdering:
    """Verify extract_media_urls() returns URLs in source-text order,
    regardless of which platform each URL belongs to."""

    def test_soundcloud_before_youtube_returns_sc_first(self):
        """SC URL appears first in the text; it must be first in the result."""
        text = (
            f"https://soundcloud.com/{SC_ARTIST}/{SC_TRACK} "
            f"https://www.youtube.com/watch?v={VIDEO_ID}"
        )
        results = extract_media_urls(text)
        assert len(results) == 2
        assert results[0].platform == Platform.SOUNDCLOUD
        assert results[1].platform == Platform.YOUTUBE

    def test_youtube_before_soundcloud_returns_yt_first(self):
        """YT URL appears first in the text; it must be first in the result."""
        text = (
            f"https://www.youtube.com/watch?v={VIDEO_ID} "
            f"https://soundcloud.com/{SC_ARTIST}/{SC_TRACK}"
        )
        results = extract_media_urls(text)
        assert len(results) == 2
        assert results[0].platform == Platform.YOUTUBE
        assert results[1].platform == Platform.SOUNDCLOUD

    def test_interleaved_three_urls_preserves_order(self):
        """SC, YT, SC interleaved: result order must match text order."""
        sc_url_1 = f"https://soundcloud.com/{SC_ARTIST}/{SC_TRACK}"
        yt_url = f"https://www.youtube.com/watch?v={VIDEO_ID}"
        sc_url_2 = f"https://soundcloud.com/{SC_ARTIST}/sets/{SC_SET}"
        text = f"{sc_url_1} then {yt_url} finally {sc_url_2}"
        results = extract_media_urls(text)
        assert len(results) == 3
        assert results[0].platform == Platform.SOUNDCLOUD
        assert results[0].url_type == URLType.SINGLE
        assert results[1].platform == Platform.YOUTUBE
        assert results[2].platform == Platform.SOUNDCLOUD
        assert results[2].url_type == URLType.PLAYLIST

    def test_single_platform_order_unchanged(self):
        """Two YouTube URLs: order must be preserved (regression guard)."""
        yt_url_1 = f"https://www.youtube.com/watch?v={VIDEO_ID}"
        yt_url_2 = "https://youtu.be/AbCdEfG1234"
        text = f"{yt_url_1} and {yt_url_2}"
        results = extract_media_urls(text)
        assert len(results) == 2
        assert results[0].video_id == VIDEO_ID
        assert results[1].video_id == "AbCdEfG1234"


# ===========================================================================
# extract_media_urls — case, ports and parentheses in free text
# ===========================================================================


class TestExtractEdgeCases:
    """The finder regexes accept what the parsers accept."""

    def test_uppercase_host_extracted_from_text(self):
        results = extract_media_urls(
            f"watch HTTPS://WWW.YOUTUBE.COM/watch?v={VIDEO_ID} now"
        )
        assert len(results) == 1
        assert results[0].video_id == VIDEO_ID

    def test_youtube_url_in_parentheses(self):
        """URL wrapped in parentheses (markdown) should be extracted."""
        text = f"(https://www.youtube.com/watch?v={VIDEO_ID})"
        results = extract_media_urls(text)
        assert len(results) == 1
        assert results[0].video_id == VIDEO_ID

    def test_soundcloud_url_in_parentheses(self):
        """SoundCloud URL in parentheses should be extracted."""
        text = f"(https://soundcloud.com/{SC_ARTIST}/{SC_TRACK})"
        results = extract_media_urls(text)
        assert len(results) == 1
        assert results[0].platform == Platform.SOUNDCLOUD

    def test_youtube_url_with_port_extracted(self):
        """YouTube URL with :443 should be found by extract_media_urls (regex)."""
        text = f"check https://www.youtube.com:443/watch?v={VIDEO_ID} out"
        results = extract_media_urls(text)
        assert len(results) == 1
        assert results[0].video_id == VIDEO_ID

    def test_soundcloud_url_with_port_extracted(self):
        """SoundCloud URL with :443 should be found by extract_media_urls (regex)."""
        text = f"listen https://soundcloud.com:443/{SC_ARTIST}/{SC_TRACK} now"
        results = extract_media_urls(text)
        assert len(results) == 1
        assert results[0].platform == Platform.SOUNDCLOUD
