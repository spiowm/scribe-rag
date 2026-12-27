"""/digest: вигляд звіту, підписка кнопкою й розсилка за розкладом."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from src.handlers import digest

REPORT = {
    "since": "2026-12-14T08:00:00+00:00",
    "until": "2026-12-21T08:00:00+00:00",
    "letters": [
        {"subject": "[Call] <Хелпери>", "url": "https://x/1", "mentioned": True}
    ],
    "more_letters": 3,
    "mentions": [
        {"title": "Мінетси", "url": "https://x/2", "text": "Тарас <веде> збори"}
    ],
    "drives": [
        {
            "name": "CTF",
            "count": 4,
            "docs": [{"title": "Бюджет", "url": "https://x/3"}],
            "own": True,
        }
    ],
    "more_documents": 2,
}
EMPTY = {**REPORT, "letters": [], "mentions": [], "drives": [], "more_documents": 0}


def test_render_escapes_text_and_counts_the_rest():
    text = digest.render(REPORT)
    assert "14.12–21.12" in text
    assert '<a href="https://x/1">[Call] &lt;Хелпери&gt;</a> — <b>там є ти</b>' in text
    assert "• і ще 3\n" in text
    assert "Тарас &lt;веде&gt; збори" in text
    assert 'CTF: <a href="https://x/3">Бюджет</a> і ще 3' in text
    assert "на інших дисках: ще 2" in text


def test_render_empty_week():
    assert "Тиша" in digest.render(EMPTY)


def test_command_offers_subscription_only_as_a_button():
    message = SimpleNamespace(from_user=SimpleNamespace(id=7), reply=AsyncMock())
    api = SimpleNamespace(
        digest=AsyncMock(return_value={"enabled": False, "report": REPORT}),
        set_digest=AsyncMock(),
    )
    asyncio.run(digest.cmd_digest(message, api))
    api.set_digest.assert_not_awaited()
    markup = message.reply.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "digest:on"


def queue(*items):
    done = {"telegram_id": None, "report": None}
    return AsyncMock(side_effect=[*items, done])


def test_schedule_skips_empty_reports_and_people_outside_the_directory():
    bot = SimpleNamespace(send_message=AsyncMock())
    api = SimpleNamespace(
        next_digest=queue(
            {"telegram_id": 1, "report": EMPTY},
            {"telegram_id": 2, "report": None},
            {"telegram_id": 3, "report": REPORT},
        )
    )
    assert asyncio.run(digest.send_due(bot, api)) == 1
    assert bot.send_message.await_args.args[0] == 3


def test_blocked_bot_turns_the_subscription_off():
    error = TelegramForbiddenError(
        method=SendMessage(chat_id=1, text="x"), message="bot was blocked by the user"
    )
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=error))
    api = SimpleNamespace(
        next_digest=queue({"telegram_id": 1, "report": REPORT}),
        set_digest=AsyncMock(),
    )
    assert asyncio.run(digest.send_due(bot, api)) == 0
    api.set_digest.assert_awaited_once_with(1, False)
