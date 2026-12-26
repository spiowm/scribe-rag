"""Інлайн-пошук стікерів: `@бот )запит`. Без дужки це питання боту
(`inline_ask.py`)."""

import logging

import httpx
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    InlineQuery,
    InlineQueryResultCachedSticker,
    InlineQueryResultsButton,
)

from src.api_client import ApiClient

logger = logging.getLogger(__name__)
router = Router()
PREFIX = ")"


@router.inline_query(F.query.startswith(PREFIX))
async def search_stickers(query: InlineQuery, api_client: ApiClient, bot: Bot) -> None:
    offset = int(query.offset) if query.offset.isdecimal() else 0
    results: list[InlineQueryResultCachedSticker] = []
    next_offset = ""
    cache_time = 0
    button = None

    try:
        page = await api_client.search_stickers(
            query.from_user.id,
            query.query.lstrip(PREFIX).strip(),
            offset,
            bot.id,
            query.chat_type,
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Пошук стікерів недоступний (%s)", type(exc).__name__)
    else:
        if page is None:
            button = InlineQueryResultsButton(
                text="Підтвердити членство", start_parameter="stickers"
            )
        else:
            results = [
                InlineQueryResultCachedSticker(id=item.id, sticker_file_id=item.file_id)
                for item in page.items
            ]
            if page.next_offset is not None:
                next_offset = str(page.next_offset)
            cache_time = 5

    try:
        await query.answer(
            results,
            next_offset=next_offset,
            cache_time=cache_time,
            is_personal=True,
            button=button,
        )
    except TelegramBadRequest:
        logger.debug("Телеграм відхилив відповідь на інлайн-запит", exc_info=True)
