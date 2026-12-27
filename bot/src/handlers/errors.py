"""Останній рубіж: виняток, якого не перехопив хендлер.

Без нього людина не бачить нічого, а на кнопці крутиться годинник.
"""

import logging

from aiogram import Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, ErrorEvent, Message

logger = logging.getLogger(__name__)
router = Router()

FAILED = "Вибач, зараз не можу відповісти. Спробуй трохи пізніше."


async def answer_button(callback: CallbackQuery) -> None:
    try:
        await callback.answer(FAILED, show_alert=True)
    except TelegramBadRequest:
        # Хендлер уже відповів на кнопку, а другу відповідь Telegram не приймає.
        if isinstance(callback.message, Message):
            await callback.message.answer(FAILED)


@router.errors()
async def on_error(event: ErrorEvent) -> None:
    # Оброблену помилку aiogram сам у лог не пише.
    logger.error("апдейт не оброблено", exc_info=event.exception)
    update = event.update
    try:
        if update.callback_query:
            await answer_button(update.callback_query)
        elif update.message:
            await update.message.answer(FAILED)
    except TelegramAPIError:
        logger.warning("про збій не вдалося сказати", exc_info=True)
