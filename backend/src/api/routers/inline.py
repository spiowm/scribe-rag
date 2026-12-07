"""Вибір з інлайн-видачі: що людина зрештою надіслала в чат."""

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel, Field

from src.api.dependencies import get_user
from src.models.user import User
from src.repository import inline_log

router = APIRouter(prefix="/inline", tags=["Inline"])


class InlineChosen(BaseModel):
    telegram_id: int
    kind: Literal["sticker", "document"]
    query: str = Field(max_length=256)
    result_id: str = Field(max_length=64)


@router.post("/chosen", status_code=204)
async def inline_chosen(
    body: InlineChosen, background: BackgroundTasks, user: User = Depends(get_user)
) -> None:
    background.add_task(
        inline_log.record_choice, user.id, body.kind, body.query, body.result_id
    )
