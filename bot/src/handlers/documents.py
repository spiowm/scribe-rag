"""Інлайн-пошук документів: `@бот ?запит` у будь-якому чаті.

Знак питання на початку відділяє документи від стікерів, які лишаються
режимом за замовчуванням. Бекенд шукає лише в загальному доступі, а в чат
іде посилання з назвою й шляхом, без тексту документа.
"""

import html
import logging

import httpx
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputTextMessageContent,
    LinkPreviewOptions,
)

from src.api_client import ApiClient

logger = logging.getLogger(__name__)
router = Router()
PREFIX = "?"


def message_text(title: str, url: str, path: str) -> str:
    text = f'📄 <a href="{html.escape(url)}">{html.escape(title)}</a>'
    return f"{text}\n{html.escape(path)}" if path else text


@router.inline_query(F.query.startswith(PREFIX))
async def search_documents(query: InlineQuery, api_client: ApiClient, bot: Bot) -> None:
    results: list[InlineQueryResultArticle] = []
    button = None
    cache_time = 0
    try:
        page = await api_client.search_documents(
            query.from_user.id, query.query.removeprefix(PREFIX), query.chat_type
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Пошук документів недоступний (%s)", type(exc).__name__)
    else:
        if page is None:
            button = InlineQueryResultsButton(
                text="Підтвердити членство", start_parameter="documents"
            )
        else:
            results = [
                InlineQueryResultArticle(
                    id=item.id,
                    title=item.title,
                    description="\n".join(filter(None, (item.path, item.snippet))),
                    url=item.url,
                    input_message_content=InputTextMessageContent(
                        message_text=message_text(item.title, item.url, item.path),
                        parse_mode="HTML",
                        # Прев'ю відкритого документа показало б його текст у чужому чаті.
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    ),
                )
                for item in page.items
            ]
            cache_time = 30
    try:
        await query.answer(
            results, cache_time=cache_time, is_personal=True, button=button
        )
    except TelegramBadRequest:
        logger.debug("Телеграм відхилив відповідь на інлайн-запит", exc_info=True)
