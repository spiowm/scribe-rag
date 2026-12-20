"""/stickers: перемикає реакцію перед відповіддю й каже, як повернути."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.handlers.commands import cmd_stickers


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [
        (False, "Стікери й меми вимкнено. /stickers — увімкнути знову"),
        (True, "Стікери й меми знову з тобою. /stickers — вимкнути"),
        (None, "Спершу підтверди, що ти член BEST Lviv: /start"),
    ],
)
def test_reply_matches_new_state(enabled, expected):
    message = SimpleNamespace(from_user=SimpleNamespace(id=7), reply=AsyncMock())
    api_client = SimpleNamespace(toggle_stickers=AsyncMock(return_value=enabled))

    asyncio.run(cmd_stickers(message, api_client))

    api_client.toggle_stickers.assert_awaited_once_with(7)
    message.reply.assert_awaited_once_with(expected)
