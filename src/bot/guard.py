"""Who may use the bot, how often, and the request a handler works with.

Every command handler starts the same way: check the update has a user and a
message, check the allowlist, find the URL, take a rate-limit slot, open a
progress message, and turn an unexpected exception into an error state on that
message. :func:`admit` and :class:`Request` hold that sequence once, so a
handler only says what is specific to it.

The two access rules differ on purpose:

- the allowlist fails open: an empty ``ALLOWED_USER_IDS`` admits everyone;
- the timestamp-editor list fails closed: an empty ``TIMESTAMP_EDITOR_IDS``
  admits nobody, because hand-entered chapters are stored per track and shown
  to everyone who requests it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

from telegram import Bot, Message, Update
from telegram.ext import ContextTypes

from src.bot.deps import BotDeps, deps
from src.bot.progress import ProgressManager, Step, StepStatus
from src.config import Settings
from src.downloader.url_parser import ParsedURL, extract_media_urls

logger = logging.getLogger(__name__)

RATE_LIMIT_REPLY = "You have reached the rate limit. Please wait a minute."

# In-memory sliding-window rate limit: user_id -> request timestamps.
_user_request_times: dict[int, list[float]] = {}
_rate_limit_lock = asyncio.Lock()
_rate_limit_request_count: int = 0
_RATE_LIMIT_CLEANUP_INTERVAL: int = 20


def is_allowed(user_id: int, settings: Settings) -> bool:
    """Return True if *user_id* is permitted (or the allowlist is empty)."""
    allowed = settings.ALLOWED_USER_IDS
    return not allowed or user_id in allowed


def is_editor(user_id: int, settings: Settings) -> bool:
    """Return True if *user_id* may write manual chapters. Fails closed."""
    return user_id in settings.TIMESTAMP_EDITOR_IDS


async def consume_rate_limit(user_id: int, settings: Settings) -> bool:
    """Atomically check and record the per-user sliding-window rate limit.

    Returns True when the request fits in the 60-second window (a slot has
    been taken), False when the user is over the limit.
    """
    async with _rate_limit_lock:
        global _rate_limit_request_count  # noqa: PLW0603
        rate_limit: int = settings.RATE_LIMIT_PER_MINUTE
        now = time.monotonic()
        timestamps = _user_request_times.get(user_id, [])
        recent = [t for t in timestamps if now - t < 60.0]
        if len(recent) >= rate_limit:
            if recent:
                _user_request_times[user_id] = recent
            else:
                _user_request_times.pop(user_id, None)
            return False
        recent.append(now)
        _user_request_times[user_id] = recent

        # Periodic cleanup of stale entries to prevent unbounded growth
        _rate_limit_request_count += 1
        if _rate_limit_request_count >= _RATE_LIMIT_CLEANUP_INTERVAL:
            _rate_limit_request_count = 0
            stale_uids = [
                uid
                for uid, ts in _user_request_times.items()
                if not any(now - t < 60.0 for t in ts)
            ]
            for uid in stale_uids:
                del _user_request_times[uid]
    return True


@dataclass(frozen=True)
class Request:
    """An admitted command: who sent it, what they sent, what the bot has."""

    message: Message
    user_id: int
    bot: Bot
    deps: BotDeps

    @property
    def settings(self) -> Settings:
        return self.deps.settings

    @property
    def text(self) -> str:
        return self.message.text or ""

    @property
    def is_editor(self) -> bool:
        return is_editor(self.user_id, self.settings)

    def first_url(self, text: str | None = None) -> ParsedURL | None:
        """The first supported media URL in *text* (default: the message)."""
        parsed = extract_media_urls(self.text if text is None else text)
        return parsed[0] if parsed else None

    async def reply(self, text: str) -> Message:
        return await self.message.reply_text(text)

    async def take_rate_slot(self) -> bool:
        """Take a rate-limit slot, or tell the user to wait and return False.

        Handlers call this after their own validation, so a malformed command
        does not cost the user a slot.
        """
        if await consume_rate_limit(self.user_id, self.settings):
            return True
        await self.reply(RATE_LIMIT_REPLY)
        return False

    @contextlib.asynccontextmanager
    async def progress(self, label: str) -> AsyncIterator[ProgressManager]:
        """Open a progress message for this request.

        An exception escaping the block is logged and shown on the progress
        message as an error, then suppressed: the user sees what happened and
        the bot keeps running.
        """
        progress = ProgressManager(
            self.bot,
            chat_id=self.message.chat_id,
            reply_to_message_id=self.message.message_id,
        )
        await progress.create()
        try:
            yield progress
        except Exception:
            logger.exception("Unexpected error in %s for user %d", label, self.user_id)
            with contextlib.suppress(Exception):
                await progress.set_step(
                    Step.UPLOADING, StepStatus.ERROR, "An unexpected error occurred"
                )
        finally:
            # Whatever happened, stop the background edits. An animation left
            # running would keep editing this message for the life of the
            # process, each tick taking a connection from the pool.
            with contextlib.suppress(Exception):
                await progress.close()


def admit(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, label: str
) -> Request | None:
    """Return the request if a permitted user sent a message, else None.

    Rejections of users outside the allowlist are logged and get no reply.
    """
    if update.effective_user is None or update.message is None:
        return None
    request = Request(
        message=update.message,
        user_id=update.effective_user.id,
        bot=context.bot,
        deps=deps(context),
    )
    if not is_allowed(request.user_id, request.settings):
        logger.warning(
            "Rejected %s from user %d (not in ALLOWED_USER_IDS)",
            label,
            request.user_id,
        )
        return None
    return request
