"""Останній рубіж: виняток, якого не перехопив хендлер.

Без нього людина не бачить нічого, а на кнопці крутиться годинник.
"""

import logging

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ErrorEvent

logger = logging.getLogger(__name__)
router = Router()

FAILED = "Вибач, зараз не можу відповісти. Спробуй трохи пізніше."


@router.errors()
async def on_error(event: ErrorEvent) -> None:
    # Оброблену помилку aiogram сам у лог не пише.
    logger.error("апдейт не оброблено", exc_info=event.exception)
    update = event.update
    try:
        if update.callback_query:
            await update.callback_query.answer(FAILED, show_alert=True)
        elif update.message:
            await update.message.answer(FAILED)
    except TelegramAPIError:
        logger.warning("про збій не вдалося сказати", exc_info=True)
