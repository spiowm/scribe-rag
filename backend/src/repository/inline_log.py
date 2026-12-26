"""Журнал інлайн-режиму: що шукали й що з видачі надіслали в чат.

Пишеться фоновою задачею після відповіді: інлайн-видача не чекає на базу,
а збій запису лише потрапляє в лог.
"""

import logging

from sqlalchemy import select

from src.db import async_session_maker
from src.models.inline_log import InlineChoice, InlineSearch

logger = logging.getLogger(__name__)

STICKER = "sticker"
# Скільки останніх видач з тим самим запитом переглядати, щоб знайти вибране.
RECENT_SEARCHES = 20


def locate(chosen_id: str, searches: list[InlineSearch]) -> int | None:
    """На якій позиції стояло обране, за найсвіжішою видачею з цим результатом."""
    for search in searches:
        if chosen_id in search.results:
            return search.page_offset + search.results.index(chosen_id) + 1
    return None


async def record_search(
    user_id: int,
    kind: str,
    query: str,
    page_offset: int,
    chat_type: str | None,
    results: list[str],
    ms: int,
) -> None:
    try:
        async with async_session_maker() as db:
            db.add(
                InlineSearch(
                    user_id=user_id,
                    kind=kind,
                    query=query.strip(),
                    page_offset=page_offset,
                    chat_type=chat_type,
                    results=results,
                    ms=ms,
                )
            )
            await db.commit()
    except Exception:
        logger.warning("інлайн-запит не записано", exc_info=True)


async def record_choice(user_id: int, kind: str, query: str, chosen_id: str) -> None:
    query = query.strip()
    try:
        async with async_session_maker() as db:
            searches = (
                await db.scalars(
                    select(InlineSearch)
                    .where(
                        InlineSearch.user_id == user_id,
                        InlineSearch.kind == kind,
                        InlineSearch.query == query,
                    )
                    .order_by(InlineSearch.id.desc())
                    .limit(RECENT_SEARCHES)
                )
            ).all()
            db.add(
                InlineChoice(
                    user_id=user_id,
                    kind=kind,
                    query=query,
                    result=chosen_id,
                    rank=locate(chosen_id, list(searches)),
                )
            )
            await db.commit()
    except Exception:
        logger.warning("інлайн-вибір не записано", exc_info=True)
