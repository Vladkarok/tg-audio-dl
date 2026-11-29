"""What went wrong with a yt-dlp call, and what that means for the caller.

yt-dlp reports private videos, geo-blocks, rate limits and dropped connections
through the same few exception types, so the only signal is the message text.
This module turns that text into one :class:`FailureKind`, once, at the point
where a yt-dlp exception becomes one of ours. Everything downstream (the retry
loop, the playlist give-up counter, the user-facing message) reads ``kind``
instead of matching strings again.

Matching is case-insensitive and substring-based: yt-dlp's wording drifts
between releases, so the markers are stable keywords, not exact messages.
"""

from __future__ import annotations

from enum import Enum


class FailureKind(Enum):
    """How a failed yt-dlp call should be treated."""

    # The video is gone for everyone: private, removed, age-gated, terminated.
    UNAVAILABLE = "unavailable"
    # The video exists but this server's region may not fetch it.
    GEO_BLOCKED = "geo_blocked"
    # A fresh attempt is likely to succeed: rate limit, 5xx, dropped connection.
    TRANSIENT = "transient"
    # Anything else. Retrying only delays the user's error message.
    PERMANENT = "permanent"


# Checked first: these phrases also read as "unavailable", but a different
# network route can fix them, so they must not be folded into UNAVAILABLE.
_GEO_MARKERS = (
    "not available in your country",
    "not available in your region",
    "has not made this video available",  # yt-dlp YouTube geo-block phrasing
    "geo-restricted",
    "geo restricted",
)

_UNAVAILABLE_MARKERS = (
    "video unavailable",
    "private video",
    "this video is private",
    "has been removed",
    "removed by the uploader",
    "age-restricted",
    "age restricted",
    "sign in to confirm your age",
    "no longer available",
    "account has been terminated",
    "copyright grounds",
    "copyright claim",
    "this video is not available",
)

# Failures a fresh extraction is likely to clear. YouTube signs each media URL
# for the requesting session, and an expired or rejected signature surfaces as
# "HTTP Error 403: Forbidden" at connection setup. yt-dlp treats that as fatal
# and never re-extracts, so retrying the whole extract_info gets a newly signed
# URL. Server-side 5xx, rate limits and dropped connections are transient in
# the same way. Errors not listed here (unsupported URL, no extractor) are
# deterministic.
_TRANSIENT_MARKERS = (
    "403",
    "429",
    "500",
    "502",
    "503",
    "too many requests",
    "unable to download video data",
    "connection reset",
    "connection aborted",
    "connection timed out",
    "read timed out",
    "temporary failure",
    "incomplete read",
    "remote end closed",
)


def classify(message: str) -> FailureKind:
    """Return the kind of failure a yt-dlp error message describes.

    Order matters: a message that names a geo-block or an unavailable video is
    never retried, even when it also carries an HTTP status that looks
    transient.
    """
    lower = message.lower()
    if any(marker in lower for marker in _GEO_MARKERS):
        return FailureKind.GEO_BLOCKED
    if any(marker in lower for marker in _UNAVAILABLE_MARKERS):
        return FailureKind.UNAVAILABLE
    if _names_transient_cause(lower):
        return FailureKind.TRANSIENT
    return FailureKind.PERMANENT


def _names_transient_cause(lower: str) -> bool:
    return any(marker in lower for marker in _TRANSIENT_MARKERS)


# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------


class DownloadError(Exception):
    """Base download error. ``kind`` says how the caller should treat it."""

    kind: FailureKind = FailureKind.PERMANENT

    def __init__(self, message: str = "", *, kind: FailureKind | None = None) -> None:
        super().__init__(message)
        if kind is not None:
            self.kind = kind


class VideoUnavailableError(DownloadError):
    """Video is private, deleted, age-gated or geo-blocked."""

    kind = FailureKind.UNAVAILABLE


class GeoBlockedError(VideoUnavailableError):
    """Video exists but is not available from this server's region.

    A subclass of :class:`VideoUnavailableError` so every caller that handles
    "unavailable" keeps handling geo-blocks the same way until it opts in.
    """

    kind = FailureKind.GEO_BLOCKED


class FileTooLargeError(DownloadError):
    """Downloaded file exceeds max_file_size_bytes."""

    def __init__(self, file_size_bytes: int, max_bytes: int) -> None:
        self.file_size_bytes = file_size_bytes
        self.max_bytes = max_bytes
        super().__init__(
            f"File size {file_size_bytes} bytes exceeds limit of {max_bytes} bytes"
        )


def failure_from(message: str, *, context: str) -> DownloadError:
    """Build the error for a failed yt-dlp call from its (redacted) message.

    *context* names the operation ("Download failed", ...) and prefixes the
    message for the generic kinds. Unavailable and geo-blocked errors keep the
    bare yt-dlp message, which already says what happened.
    """
    kind = classify(message)
    if kind is FailureKind.GEO_BLOCKED:
        return GeoBlockedError(message)
    if kind is FailureKind.UNAVAILABLE:
        return VideoUnavailableError(message)
    return DownloadError(f"{context}: {message}", kind=kind)


def unexpected_failure(message: str, *, context: str) -> DownloadError:
    """Build the error for an exception yt-dlp did not raise itself.

    Its text is not a yt-dlp report, so it is never read as "unavailable" or
    "geo-blocked": a geo phrase quoted in some unrelated error must not send
    the download through a fallback route. It can still be transient (a raw
    connection reset that escaped yt-dlp's own handling is worth a retry).
    """
    transient = _names_transient_cause(message.lower())
    kind = FailureKind.TRANSIENT if transient else FailureKind.PERMANENT
    return DownloadError(f"{context}: {message}", kind=kind)
