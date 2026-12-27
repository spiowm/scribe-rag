"""Картка інфобук-бота: ключ людини, питання за ним і позначка джерела."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api.routers import chat
from src.api.schemas import CardRequest, ChatRequest
from src.connectors.mongo import MongoConnector, card_key
from tests.test_chat_media import stub_chat

MEMBERS = [
    {"first_name": "Тарас", "last_name": "Зразок"},
    {"first_name": "Олена ", "last_name": "Прикладенко"},
]


def directory() -> MongoConnector:
    async def find(*_args):
        for member in MEMBERS:
            yield member

    mongo = MongoConnector.__new__(MongoConnector)
    mongo._members = SimpleNamespace(find=find)
    return mongo


def test_key_matches_infobook_bot():
    # Формула спільна з інфобук-ботом (assistant_link): інше значення тут означає,
    # що кнопки на вже надісланих картках перестануть працювати.
    member = {"first_name": "Олена", "last_name": "Прикладенко"}
    assert card_key(member) == "54ad9241f397e2c4"
    assert card_key({"first_name": " олена", "last_name": "Прикладенко "}) == "54ad9241f397e2c4"


def test_card_gives_question():
    request = CardRequest(telegram_id=7, key=card_key(MEMBERS[1]))
    assert asyncio.run(chat.card_question(request, directory())) == {
        "question": "Розкажи все про людину: Олена Прикладенко"
    }


@pytest.mark.parametrize("key", ["", "0" * 16, "не ключ"])
def test_unknown_card_is_404(key):
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            chat.card_question(CardRequest(telegram_id=7, key=key), directory())
        )
    assert error.value.status_code == 404


@pytest.mark.parametrize("source", ["infobook", None])
def test_source_goes_into_run_record(monkeypatch, source):
    add_message = stub_chat(monkeypatch)

    async def exercise():
        response = await chat.process_message_stream(
            ChatRequest(telegram_id=7, message="Розкажи", bot_id=1, source=source),
            chain=SimpleNamespace(
                mongo=None, generate_reply=AsyncMock(return_value="Відповідь")
            ),
            db=AsyncMock(),
            user=SimpleNamespace(id=7, stickers_enabled=False),
            memes=SimpleNamespace(pick=AsyncMock()),
        )
        return [json.loads(line) async for line in response.body_iterator]

    assert asyncio.run(exercise())[-1]["type"] == "reply"
    assert add_message.await_args_list[-1].args[4].get("source") == source
