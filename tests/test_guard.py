"""The shared start of every command: admission, rate limit, progress."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot import guard
from src.bot.guard import RATE_LIMIT_REPLY, admit, is_allowed, is_editor
from src.bot.progress import Step, StepStatus
from src.config import Settings


def _settings(allowed=(), editors=(), rate_limit=5) -> MagicMock:
    settings = MagicMock(spec=Settings)
    settings.ALLOWED_USER_IDS = list(allowed)
    settings.TIMESTAMP_EDITOR_IDS = list(editors)
    settings.RATE_LIMIT_PER_MINUTE = rate_limit
    return settings


def _context(settings) -> MagicMock:
    context = MagicMock()
    context.bot = MagicMock()
    context.bot.send_message = AsyncMock(return_value=MagicMock(message_id=7))
    context.bot.edit_message_text = AsyncMock()
    context.bot_data = {
        "settings": settings,
        "cache": MagicMock(),
        "downloader": MagicMock(),
    }
    return context


def _update(user_id=1, text="hi") -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.message.text = text
    update.message.chat_id = 10
    update.message.message_id = 20
    update.message.reply_text = AsyncMock()
    return update


@pytest.fixture(autouse=True)
def _fresh_rate_limit():
    guard._user_request_times.clear()
    yield
    guard._user_request_times.clear()


class TestAccessRules:
    def test_an_empty_allowlist_admits_everyone(self) -> None:
        assert is_allowed(42, _settings(allowed=())) is True

    def test_the_allowlist_rejects_strangers(self) -> None:
        assert is_allowed(42, _settings(allowed=(1,))) is False

    def test_an_empty_editor_list_admits_nobody(self) -> None:
        assert is_editor(42, _settings(editors=())) is False

    def test_a_listed_editor_is_admitted(self) -> None:
        assert is_editor(42, _settings(editors=(42,))) is True


class TestAdmit:
    def test_no_user_or_message_is_not_a_request(self) -> None:
        update = _update()
        update.message = None
        assert admit(update, _context(_settings()), label="x") is None

    def test_a_stranger_is_rejected_silently(self) -> None:
        update = _update(user_id=99)
        assert admit(update, _context(_settings(allowed=(1,))), label="x") is None
        update.message.reply_text.assert_not_called()

    def test_first_url_finds_the_media_link(self) -> None:
        request = admit(
            _update(text="look https://youtu.be/dQw4w9WgXcQ"),
            _context(_settings()),
            label="x",
        )
        assert request is not None
        url = request.first_url()
        assert url is not None and url.video_id == "dQw4w9WgXcQ"


class TestRateSlot:
    async def test_over_the_limit_replies_and_refuses(self) -> None:
        update = _update()
        request = admit(update, _context(_settings(rate_limit=1)), label="x")
        assert request is not None
        assert await request.take_rate_slot() is True
        assert await request.take_rate_slot() is False
        update.message.reply_text.assert_awaited_once_with(RATE_LIMIT_REPLY)


class TestProgressBlock:
    async def test_an_escaping_error_is_shown_and_suppressed(self, monkeypatch) -> None:
        request = admit(_update(), _context(_settings()), label="x")
        assert request is not None
        seen: list[tuple[Step, StepStatus, str]] = []

        async def record(self, step, status, detail=""):
            seen.append((step, status, detail))

        monkeypatch.setattr(guard.ProgressManager, "set_step", record)
        async with request.progress("handle_x"):
            raise RuntimeError("boom")

        assert seen == [
            (Step.UPLOADING, StepStatus.ERROR, "An unexpected error occurred")
        ]
