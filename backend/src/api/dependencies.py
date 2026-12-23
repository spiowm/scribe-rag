from collections.abc import AsyncGenerator

import hmac

from fastapi import Depends, Header, Request
from google import genai
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException

from src.config import settings
from src.connectors.gdrive import GDriveConnector
from src.connectors.mongo import MongoConnector
from src.connectors.notion import NotionConnector
from src.db import async_session_maker
from src.generation.chain import RagChain
from src.models.user import User
from src.repository import users
from src.vectorstore.memes import MemeRepository
from src.vectorstore.qdrant import QdrantRepository


def internal_only(x_internal_token: str = Header(default="")) -> None:
    """Заголовок `X-Internal-Token` = `INTERNAL_API_TOKEN`, якщо той заданий."""
    expected = settings.INTERNAL_API_TOKEN
    if expected and not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(401, "bad_internal_token")


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        yield session


def get_notion_connector(request: Request) -> NotionConnector:
    return request.app.state.notion


def get_qdrant_repository(request: Request) -> QdrantRepository:
    return request.app.state.qdrant


def get_memes(request: Request) -> MemeRepository:
    return request.app.state.memes


def get_rag_chain(request: Request) -> RagChain:
    return request.app.state.rag_chain


def get_mongo(request: Request) -> MongoConnector:
    return request.app.state.mongo


def get_gdrive_connector(request: Request) -> GDriveConnector:
    return request.app.state.gdrive


def get_gemini_client(request: Request) -> genai.Client:
    return request.app.state.gemini


async def get_user(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    body = await request.json()
    telegram_id = body.get("telegram_id")
    if not telegram_id:
        raise HTTPException(422, "telegram_id is required")
    user = await users.get_user_by_telegram_id(db, telegram_id)
    username = body.get("telegram_username")
    if username is None:
        username = request.headers.get("x-telegram-username")
    if user is None:
        user = await users.recognise(
            db, request.app.state.mongo, telegram_id, username or ""
        )
    if user is None:
        raise HTTPException(403, "not_linked")
    # Нік у Telegram змінюють, тож бот шле актуальний разом із питанням.
    if username is not None:
        await users.refresh_username(db, user, username)
    return user


async def get_admin(user: User = Depends(get_user)) -> User:
    """Той самий юзер, але звірений із власником.

    telegram_id приходить у тілі запиту, тобто від клієнта, — тому перевірка
    саме тут, а не в боті: інакше адмінка відкрита будь-кому, хто знає порт.
    """
    if user.telegram_id != settings.ADMIN_TELEGRAM_ID:
        raise HTTPException(403, "not_admin")
    return user
