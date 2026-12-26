import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.handlers import chat


@pytest.mark.parametrize(
    ("event", "method", "arguments"),
    [
        (
            {"type": "sticker", "file_id": "sticker-id"},
            "answer_sticker",
            {"sticker": "sticker-id", "reply_markup": chat.SEARCH_KEYBOARD},
        ),
        (
            {
                "type": "meme",
                "url": "https://fixture.invalid/meme.jpg",
                "caption": "<мем>",
            },
            "answer_photo",
            {
                "photo": "https://fixture.invalid/meme.jpg",
                "caption": "&lt;мем&gt;",
                "parse_mode": "HTML",
                "reply_markup": chat.SEARCH_KEYBOARD,
            },
        ),
    ],
)
@pytest.mark.parametrize("outcome", ["sent", "failed", "hanging"])
def test_waiting_media_does_not_hold_up_reply(
    monkeypatch, event, method, arguments, outcome
):
    async def run():
        media_started = asyncio.Event()
        media_cancelled = asyncio.Event()

        async def send_media(**kwargs):
            media_started.set()
            if outcome == "failed":
                raise RuntimeError("Telegram fixture failure")
            if outcome == "hanging":
                try:
                    await asyncio.Event().wait()
                finally:
                    media_cancelled.set()

        async def chat_stream(
            message, telegram_id, telegram_username, bot_id, source
        ):
            assert (message, telegram_id, bot_id) == ("Що таке ІЯК?", 42, 1)
            yield event
            await media_started.wait()
            yield {"type": "reply", "text": "Підсумкова відповідь"}

        message = SimpleNamespace(
            chat=SimpleNamespace(id=42),
            from_user=SimpleNamespace(id=42, username="fixture_nick"),
            text="Що таке ІЯК?",
            answer_photo=AsyncMock(),
            answer_sticker=AsyncMock(),
            reply_rich=AsyncMock(),
        )
        send = AsyncMock(side_effect=send_media)
        setattr(message, method, send)
        await asyncio.wait_for(
            chat.handle_chat(
                message,
                SimpleNamespace(chat_stream=chat_stream),
                bot=SimpleNamespace(id=1),
            ),
            timeout=1,
        )
        send.assert_awaited_once_with(**arguments)
        message.reply_rich.assert_awaited_once()
        assert (
            message.reply_rich.await_args.kwargs["rich_message"].markdown
            == "Підсумкова відповідь"
        )
        if outcome == "hanging":
            await asyncio.wait_for(media_cancelled.wait(), timeout=1)

    monkeypatch.setattr(chat.ChatActionSender, "typing", lambda **kwargs: nullcontext())
    asyncio.run(run())


def test_search_button_opens_inline_stickers_here():
    (row,) = chat.SEARCH_KEYBOARD.inline_keyboard
    (button,) = row
    assert button.switch_inline_query_current_chat == ")"
