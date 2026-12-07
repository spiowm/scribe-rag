"""Інлайн-пошук документів без моделі: `@бот ?запит` у будь-якому чаті.

Результат вставляють у чужий чат, тому пошук іде лише в загальному scope,
незалежно від дисків того, хто питає, а в повідомлення потрапляють лише
назва, шлях і посилання, без тексту фрагмента.
"""

import asyncio
import hashlib
import logging
import re
import time

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from src.api.dependencies import get_user
from src.ingestion.schemas import GENERAL
from src.models.user import User
from src.repository import inline_log
from src.vectorstore.qdrant import QdrantRepository

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["Documents"])

# 8, а не 5: на 34 еталонах із загального gold серед 5 у 31, серед 8 у 33.
# Список бачить лише той, хто обирає, у чат іде один документ.
DOCUMENTS = 8
CHUNKS = 25
MIN_QUERY = 3
SNIPPET = 160
TIMEOUT = 2.5
_SPACES = re.compile(r"\s+")
_MARKUP = re.compile(r"[#*_`>|\[\]]+")


class DocumentQuery(BaseModel):
    telegram_id: int
    query: str = Field(max_length=256)
    chat_type: str | None = Field(default=None, max_length=32)


class DocumentItem(BaseModel):
    id: str
    title: str
    url: str
    path: str
    snippet: str


class DocumentPage(BaseModel):
    items: list[DocumentItem]


def snippet(text: str) -> str:
    """Початок фрагмента одним рядком без розмітки, лише для підказки у виборі."""
    flat = _SPACES.sub(" ", _MARKUP.sub(" ", text)).strip()
    return flat if len(flat) <= SNIPPET else flat[: SNIPPET - 1].rstrip() + "…"


@router.post("/inline")
async def inline_documents(
    body: DocumentQuery,
    request: Request,
    background: BackgroundTasks,
    user: User = Depends(get_user),
) -> DocumentPage:
    query = body.query.strip()
    if len(query) < MIN_QUERY:
        return DocumentPage(items=[])
    qdrant: QdrantRepository = request.app.state.qdrant
    started = time.monotonic()
    try:
        async with asyncio.timeout(TIMEOUT):
            hits = await qdrant.search(query, [GENERAL], limit=CHUNKS)
    except Exception as exc:
        logger.warning("Інлайн-пошук документів не вдався (%s)", type(exc).__name__)
        # Не порожня видача: Telegram закешував би її як «нічого не знайдено».
        raise HTTPException(503, "search_unavailable") from exc
    items: dict[str, DocumentItem] = {}
    for hit in hits:
        chunk = hit.chunk
        # Повторна перевірка: фільтр Qdrant — основний захист, ця — страховка.
        url = (chunk.url or "").strip()
        # Одне невалідне посилання змусило б Telegram відхилити всю видачу.
        if (
            chunk.scope != GENERAL
            or chunk.source_id in items
            or not url.startswith("https://")
        ):
            continue
        items[chunk.source_id] = DocumentItem(
            id=hashlib.sha1(chunk.source_id.encode()).hexdigest(),
            title=(chunk.title or "").strip() or "Без назви",
            url=url,
            path=chunk.path,
            snippet=snippet(chunk.text),
        )
        if len(items) == DOCUMENTS:
            break
    background.add_task(
        inline_log.record_search,
        user.id,
        inline_log.DOCUMENT,
        query,
        0,
        body.chat_type,
        list(items),
        round((time.monotonic() - started) * 1000),
    )
    return DocumentPage(items=list(items.values()))
