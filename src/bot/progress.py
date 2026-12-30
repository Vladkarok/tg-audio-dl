"""Live status message manager for the Telegram bot."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from enum import Enum

from telegram import Bot
from telegram.error import BadRequest, TelegramError

from src.downloader.client import DownloadProgress, DownloadStatus

logger = logging.getLogger(__name__)

FINISH_DELAY_SECONDS = 2.0

# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Step(Enum):
    RECEIVED = "received"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    UPLOADING = "uploading"


class StepStatus(Enum):
    PENDING = "pending"
    ACTIVE = "active"
    DONE = "done"
    ERROR = "error"


_STATUS_ICONS: dict[StepStatus, str] = {
    StepStatus.PENDING: "⏳",
    StepStatus.ACTIVE: "⏳",
    StepStatus.DONE: "✅",
    StepStatus.ERROR: "❌",
}

_STEP_ACTIVE_ICONS: dict[Step, str] = {
    Step.RECEIVED: "⏳",
    Step.DOWNLOADING: "⬇️",
    Step.PROCESSING: "🔄",
    Step.UPLOADING: "⬆️",
}

STEP_LABELS: dict[Step, str] = {
    Step.RECEIVED: "Link received",
    Step.DOWNLOADING: "Downloading audio",
    Step.PROCESSING: "Processing",
    Step.UPLOADING: "Uploading to Telegram",
}


def step_icon(step: Step, status: StepStatus) -> str:
    """Return the icon for a step+status combination."""
    if status == StepStatus.ACTIVE:
        return _STEP_ACTIVE_ICONS[step]
    return _STATUS_ICONS[status]


# The shortest gap between two edits of one message.
_DEBOUNCE_SECONDS: float = 1.0
# How often a caller waiting on an edit in flight checks whether it landed.
_EDIT_POLL_SECONDS: float = 1.0
# A playlist track's title in the header, cut so it stays on one line.
_PLAYLIST_TITLE_MAX = 80


# ---------------------------------------------------------------------------
# ProgressManager
# ---------------------------------------------------------------------------


class ProgressManager:
    """Manages a live Telegram status message updated step-by-step."""

    def __init__(self, bot: Bot, chat_id: int, reply_to_message_id: int) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._reply_to_message_id = reply_to_message_id
        self._message_id: int | None = None
        self._last_edit_time: float = 0.0
        # True while an edit_message_text call is awaiting a response. Bounds
        # concurrent edits to one so a slow/stalled Bot API cannot drain the
        # HTTPX connection pool (the failure that took the bot down once).
        self._edit_in_flight: bool = False
        self._playlist_track: int | None = None
        self._playlist_total: int | None = None
        self._playlist_track_title: str | None = None
        self._animation_tasks: dict[Step, asyncio.Task[None]] = {}
        # Set by edit_text: a final message (usually an error) that replaces
        # the rendered steps from then on, so a flush already in flight cannot
        # put stale progress back over it.
        self._final_text: str | None = None
        # Task that flushes a pending edit after the debounce window expires.
        # Ensures the last state update is always sent even if it arrives while
        # the debounce window is active.
        self._deferred_flush_task: asyncio.Task[None] | None = None

        # Initialise step state: RECEIVED=DONE, rest=PENDING
        self._steps: dict[Step, tuple[StepStatus, str]] = {
            Step.RECEIVED: (StepStatus.DONE, ""),
            Step.DOWNLOADING: (StepStatus.PENDING, ""),
            Step.PROCESSING: (StepStatus.PENDING, ""),
            Step.UPLOADING: (StepStatus.PENDING, ""),
        }

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def create(self) -> ProgressManager:
        """Send the initial status message. Returns self."""
        msg = await self._bot.send_message(
            chat_id=self._chat_id,
            text=self.render(),
            reply_to_message_id=self._reply_to_message_id,
        )
        self._message_id = msg.message_id
        return self

    async def found_in_cache(self) -> None:
        await self.set_step(Step.DOWNLOADING, StepStatus.DONE, "Found in cache")

    async def downloading(self, detail: str = "") -> None:
        # A stale file_id or the previous playlist entry may still be animating.
        for step in (Step.PROCESSING, Step.UPLOADING):
            await self._stop_animation(step)
            self._steps[step] = (StepStatus.PENDING, "")
        await self.set_step(Step.DOWNLOADING, StepStatus.ACTIVE, detail)

    async def download_progress(self, event: DownloadProgress) -> None:
        if event.status == DownloadStatus.RETRYING:
            wait = event.retry_after_seconds or 0
            await self.set_step(
                Step.DOWNLOADING,
                StepStatus.ACTIVE,
                f"Download was refused, retrying in {wait}s…",
            )
        else:
            await self.set_downloading_progress(event.percentage)

    async def downloaded(self) -> None:
        await self.set_step(Step.DOWNLOADING, StepStatus.DONE)

    async def processing(self, detail: str = "") -> None:
        await self.stop_upload_animation()
        self._steps[Step.UPLOADING] = (StepStatus.PENDING, "")
        await self.set_step(Step.PROCESSING, StepStatus.ACTIVE, detail)
        if not detail:
            await self.start_animation(Step.PROCESSING)

    async def processed(self, detail: str = "") -> None:
        await self.set_step(Step.PROCESSING, StepStatus.DONE, detail)

    async def uploading(self) -> None:
        await self.set_step(Step.UPLOADING, StepStatus.ACTIVE)
        await self.start_upload_animation()

    async def upload_failed(self, detail: str) -> None:
        await self.set_step(Step.UPLOADING, StepStatus.ERROR, detail)

    async def fail(self, text: str) -> None:
        """Replace all phases with a persistent error summary."""
        await self._stop_background()
        try:
            await self.edit_text(text)
        except Exception:
            logger.exception("Failed to edit error message")

    async def finish(self) -> None:
        await self.set_step(Step.UPLOADING, StepStatus.DONE)
        await asyncio.sleep(FINISH_DELAY_SECONDS)
        await self.delete()

    async def set_step(
        self,
        step: Step,
        status: StepStatus,
        detail: str = "",
    ) -> None:
        """Update a step's status and optional detail. Debounced to 1 edit/sec."""
        if status in (StepStatus.DONE, StepStatus.ERROR):
            await self._stop_animation(step)
        self._steps[step] = (status, detail)
        await self._maybe_edit()

    async def start_animation(self, step: Step) -> None:
        """Start cycling dots animation on the given step."""
        if step in self._animation_tasks:
            return
        self._animation_tasks[step] = asyncio.create_task(self._animate(step))

    async def start_upload_animation(self) -> None:
        """Start cycling dots animation on the UPLOADING step."""
        await self.start_animation(Step.UPLOADING)

    async def _stop_animation(self, step: Step) -> None:
        """Cancel animation task for a step if running."""
        task = self._animation_tasks.pop(step, None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def stop_upload_animation(self) -> None:
        """Cancel the upload animation task."""
        await self._stop_animation(Step.UPLOADING)

    async def _animate(self, step: Step) -> None:
        """Cycle: '.' -> '..' -> '...' -> '.' every second."""
        dots_cycle = [".", "..", "..."]
        idx = 0
        try:
            while True:
                self._steps[step] = (StepStatus.ACTIVE, dots_cycle[idx % 3])
                await self._maybe_edit()
                # Use a real event-loop future so the loop yields even when
                # asyncio.sleep is mocked in tests.
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[None] = loop.create_future()
                loop.call_later(
                    1.0,
                    lambda f=fut: f.set_result(None) if not f.done() else None,  # type: ignore[misc]
                )
                await fut
                idx += 1
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("Animation error for step %s", step, exc_info=True)

    async def set_downloading_progress(self, percentage: float | None) -> None:
        """Update DOWNLOADING step with a percentage value. Debounced."""
        detail = f"{percentage:.0f}%" if percentage is not None else ""
        self._steps[Step.DOWNLOADING] = (StepStatus.ACTIVE, detail)
        await self._maybe_edit()

    async def set_playlist_context(
        self,
        track_index: int,
        total_tracks: int,
        track_title: str | None = None,
    ) -> None:
        """Set playlist header (Track X / Y) with optional track title."""
        self._playlist_track = track_index
        self._playlist_total = total_tracks
        self._playlist_track_title = track_title
        await self._maybe_edit()

    async def edit_text(self, text: str) -> None:
        """Replace the progress message with *text* and keep it there.

        Used for error summaries. The text sticks: any flush that was already
        in flight, or lands later, renders *text* rather than the step list,
        so the user is not shown stale progress over the reason it failed.

        Goes through the same one-edit-at-a-time path as every other update.
        Calling the Bot API directly here would put a second concurrent edit
        on the same message, which is what exhausted the HTTPX pool once.
        """
        await self._cancel_deferred_flush()
        self._final_text = text
        await self._wait_for_edit_in_flight()
        # The in-flight edit may have just rendered _final_text itself; send
        # it anyway rather than reason about whether it did.
        self._last_edit_time = 0.0
        await self._flush_edit()

    async def _wait_for_edit_in_flight(self) -> None:
        """Return once no edit of this message is in flight."""
        while self._edit_in_flight:
            await asyncio.sleep(_EDIT_POLL_SECONDS)

    async def _cancel_deferred_flush(self) -> None:
        """Stop the pending trailing flush, if there is one."""
        task = self._deferred_flush_task
        if task is None:
            return
        self._deferred_flush_task = None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def close(self) -> None:
        """Stop every background task this manager owns, leaving the message.

        Called when a request ends badly: the error stays on screen, but
        nothing keeps editing it. Without this, an animation started just
        before the failure goes on editing the message once a second for the
        life of the process, each tick competing for the HTTPX pool.

        A state still waiting in the deferred flush is sent first, once. It is
        usually the error itself: updates arrive faster than the debounce
        while work is going on, so cancelling the flush would leave the user
        looking at stale progress instead of the reason it failed.
        """
        had_pending = await self._stop_background()
        if had_pending:
            await self._wait_for_edit_in_flight()
            await self._flush_edit()
        # An edit that was already in flight (a progress hook's) can schedule a
        # trailing flush when it lands. Nothing may outlive close().
        await self._cancel_deferred_flush()

    async def _stop_background(self) -> bool:
        """Cancel animations and the deferred flush; say if one was pending.

        Animations go first: cancelling the flush awaits it, and a still
        running animation tick could schedule a fresh one in that gap, which
        would then outlive close().
        """
        for step in list(self._animation_tasks):
            await self._stop_animation(step)
        had_pending = self._deferred_flush_task is not None
        await self._cancel_deferred_flush()
        return had_pending

    async def delete(self) -> None:
        """Stop all background tasks and delete the status message."""
        # No final render: the message is about to go, so it would only cost
        # a request.
        await self._stop_background()
        message_id, self._message_id = self._message_id, None
        # Cleared first: a flush that slips through now renders nothing
        # rather than editing a message that is about to stop existing.
        if message_id is not None:
            with contextlib.suppress(Exception):
                await self._bot.delete_message(
                    chat_id=self._chat_id, message_id=message_id
                )

    def render(self) -> str:
        """Render current state to a message text string. Pure function, no I/O."""
        if self._playlist_track is not None and self._playlist_total is not None:
            header = (
                f"🎵 Playlist — Track {self._playlist_track} / {self._playlist_total}"
            )
            if self._playlist_track_title:
                title = self._playlist_track_title[:_PLAYLIST_TITLE_MAX]
                header = f"{header}\n📄 {title}"
        else:
            header = "🎵 Processing your request..."

        lines = [header, ""]
        for step in Step:
            status, detail = self._steps[step]
            icon = step_icon(step, status)
            label = STEP_LABELS[step]
            if detail:
                lines.append(f"{icon} {label}... {detail}")
            elif status == StepStatus.ACTIVE:
                lines.append(f"{icon} {label}...")
            else:
                lines.append(f"{icon} {label}")

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _maybe_edit(self) -> None:
        """Edit the message now, or schedule a trailing flush if we cannot.

        We defer when inside the debounce window OR when an edit is already in
        flight. Bounding concurrent edits to one is what stops a slow Bot API
        from piling up edit calls and exhausting the HTTPX connection pool; the
        deferred flush still guarantees the latest state is sent afterwards.
        """
        if self._message_id is None:
            return

        now = time.monotonic()
        elapsed = now - self._last_edit_time
        if elapsed < _DEBOUNCE_SECONDS or self._edit_in_flight:
            self._schedule_deferred_flush(max(0.0, _DEBOUNCE_SECONDS - elapsed))
            return

        await self._flush_edit()

    def _schedule_deferred_flush(self, delay: float) -> None:
        """Ensure exactly one trailing flush is pending.

        A deferred flush that is itself running its edit counts as finished:
        it rendered the state before this call, so a new one is needed.
        """
        task = self._deferred_flush_task
        if task is None or task.done() or task is asyncio.current_task():
            self._deferred_flush_task = asyncio.create_task(self._deferred_flush(delay))

    async def _deferred_flush(self, delay: float) -> None:
        """Wait out the debounce window and any in-flight edit, then flush."""
        try:
            await asyncio.sleep(delay)
            await self._wait_for_edit_in_flight()
            await self._flush_edit()
        except asyncio.CancelledError:
            pass
        finally:
            # Only now, so that until this returns the task is still
            # cancellable and _schedule_deferred_flush sees one pending.
            if self._deferred_flush_task is asyncio.current_task():
                self._deferred_flush_task = None

    async def _flush_edit(self) -> None:
        """Perform the actual edit_message_text call — one at a time."""
        if self._message_id is None or self._edit_in_flight:
            return
        self._edit_in_flight = True
        # Advance the debounce clock BEFORE awaiting so concurrent callers
        # defer instead of each launching their own edit while this one runs.
        self._last_edit_time = time.monotonic()
        sent_text = self._final_text or self.render()
        try:
            await self._bot.edit_message_text(
                chat_id=self._chat_id,
                message_id=self._message_id,
                text=sent_text,
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                logger.warning("Failed to edit progress message: %s", exc)
        except TelegramError as exc:
            # Network / pool / timeout — never let a progress edit crash the
            # download or the event loop.
            logger.warning("Progress edit failed (non-fatal): %s", exc)
        finally:
            self._edit_in_flight = False
            self._last_edit_time = time.monotonic()
        # A state set while this edit was in flight could not be in it, and a
        # deferred flush asked for meanwhile may have been this very call. Make
        # sure a trailing edit picks it up.
        if (
            self._message_id is not None
            and (self._final_text or self.render()) != sent_text
        ):
            self._schedule_deferred_flush(_DEBOUNCE_SECONDS)
