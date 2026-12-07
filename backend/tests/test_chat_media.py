import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.api.routers import chat
from src.api.schemas import ChatRequest


@pytest.mark.parametrize("early_media", [True, False])
def test_media_does_not_block_status_or_reply(early_media, monkeypatch):
    monkeypatch.setattr(
        chat.chats,
        "get_or_create_session",
        AsyncMock(return_value=SimpleNamespace(id=1)),
    )
    monkeypatch.setattr(
        chat.chats,
        "get_history_window",
        AsyncMock(return_value=chat.chats.Window([], 0, False)),
    )
    monkeypatch.setattr(
        chat.chats, "add_message", AsyncMock(return_value=SimpleNamespace(id=1))
    )
    monkeypatch.setattr(chat.access, "caller", AsyncMock(return_value=(None, [])))
    monkeypatch.setattr(chat.access, "drive_facts", AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "drive_context", lambda _: "")
    monkeypatch.setattr(chat, "tag_sources", AsyncMock(return_value="Відповідь"))

    async def exercise():
        finish_reply = asyncio.Event()
        release_media = asyncio.Event()
        cancelled = asyncio.Event()

        async def generate(*args, on_event, **kwargs):
            on_event("Збирання джерел")
            await finish_reply.wait()
            return "Відповідь"

        async def pick(*args):
            try:
                await release_media.wait()
                return {"type": "sticker", "file_id": "fixture"}
            finally:
                cancelled.set()

        response = await chat.process_message_stream(
            ChatRequest(telegram_id=7, message="Хто такий Тестчук?"),
            chain=SimpleNamespace(mongo=None, generate_reply=generate),
            db=None,
            user=SimpleNamespace(id=7),
            memes=SimpleNamespace(pick=pick),
        )
        stream = response.body_iterator
        try:
            assert json.loads(await asyncio.wait_for(anext(stream), 1)) == {
                "type": "status",
                "text": "Збирання джерел",
            }
            if early_media:
                release_media.set()
                assert json.loads(await asyncio.wait_for(anext(stream), 1)) == {
                    "type": "sticker",
                    "file_id": "fixture",
                }
            finish_reply.set()
            assert (
                json.loads(await asyncio.wait_for(anext(stream), 1))["type"] == "reply"
            )
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
            assert 7 not in chat.BUSY
            assert cancelled.is_set()
        finally:
            await stream.aclose()

    asyncio.run(exercise())
