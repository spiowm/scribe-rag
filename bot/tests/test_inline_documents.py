import asyncio
import json
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerInlineQuery
from aiogram.types import InlineQuery, Update, User

from src.api_client import ApiClient
from src.config import settings
from src.handlers import documents, stickers
from src.private_only import PrivateOnly


def dispatch(monkeypatch, text: str, backend) -> AnswerInlineQuery:
    async def feed() -> None:
        dispatcher = Dispatcher()
        dispatcher.update.outer_middleware(PrivateOnly())
        # Порядок як у main.py: документи за префіксом, стікери — решта.
        dispatcher.include_router(documents.router)
        dispatcher.include_router(stickers.router)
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
                        query=text,
                        offset="",
                        chat_type="group",
                    ),
                ),
                api_client=api,
            )
        finally:
            await api.close()
            await bot.session.close()
            # Роутери модульні: відв'язати від диспетчера для наступного тесту.
            documents.router._parent_router = None
            stickers.router._parent_router = None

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


def test_question_mark_searches_documents(monkeypatch):
    def backend(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/documents/inline"
        assert json.loads(request.content) == {
            "telegram_id": 1,
            "query": "як стати фулом",
            "chat_type": "group",
        }
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "doc-id",
                        "title": "Як стати <фулом>",
                        "url": "https://example.org/a?b=1&c=2",
                        "path": "Хендбуки",
                        "snippet": "Кроки до фулства",
                    }
                ]
            },
        )

    answer = dispatch(monkeypatch, "?як стати фулом", backend)
    [article] = answer.results
    assert article.type == "article"
    assert article.title == "Як стати <фулом>"
    assert article.description == "Хендбуки\nКроки до фулства"
    content = article.input_message_content
    assert content.parse_mode == "HTML"
    assert content.message_text == (
        '📄 <a href="https://example.org/a?b=1&amp;c=2">Як стати &lt;фулом&gt;</a>'
        "\nХендбуки"
    )
    assert "Кроки" not in content.message_text
    assert content.link_preview_options.is_disabled
    assert answer.cache_time == 30


@pytest.mark.parametrize(
    ("response", "can_start"),
    [(httpx.Response(403), True), (httpx.Response(502), False)],
)
def test_documents_empty_for_unverified_or_unavailable(
    monkeypatch, response, can_start
):
    answer = dispatch(monkeypatch, "?бюджет", lambda request: response)
    assert answer.results == []
    assert (answer.button is not None) is can_start


def test_plain_query_still_searches_stickers(monkeypatch):
    def backend(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/stickers/search"
        return httpx.Response(200, json={"items": [], "next_offset": None})

    dispatch(monkeypatch, "сігмачад", backend)
