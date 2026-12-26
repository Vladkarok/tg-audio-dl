"""How yt-dlp failures are classified and turned into our errors."""

from __future__ import annotations

import pytest

from src.downloader.failures import (
    DownloadError,
    FailureKind,
    FileTooLargeError,
    GeoBlockedError,
    UpstreamCause,
    VideoUnavailableError,
    classify,
    failure_from,
    redacted_cause,
    unexpected_failure,
)


class TestClassify:
    @pytest.mark.parametrize(
        "message",
        [
            "ERROR: [youtube] abc: The uploader has not made this video available "
            "in your country",
            "ERROR: Video not available in your country",
            "This video is not available in your region",
            "ERROR: geo-restricted content",
        ],
    )
    def test_geo_block(self, message: str) -> None:
        assert classify(message) is FailureKind.GEO_BLOCKED

    @pytest.mark.parametrize(
        "message",
        [
            "ERROR: [youtube] abc: Private video. Sign in if you've been granted access",
            "ERROR: Video unavailable. This video has been removed by the uploader",
            "Sign in to confirm your age",
            "This video is no longer available because the account has been terminated",
        ],
    )
    def test_unavailable(self, message: str) -> None:
        assert classify(message) is FailureKind.UNAVAILABLE

    @pytest.mark.parametrize(
        "message",
        [
            "ERROR: unable to download video data: HTTP Error 403: Forbidden",
            "HTTP Error 429: Too Many Requests",
            "Connection reset by peer",
            "Read timed out",
            "ERROR: Got error: 1048576 bytes read, 2097152 more expected. "
            "Giving up after 10 retries",
            "IncompleteRead(1048576 bytes read, 2097152 more expected)",
        ],
    )
    def test_transient(self, message: str) -> None:
        assert classify(message) is FailureKind.TRANSIENT

    def test_anything_else_is_permanent(self) -> None:
        assert classify("ERROR: Unsupported URL: https://example.com") is (
            FailureKind.PERMANENT
        )

    def test_matching_ignores_case(self) -> None:
        assert classify("PRIVATE VIDEO") is FailureKind.UNAVAILABLE

    def test_geo_block_wins_over_unavailable_wording(self) -> None:
        # yt-dlp's geo message also reads as "video unavailable".
        message = "Video unavailable. The uploader has not made this video available"
        assert classify(message) is FailureKind.GEO_BLOCKED

    def test_unavailable_wins_over_a_transient_status(self) -> None:
        # A gone video is never retried, even when an HTTP status rides along.
        assert classify("HTTP Error 403: Private video") is FailureKind.UNAVAILABLE


_TRANSIENT_STATUSES = [
    (403, "Forbidden"),
    (429, "Too Many Requests"),
    (500, "Internal Server Error"),
    (502, "Bad Gateway"),
    (503, "Service Unavailable"),
]


class TestHttpStatuses:
    """A status counts only where yt-dlp reports it as one, never as bare digits.

    Each phrasing is tested on its own, so dropping one from the classifier
    fails here rather than silently turning a real transient error permanent.
    """

    @pytest.mark.parametrize(("status", "reason"), _TRANSIENT_STATUSES)
    def test_http_error_text(self, status: int, reason: str) -> None:
        # str() of yt-dlp's networking HTTPError, as YoutubeDL reports it.
        message = f"ERROR: [youtube] abc: Unable to download webpage: HTTP Error {status}: {reason}"
        assert classify(message) is FailureKind.TRANSIENT

    @pytest.mark.parametrize(("status", "reason"), _TRANSIENT_STATUSES)
    def test_http_error_repr_in_a_caused_by_note(
        self, status: int, reason: str
    ) -> None:
        # ExtractorError appends the cause's repr() when its note omits the text.
        message = (
            "ERROR: [youtube] abc: Unable to download API page "
            f"(caused by <HTTPError {status}: {reason}>)"
        )
        assert classify(message) is FailureKind.TRANSIENT

    @pytest.mark.parametrize(("status", "reason"), _TRANSIENT_STATUSES)
    def test_proxy_tunnel_refusal(self, status: int, reason: str) -> None:
        # urllib3 / http.client when an HTTP proxy refuses the CONNECT.
        message = (
            "ERROR: [youtube] abc: Unable to download webpage: ('Unable to connect "
            f"to proxy', OSError('Tunnel connection failed: {status} {reason}'))"
        )
        assert classify(message) is FailureKind.TRANSIENT

    @pytest.mark.parametrize(
        "message",
        [
            # The case from issue #40: a status-like number in a quoted URL.
            "ERROR: Unsupported URL: https://soundcloud.com/artist/track-500",
            "ERROR: Unsupported URL: https://soundcloud.com/artist/403",
            # A proxy URL without credentials is not redacted, so its port shows.
            "ERROR: Unable to download webpage: socks5://proxy.example:5030 refused",
            "ERROR: [soundcloud] 1502500: Unable to extract track info",
            "ERROR: Requested format is not available (itag 429)",
        ],
    )
    def test_digits_that_are_not_a_status_are_permanent(self, message: str) -> None:
        assert classify(message) is FailureKind.PERMANENT

    def test_a_status_outside_the_list_is_permanent(self) -> None:
        assert classify("ERROR: [youtube] abc: HTTP Error 404: Not Found") is (
            FailureKind.PERMANENT
        )

    def test_an_unexpected_failure_reads_statuses_the_same_way(self) -> None:
        quoted = unexpected_failure(
            "unexpected error: bad path /track-503", context="Download failed"
        )
        real = unexpected_failure(
            "unexpected error: HTTP Error 503: Service Unavailable",
            context="Download failed",
        )
        assert quoted.kind is FailureKind.PERMANENT
        assert real.kind is FailureKind.TRANSIENT


class TestFailureFrom:
    def test_geo_block_becomes_geo_blocked_error(self) -> None:
        error = failure_from("not available in your country", context="Download failed")
        assert type(error) is GeoBlockedError
        assert error.kind is FailureKind.GEO_BLOCKED
        assert str(error) == "not available in your country"

    def test_geo_blocked_is_still_unavailable_for_existing_callers(self) -> None:
        error = failure_from("geo-restricted", context="Download failed")
        assert isinstance(error, VideoUnavailableError)

    def test_unavailable_keeps_the_bare_message(self) -> None:
        error = failure_from("Private video", context="Download failed")
        assert type(error) is VideoUnavailableError
        assert str(error) == "Private video"

    def test_transient_is_a_plain_download_error_marked_transient(self) -> None:
        error = failure_from("HTTP Error 503", context="Download failed")
        assert type(error) is DownloadError
        assert error.kind is FailureKind.TRANSIENT
        assert str(error) == "Download failed: HTTP Error 503"

    def test_permanent_is_a_plain_download_error(self) -> None:
        error = failure_from("Unsupported URL", context="Failed to fetch metadata")
        assert error.kind is FailureKind.PERMANENT
        assert str(error) == "Failed to fetch metadata: Unsupported URL"


class TestRedactedStorage:
    """The kind is read from yt-dlp's text; only the stored text is redacted."""

    @staticmethod
    def _hide_403(text: str) -> str:
        return text.replace("403", "<redacted>")

    def test_failure_from_classifies_before_redacting(self) -> None:
        error = failure_from(
            "HTTP Error 403: Forbidden",
            context="Download failed",
            redact=self._hide_403,
        )
        assert error.kind is FailureKind.TRANSIENT
        assert str(error) == "Download failed: HTTP Error <redacted>: Forbidden"

    def test_unavailable_keeps_the_redacted_message(self) -> None:
        error = failure_from("Private video 403", context="x", redact=self._hide_403)
        assert type(error) is VideoUnavailableError
        assert str(error) == "Private video <redacted>"

    def test_unexpected_failure_classifies_before_redacting(self) -> None:
        error = unexpected_failure(
            "unexpected error: HTTP Error 403: Forbidden",
            context="x",
            redact=self._hide_403,
        )
        assert error.kind is FailureKind.TRANSIENT
        assert "403" not in str(error)


class TestTimedOut:
    """Whether the time ran out, read from the text before it is redacted."""

    TIMEOUT = "Unable to download webpage: The read operation timed out"

    @pytest.mark.parametrize("build", [failure_from, unexpected_failure])
    @pytest.mark.parametrize("secret", ["timed", "out", "timed out"])
    def test_redaction_does_not_hide_a_timeout(self, build, secret: str) -> None:
        error = build(
            self.TIMEOUT,
            context="x",
            redact=lambda text: text.replace(secret, "<redacted>"),
        )
        assert "timed out" not in str(error)
        assert error.timed_out is True

    @pytest.mark.parametrize("build", [failure_from, unexpected_failure])
    def test_redaction_does_not_invent_a_timeout(self, build) -> None:
        error = build(
            "Requested format is not available",
            context="x",
            redact=lambda text: text.replace("format", "timed out"),
        )
        assert "timed out" in str(error)
        assert error.timed_out is False

    @pytest.mark.parametrize(
        ("message", "kind"),
        [
            (TIMEOUT, FailureKind.PERMANENT),
            ("HTTPSConnectionPool: Read timed out.", FailureKind.TRANSIENT),
            ("Private video (timed out)", FailureKind.UNAVAILABLE),
            ("geo-restricted (timed out)", FailureKind.GEO_BLOCKED),
        ],
    )
    def test_the_kind_is_decided_on_its_own(
        self, message: str, kind: FailureKind
    ) -> None:
        error = failure_from(message, context="x")
        assert error.timed_out is True
        assert error.kind is kind

    def test_an_error_is_not_a_timeout_unless_it_says_so(self) -> None:
        assert DownloadError("timed out").timed_out is False
        assert DownloadError("x", timed_out=True).timed_out is True
        assert FileTooLargeError(10, 5).timed_out is False


class TestKindDefaults:
    def test_a_bare_download_error_is_permanent(self) -> None:
        assert DownloadError("boom").kind is FailureKind.PERMANENT

    def test_an_oversized_file_is_permanent(self) -> None:
        assert FileTooLargeError(10, 5).kind is FailureKind.PERMANENT

    def test_kind_can_be_given(self) -> None:
        error = DownloadError("x", kind=FailureKind.TRANSIENT)
        assert error.kind is FailureKind.TRANSIENT


class TestUnexpectedFailure:
    """Exceptions yt-dlp did not raise are never read as unavailable or geo."""

    def test_geo_wording_does_not_make_it_geo_blocked(self) -> None:
        error = unexpected_failure(
            "unexpected error: title 'not available in your country'",
            context="Download failed",
        )
        assert type(error) is DownloadError
        assert error.kind is FailureKind.PERMANENT

    def test_unavailable_wording_does_not_make_it_unavailable(self) -> None:
        error = unexpected_failure("unexpected error: private video", context="x")
        assert type(error) is DownloadError
        assert error.kind is FailureKind.PERMANENT

    def test_a_quoted_private_title_does_not_hide_a_connection_reset(self) -> None:
        # classify() would read "Private video" first; the real cause is the reset.
        error = unexpected_failure(
            "unexpected error: Connection reset by peer while fetching 'Private video'",
            context="Download failed",
        )
        assert error.kind is FailureKind.TRANSIENT

    def test_a_transient_cause_is_still_retried(self) -> None:
        error = unexpected_failure(
            "unexpected error: Connection reset by peer", context="Download failed"
        )
        assert error.kind is FailureKind.TRANSIENT


class TestRedactedCause:
    """The stand-in that replaces yt-dlp's exception as our error's cause."""

    @staticmethod
    def _redact(text: str) -> str:
        return text.replace("secret", "<redacted>")

    def test_every_link_a_traceback_prints_is_kept_and_redacted(self) -> None:
        try:
            try:
                raise OSError("inner secret")
            except OSError as inner:
                raise ValueError("outer secret") from inner
        except ValueError as exc:
            cause = redacted_cause(exc, self._redact)
            frames = exc.__traceback__

        assert type(cause) is UpstreamCause
        outer, inner_link = str(cause).split("\n  from ")
        assert outer == "ValueError: outer <redacted>"
        assert inner_link.startswith("OSError: inner <redacted>\n")
        # The frames survive, so a traceback still shows where it failed: the
        # outer's as the cause's own, the inner's in its text.
        assert cause.__traceback__ is frames
        # Source lines are code, not runtime text: this one names "secret"
        # only because the test's own source does.
        assert 'raise OSError("inner secret")' in inner_link

    def test_a_suppressed_context_is_left_out_as_a_traceback_would(self) -> None:
        try:
            try:
                raise OSError("hidden")
            except OSError:
                raise ValueError("shown") from None
        except ValueError as exc:
            cause = redacted_cause(exc, self._redact)
        assert str(cause) == "ValueError: shown"

    def test_a_cyclic_chain_terminates(self) -> None:
        first, second = ValueError("a"), ValueError("b")
        first.__cause__, second.__cause__ = second, first
        assert str(redacted_cause(first, self._redact)) == (
            "ValueError: a\n  from ValueError: b"
        )

    def test_it_is_not_a_download_error(self) -> None:
        # A caller catching DownloadError must never catch the cause by mistake.
        assert not issubclass(UpstreamCause, DownloadError)
