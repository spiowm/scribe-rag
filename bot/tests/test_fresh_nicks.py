"""Бот шле бекенду актуальний нік."""

import asyncio
import json

import httpx
import pytest

from src.api_client import ApiClient

@pytest.mark.parametrize("nick", ["fixture_nick", ""])
def test_start_and_question_carry_nick(nick):
    bodies = []

    def backend(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200 if request.url.path == "/chat/stream" else 403)

    async def run() -> None:
        api = ApiClient(base_url="http://backend")
        await api.close()
        api._client = httpx.AsyncClient(
            base_url="http://backend", transport=httpx.MockTransport(backend)
        )
        await api.me(7, nick)
        async for _ in api.chat_stream("Питання", 7, nick):
            pass
        await api.close()

    asyncio.run(run())
    assert [body["telegram_username"] for body in bodies] == [nick, nick]
