"""Повтор надсилання, яке Телеграм не прийняв із причин, що минають самі."""

import asyncio
from collections.abc import Awaitable, Callable

from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter


async def send_with_retry[T](send: Callable[[], Awaitable[T]]) -> T:
    """Повторює один раз після ліміту частоти чи обриву мережі.

    Після обриву невідомо, чи повідомлення дійшло, тож зрідка буде дубль: це
    краще, ніж мовчки загублена відповідь.
    """
    try:
        return await send()
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
    except TelegramNetworkError:
        await asyncio.sleep(1)
    return await send()
