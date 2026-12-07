import logging

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from src.api.dependencies import get_user
from src.models.user import User
from src.vectorstore.stickers import StickerIndex

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/stickers", tags=["Stickers"])


class StickerQuery(BaseModel):
    telegram_id: int
    bot_id: int = Field(gt=0)
    query: str = Field(max_length=256)
    offset: int = Field(default=0, ge=0)


class StickerItem(BaseModel):
    id: str
    file_id: str


class StickerPage(BaseModel):
    items: list[StickerItem]
    next_offset: int | None = None


@router.post("/search")
async def search_stickers(
    body: StickerQuery, request: Request, _user: User = Depends(get_user)
) -> StickerPage:
    index: StickerIndex | None = request.app.state.stickers
    if index is None or index.bot_id != body.bot_id:
        return StickerPage(items=[])
    try:
        items, next_offset = await index.search(
            body.query,
            body.offset,
            request.app.state.embedding_model.aget_query_embedding,
        )
    except Exception as exc:
        logger.warning("Пошук стікерів не вдався (%s)", type(exc).__name__)
        return StickerPage(items=[])
    return StickerPage(items=items, next_offset=next_offset)
