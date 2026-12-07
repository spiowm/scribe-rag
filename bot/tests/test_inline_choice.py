import asyncio
import json
from functools import partial

import httpx
import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.types import ChosenInlineResult, Update, User

from src.api_client import ApiClient
from src.config import settings
from src.handlers import inline_choice
from src.private_only import PrivateOnly


def feed_choice(monkeypatch, query: str, status: int = 204) -> list[dict]:
    sent: list[dict] = []

    def backend(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/inline/chosen"
        assert request.headers["x-internal-token"] == "fixture-internal-token"
        sent.append(json.loads(request.content))
        return httpx.Response(status)

    async def feed() -> None:
        router = Router()
        router.chosen_inline_result.register(inline_choice.record_choice)
        dispatcher = Dispatcher()
        # Без чату PrivateOnly відкинув би оновлення, тож перевірка разом з ним.
        dispatcher.update.outer_middleware(PrivateOnly())
        dispatcher.include_router(router)
        bot = Bot(token="42:FIXTURE")
        api = ApiClient(base_url="http://backend")
        try:
            await dispatcher.feed_update(
                bot,
                Update(
                    update_id=1,
                    chosen_inline_result=ChosenInlineResult(
                        result_id="abc",
                        from_user=User(id=1, is_bot=False, first_name="Fixture"),
                        query=query,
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
    asyncio.run(feed())
    return sent


@pytest.mark.parametrize(
    ("query", "kind", "sent_query"),
    [("го покурим", "sticker", "го покурим"), ("?статут", "document", "статут")],
)
def test_choice_goes_to_backend_with_its_kind(monkeypatch, query, kind, sent_query):
    assert feed_choice(monkeypatch, query) == [
        {"telegram_id": 1, "kind": kind, "query": sent_query, "result_id": "abc"}
    ]


def test_backend_failure_does_not_break_the_bot(monkeypatch):
    assert len(feed_choice(monkeypatch, "го", status=500)) == 1
