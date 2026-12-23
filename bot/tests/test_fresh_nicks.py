"""Бот шле бекенду актуальний нік і показує власнику застарілі в інфобуці."""

import asyncio
import json

import httpx
import pytest

from src.api_client import ApiClient
from src.handlers.admin import STALE_NICKS, render

STATS = {
    "days": 7,
    "users": 1,
    "users_active": 1,
    "questions": 1,
    "questions_window": 1,
    "questions_today": 0,
    "likes": 0,
    "dislikes": 0,
    "rated": [],
}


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


def test_admin_sees_stale_nicks():
    rows = [
        {"name": "Прикладенко <О>", "infobook": "old_nick", "telegram": "new_nick"},
        {"name": "Зразок Тарас", "infobook": "", "telegram": "zrazok"},
        {"name": "Тестчук Іван", "infobook": "was_here", "telegram": ""},
    ]
    text = render({**STATS, "stale_nicks": rows})
    assert "Прикладенко &lt;О&gt;: @old_nick → @new_nick" in text
    assert "Зразок Тарас: без ніка → @zrazok" in text
    assert "Тестчук Іван: @was_here → без ніка" in text


def test_long_list_is_cut_and_empty_is_hidden():
    row = {"name": "Зразок Тарас", "infobook": "a", "telegram": "b"}
    text = render({**STATS, "stale_nicks": [row] * (STALE_NICKS + 2)})
    assert text.count("Зразок Тарас") == STALE_NICKS
    assert "…і ще 2" in text
    assert "Нік в інфобуці" not in render(STATS)
