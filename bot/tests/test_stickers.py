import asyncio
import json
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot, Dispatcher, F, Router
from aiogram.methods import AnswerInlineQuery
from aiogram.types import InlineQuery, Update, User

from src.api_client import ApiClient
from src.config import settings
from src.handlers import stickers
from src.private_only import PrivateOnly


def dispatch_inline(
    monkeypatch, response: httpx.Response, offset: str, expected_offset: int
) -> AnswerInlineQuery:
    def backend(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/stickers/search"
        assert request.headers["x-internal-token"] == "fixture-internal-token"
        assert json.loads(request.content) == {
            "telegram_id": 1,
            "bot_id": 42,
            "query": "стікер з Тестчуком",
            "offset": expected_offset,
            "chat_type": "supergroup",
        }
        return response

    async def feed() -> None:
        router = Router()
        router.inline_query.register(
            stickers.search_stickers, F.query.startswith(stickers.PREFIX)
        )
        dispatcher = Dispatcher()
        dispatcher.update.outer_middleware(PrivateOnly())
        dispatcher.include_router(router)
        bot = Bot(token="42:FIXTURE")
        api = ApiClient(base_url="http://backend")
        try:
            await dispatcher.feed_update(
                bot,
                Update(
                    update_id=1,
                    inline_query=InlineQuery(
                        id="inline-query",
                        from_user=User(id=1, is_bot=False, first_name="Fixture"),
                        query=")стікер з Тестчуком",
                        offset=offset,
                        chat_type="supergroup",
                    ),
                ),
                api_client=api,
            )
        finally:
            await api.close()
            await bot.session.close()

    monkeypatch.setattr(settings, "INTERNAL_API_TOKEN", "fixture-internal-token")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(backend)),
    )
    answer = AsyncMock(return_value=True)
    monkeypatch.setattr(Bot, "__call__", answer)
    asyncio.run(feed())
    answer.assert_awaited_once()
    result = answer.await_args.args[0]
    assert isinstance(result, AnswerInlineQuery)
    assert result.is_personal is True
    return result


def test_inline_returns_cached_sticker_and_next_page(monkeypatch):
    answer = dispatch_inline(
        monkeypatch,
        httpx.Response(
            200,
            json={
                "items": [{"id": "unique-id", "file_id": "bot-file-id"}],
                "next_offset": 60,
            },
        ),
        offset="30",
        expected_offset=30,
    )
    [sticker] = answer.results
    assert sticker.type == "sticker"
    assert sticker.id == "unique-id"
    assert sticker.sticker_file_id == "bot-file-id"
    assert answer.next_offset == "60"
    assert answer.cache_time == 5
    assert answer.button is None


@pytest.mark.parametrize(
    ("response", "can_start"),
    [
        (httpx.Response(403), True),
        (httpx.Response(502), False),
        (httpx.Response(200, json={"items": [], "next_offset": None}), False),
    ],
)
def test_inline_empty_for_unverified_or_unavailable(monkeypatch, response, can_start):
    answer = dispatch_inline(monkeypatch, response, offset="invalid", expected_offset=0)
    assert answer.results == []
    assert answer.next_offset == ""
    assert (answer.button is not None) is can_start
    if can_start:
        assert answer.button.start_parameter == "stickers"
