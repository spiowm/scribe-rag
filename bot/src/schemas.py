from pydantic import BaseModel


class ChatRequest(BaseModel):
    telegram_id: int
    message: str


class ChatResponse(BaseModel):
    reply: str


class StickerSearchItem(BaseModel):
    id: str
    file_id: str


class StickerSearchResponse(BaseModel):
    items: list[StickerSearchItem]
    next_offset: int | None


class DocumentSearchItem(BaseModel):
    id: str
    title: str
    url: str
    path: str
    snippet: str


class DocumentSearchResponse(BaseModel):
    items: list[DocumentSearchItem]


class LinkRequest(BaseModel):
    telegram_id: int
    telegram_username: str
    phone: str


class UserResponse(BaseModel):
    telegram_id: int
    telegram_username: str
    first_name: str
    last_name: str
    is_new: bool = False
