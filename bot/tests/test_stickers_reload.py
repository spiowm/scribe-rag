"""/stickers_reload: власник бачить, чи перечитався каталог."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.handlers.admin import cmd_stickers_reload


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            {"before": 40, "after": 42},
            "Каталог стікерів перечитано: було 40, стало 42.",
        ),
        (
            {"error": "stickers_not_loaded"},
            "Каталог стікерів не перечитано, лишається те, що було: stickers_not_loaded",
        ),
    ],
)
def test_reply_tells_the_result(data, expected):
    message = SimpleNamespace(from_user=SimpleNamespace(id=7), reply=AsyncMock())
    api_client = SimpleNamespace(admin_call=AsyncMock(return_value=data))

    asyncio.run(cmd_stickers_reload(message, api_client))

    api_client.admin_call.assert_awaited_once_with("stickers/reload", 7)
    message.reply.assert_awaited_once_with(expected)
