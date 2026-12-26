"""What went wrong with a yt-dlp call, and what that means for the caller.

yt-dlp reports private videos, geo-blocks, rate limits and dropped connections
through the same few exception types, so the only signal is the message text.
This module turns that text into one :class:`FailureKind`, once, at the point
where a yt-dlp exception becomes one of ours. Everything downstream (the retry
loop, the playlist give-up counter, the user-facing message) reads ``kind``
instead of matching strings again.

Matching is case-insensitive and substring-based: yt-dlp's wording drifts
between releases, so the markers are stable keywords, not exact messages. HTTP
statuses are the exception, see :data:`_TRANSIENT_STATUS_RE`.
"""

from __future__ import annotations

import re
import textwrap
import traceback
from collections.abc import Callable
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
    "too many requests",
    "unable to download video data",
    "connection reset",
    "connection aborted",
    "connection timed out",
    "read timed out",
    "temporary failure",
    "incomplete read",
    # A connection dropped mid-body. yt-dlp words its IncompleteRead as
    # "N bytes read, M more expected", and http.client's repr names the class.
    "more expected",
    "incompleteread",
    "remote end closed",
)

# The HTTP statuses worth a retry: 403 (see above), 429, 500, 502 and 503.
# They count only where yt-dlp names them as a status. A bare "503" would
# match any digits in the message, and yt-dlp quotes URLs in its errors:
# "Unsupported URL: https://soundcloud.com/artist/track-500" would be retried
# twice before the user saw it. A word boundary does not help, because "-" is
# one.
#
# The three phrasings, all from the installed yt-dlp and its HTTP stack:
# - "HTTP Error 403: Forbidden": str() of yt-dlp's networking HTTPError, and
#   of urllib's, which an error that escapes yt-dlp may still be.
# - "<HTTPError 403: Forbidden>": its repr(), which ExtractorError appends as
#   "(caused by <HTTPError 403: ...>)" after its own note.
# - "Tunnel connection failed: 502 Bad Gateway": an HTTP proxy refusing the
#   CONNECT (urllib3 and http.client). A residential proxy whose exit node
#   failed answers this way, and the next attempt gets another node.
_TRANSIENT_STATUS_RE = re.compile(
    r"(?:http error|<httperror|tunnel connection failed:) (?:403|429|500|502|503)\b"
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
    if _TRANSIENT_STATUS_RE.search(lower):
        return True
    return any(marker in lower for marker in _TRANSIENT_MARKERS)


def _is_timeout_message(lower: str) -> bool:
    """Whether the message says a connection timed out, in any library's words.

    Separate from the kind: a timeout may be worth a retry later or not, but
    trying another route at once only doubles the wait.
    """
    return "timed out" in lower


# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------


class DownloadError(Exception):
    """Base download error. ``kind`` says how the caller should treat it.

    ``timed_out`` is set when the time ran out, ours or yt-dlp's on a socket.
    """

    kind: FailureKind = FailureKind.PERMANENT

    def __init__(
        self,
        message: str = "",
        *,
        kind: FailureKind | None = None,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.timed_out = timed_out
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


def _unchanged(text: str) -> str:
    return text


def failure_from(
    message: str,
    *,
    context: str,
    redact: Callable[[str], str] = _unchanged,
) -> DownloadError:
    """Build the error for a failed yt-dlp call from its message.

    *context* names the operation ("Download failed", ...) and prefixes the
    message for the generic kinds. Unavailable and geo-blocked errors keep the
    bare yt-dlp message, which already says what happened.

    The kind and ``timed_out`` are read from *message* as yt-dlp wrote it; only
    the stored text goes through *redact*. Redaction can replace a short secret
    wherever it appears, a "403" included, and must not change how a failure is
    treated.
    """
    kind = classify(message)
    timed_out = _is_timeout_message(message.lower())
    text = redact(message)
    if kind is FailureKind.GEO_BLOCKED:
        return GeoBlockedError(text, timed_out=timed_out)
    if kind is FailureKind.UNAVAILABLE:
        return VideoUnavailableError(text, timed_out=timed_out)
    return DownloadError(f"{context}: {text}", kind=kind, timed_out=timed_out)


def unexpected_failure(
    message: str,
    *,
    context: str,
    redact: Callable[[str], str] = _unchanged,
) -> DownloadError:
    """Build the error for an exception yt-dlp did not raise itself.

    Its text is not a yt-dlp report, so it is never read as "unavailable" or
    "geo-blocked": a geo phrase quoted in some unrelated error must not send
    the download through a fallback route. It can still be transient (a raw
    connection reset that escaped yt-dlp's own handling is worth a retry).
    *redact* applies to the stored text only, as in :func:`failure_from`.
    """
    lower = message.lower()
    transient = _names_transient_cause(lower)
    return DownloadError(
        f"{context}: {redact(message)}",
        kind=FailureKind.TRANSIENT if transient else FailureKind.PERMANENT,
        timed_out=_is_timeout_message(lower),
    )


# ---------------------------------------------------------------------------
# The cause behind our error
# ---------------------------------------------------------------------------


class UpstreamCause(Exception):
    """The exception behind one of our errors, with its text redacted.

    yt-dlp's messages can quote the proxy URL, credentials included, and a
    logged traceback prints every exception in the chain, not just ours. So our
    error is never chained to yt-dlp's exception itself but to this stand-in:
    it keeps the original's frames, so the traceback still points at the line
    that failed, and the text of every exception in the original chain, each
    redacted, followed by that exception's own frames. For a yt-dlp error the
    original is the DownloadError raised in ``trouble()``; the frames that
    explain it belong to the extractor and transport errors behind it. Never
    raised on its own and never a :class:`DownloadError`, so no caller can
    catch it by mistake.
    """


def redacted_cause(exc: BaseException, redact: Callable[[str], str]) -> UpstreamCause:
    """Return the redacted stand-in for *exc* and the chain behind it.

    The chain is walked the way a traceback prints it (``__cause__``, else an
    unsuppressed ``__context__``). Raise our error ``from`` the result outside
    the ``except`` block, or Python attaches *exc* as ``__context__`` anyway.
    """
    links: list[str] = []
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        entry = f"{_qualified_name(link)}: {redact(str(link))}"
        if link is not exc and link.__traceback__ is not None:
            # File, line and source only: no exception text, which would
            # bypass the redaction.
            frames = "".join(traceback.format_tb(link.__traceback__)).rstrip()
            entry += "\n" + textwrap.indent(frames, "  ")
        links.append(entry)
        if link.__cause__ is not None:
            link = link.__cause__
        else:
            link = None if link.__suppress_context__ else link.__context__
    return UpstreamCause("\n  from ".join(links)).with_traceback(exc.__traceback__)


def _qualified_name(exc: BaseException) -> str:
    cls = type(exc)
    if cls.__module__ == "builtins":
        return cls.__qualname__
    return f"{cls.__module__}.{cls.__qualname__}"
