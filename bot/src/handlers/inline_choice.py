"""Вибір з інлайн-видачі: бекенд записує, що людина надіслала в чат.

Telegram надсилає це оновлення, лише якщо в BotFather увімкнено
/setinlinefeedback. Збій запису людина не помічає: стікер чи посилання вже
в чаті.
"""

import logging

import httpx
from aiogram import Router
from aiogram.types import ChosenInlineResult

from src.api_client import ApiClient
from src.handlers.documents import PREFIX

logger = logging.getLogger(__name__)
router = Router()


@router.chosen_inline_result()
async def record_choice(chosen: ChosenInlineResult, api_client: ApiClient) -> None:
    if chosen.query.startswith(PREFIX):
        kind, query = "document", chosen.query.removeprefix(PREFIX)
    else:
        kind, query = "sticker", chosen.query
    try:
        await api_client.inline_chosen(
            chosen.from_user.id, kind, query, chosen.result_id
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Вибір з інлайну не записано (%s)", type(exc).__name__)
