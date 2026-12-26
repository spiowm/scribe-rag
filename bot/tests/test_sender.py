"""Нову людину бекенд упізнає за ніком, тож нік має йти з будь-якою командою."""

import asyncio
from datetime import datetime
from functools import partial

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Chat, InlineQuery, Message, Update, User

from src.api_client import SENDER_NICK, ApiClient
from src.handlers import (
    chat,
    commands,
    digest,
    drives,
    inline_ask,
    onboarding,
    stickers,
)
from src.private_only import PrivateOnly
from src.sender import Sender

ROUTERS = [
    module.router
    for module in (commands, onboarding, drives, digest, inline_ask, stickers, chat)
]


def send(monkeypatch, nick: str | None, **update) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def backend(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(403)

    async def call(self, method, request_timeout=None):
        if type(method).__name__ == "GetMe":
            return User(id=42, is_bot=True, first_name="Bot", username="fixture_bot")
        return True

    user = User(id=1, is_bot=False, first_name="Fixture", username=nick)
    if text := update.get("text"):
        event = {
            "message": Message(
                message_id=1,
                date=datetime.now(),
                chat=Chat(id=1, type="private"),
                from_user=user,
                text=text,
            )
        }
    else:
        event = {
            "inline_query": InlineQuery(
                id="1", from_user=user, query=update["query"], offset=""
            )
        }

    async def run() -> None:
        dispatcher = Dispatcher()
        dispatcher.update.outer_middleware(PrivateOnly())
        dispatcher.update.outer_middleware(Sender())
        dispatcher.include_routers(*ROUTERS)
        bot = Bot(token="42:FIXTURE")
        api = ApiClient(base_url="http://backend")
        try:
            await dispatcher.feed_update(
                bot, Update(update_id=1, **event), api_client=api
            )
        finally:
            await api.close()
            await bot.session.close()
            for router in ROUTERS:
                router._parent_router = None

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(backend)),
    )
    monkeypatch.setattr(Bot, "__call__", call)
    asyncio.run(run())
    return requests


@pytest.mark.parametrize(
    "update",
    [{"text": t} for t in ("/start", "/start ib_0123456789abcdef", "/mcp_login")]
    + [{"text": t} for t in ("/new", "/drives", "/digest", "/stickers", "питання")]
    + [{"query": ")кіт"}, {"query": "статут"}],
    ids=lambda update: next(iter(update.values())),
)
def test_every_request_carries_nick(monkeypatch, update):
    requests = send(monkeypatch, "Some_Nick", **update)
    assert requests
    assert {r.headers.get("X-Telegram-Username") for r in requests} == {"Some_Nick"}


def test_missing_nick_is_empty_and_does_not_leak(monkeypatch):
    requests = send(monkeypatch, None, text="/drives")
    assert [r.headers["X-Telegram-Username"] for r in requests] == [""]
    assert SENDER_NICK.get() is None
