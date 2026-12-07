"""Журнал інлайн-режиму: що шукали й що з видачі надіслали в чат.

Пишеться фоновою задачею після відповіді: інлайн-видача не чекає на базу,
а збій запису лише потрапляє в лог.
"""

import hashlib
import logging

from sqlalchemy import select

from src.db import async_session_maker
from src.models.inline_log import InlineChoice, InlineSearch

logger = logging.getLogger(__name__)

STICKER = "sticker"
DOCUMENT = "document"
# Скільки останніх видач з тим самим запитом переглядати, щоб знайти вибране.
RECENT_SEARCHES = 20


def result_id(kind: str, ref: str) -> str:
    """Id результату, який бачить Telegram, для стікера чи документа з журналу."""
    if kind == DOCUMENT:
        return hashlib.sha1(ref.encode()).hexdigest()
    return ref


def locate(
    kind: str, chosen_id: str, searches: list[InlineSearch]
) -> tuple[str, int | None]:
    """Що саме обрали і на якій позиції, за найсвіжішою видачею з цим результатом."""
    for search in searches:
        for position, ref in enumerate(search.results, start=1):
            if result_id(kind, ref) == chosen_id:
                return ref, search.page_offset + position
    return chosen_id, None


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
            ref, rank = locate(kind, chosen_id, list(searches))
            db.add(
                InlineChoice(
                    user_id=user_id, kind=kind, query=query, result=ref, rank=rank
                )
            )
            await db.commit()
    except Exception:
        logger.warning("інлайн-вибір не записано", exc_info=True)
