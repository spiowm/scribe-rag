"""Вибір з інлайн-видачі стікерів: бекенд записує, що людина надіслала в чат.

Telegram надсилає це оновлення, лише якщо в BotFather увімкнено
/setinlinefeedback. Збій запису людина не помічає: стікер уже в чаті.
"""

import logging

import httpx
from aiogram import Router
from aiogram.types import ChosenInlineResult

from src.api_client import ApiClient
from src.handlers.stickers import PREFIX

logger = logging.getLogger(__name__)
router = Router()


@router.chosen_inline_result()
async def record_choice(chosen: ChosenInlineResult, api_client: ApiClient) -> None:
    query = chosen.query.lstrip(PREFIX).strip()
    try:
        await api_client.inline_chosen(
            chosen.from_user.id, "sticker", query, chosen.result_id
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Вибір з інлайну не записано (%s)", type(exc).__name__)
