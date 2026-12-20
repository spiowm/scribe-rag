import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.api.routers import chat
from src.api.schemas import ChatRequest


def stub_chat(monkeypatch) -> AsyncMock:
    """Заглушки БД і доступів; повертає add_message, щоб звірити запис."""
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
    add_message = AsyncMock(return_value=SimpleNamespace(id=1))
    monkeypatch.setattr(chat.chats, "add_message", add_message)
    monkeypatch.setattr(chat.access, "caller", AsyncMock(return_value=(None, [])))
    monkeypatch.setattr(chat.access, "drive_facts", AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "drive_context", lambda _: "")
    monkeypatch.setattr(chat, "tag_sources", AsyncMock(return_value="Відповідь"))
    return add_message


@pytest.mark.parametrize("media", ["ready", "slow", "failure"])
def test_media_does_not_block_status_or_reply(media, monkeypatch):
    stub_chat(monkeypatch)

    async def exercise():
        finish_reply = asyncio.Event()
        release_media = asyncio.Event()
        cancelled = asyncio.Event()

        async def generate(*args, on_event, **kwargs):
            on_event("Збирання джерел")
            await finish_reply.wait()
            return "Відповідь"

        async def pick(text, user_id, bot_id):
            assert bot_id == 1
            try:
                await release_media.wait()
                if media == "failure":
                    raise RuntimeError("fixture")
                return {"type": "sticker", "file_id": "fixture"}
            finally:
                cancelled.set()

        response = await chat.process_message_stream(
            ChatRequest(telegram_id=7, message="Хто такий Тестчук?", bot_id=1),
            chain=SimpleNamespace(mongo=None, generate_reply=generate),
            db=None,
            user=SimpleNamespace(id=7, stickers_enabled=True),
            memes=SimpleNamespace(pick=pick),
        )
        stream = response.body_iterator
        try:
            assert json.loads(await asyncio.wait_for(anext(stream), 1)) == {
                "type": "status",
                "text": "Збирання джерел",
            }
            if media == "ready":
                release_media.set()
                assert json.loads(await asyncio.wait_for(anext(stream), 1)) == {
                    "type": "sticker",
                    "file_id": "fixture",
                }
            reply_event = asyncio.create_task(anext(stream))
            if media == "failure":
                release_media.set()
                await asyncio.wait_for(cancelled.wait(), 1)
                done, _ = await asyncio.wait({reply_event}, timeout=0.05)
                assert not done
            finish_reply.set()
            assert json.loads(await asyncio.wait_for(reply_event, 1))["type"] == "reply"
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
            assert 7 not in chat.BUSY
            assert cancelled.is_set()
        finally:
            await stream.aclose()

    asyncio.run(exercise())


def test_disabled_stickers_skip_media(monkeypatch):
    """Після /stickers добір не запускається й реакція не пишеться в запис."""
    add_message = stub_chat(monkeypatch)
    pick = AsyncMock(return_value={"type": "sticker", "file_id": "fixture"})

    async def generate(*args, on_event, **kwargs):
        # Пауза дає задачі медіа завершитись раніше за відповідь.
        await asyncio.sleep(0.05)
        return "Відповідь"

    async def exercise():
        response = await chat.process_message_stream(
            ChatRequest(telegram_id=7, message="Хто такий Тестчук?", bot_id=1),
            chain=SimpleNamespace(mongo=None, generate_reply=generate),
            db=None,
            user=SimpleNamespace(id=7, stickers_enabled=False),
            memes=SimpleNamespace(pick=pick),
        )
        return [json.loads(line) async for line in response.body_iterator]

    events = asyncio.run(exercise())
    assert [event["type"] for event in events] == ["reply"]
    pick.assert_not_called()
    record = add_message.await_args_list[-1].args[4]
    assert "media" not in record
