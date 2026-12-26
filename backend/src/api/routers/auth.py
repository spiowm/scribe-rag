import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies import get_db, get_mongo, get_user
from src.api.schemas import (
    LinkRequest,
    LoginCodeResponse,
    StartRequest,
    UserResponse,
)
from src.connectors.mongo import MongoConnector
from src.models.bot_start import BotStart
from src.models.user import User
from src.repository import login_codes, users

router = APIRouter(
    prefix="/auth",
    tags=["Auth"],
)


@router.post("/start", status_code=204)
async def start(body: StartRequest, db: AsyncSession = Depends(get_db)) -> None:
    """Записує натискання Start. Членство тут ще не відоме."""
    db.add(BotStart(telegram_id=body.telegram_id, source=body.source))
    await db.commit()


@router.post("/link", response_model=UserResponse)
async def link(
    body: LinkRequest,
    mongo: MongoConnector = Depends(get_mongo),
    db: AsyncSession = Depends(get_db),
):
    """Прив'язує акаунт до члена за номером.

    Підтверджений номер важить більше за попередню прив'язку: її міг дати нік,
    що перейшов до іншої людини, а номер у довіднику міг змінитись.
    """
    phone = "0" + re.sub(r"\D", "", body.phone)[-9:]
    member = await mongo.find_member_by_phone(phone)
    if member is None:
        raise HTTPException(403, "not_a_member")

    user = await users.get_user_by_telegram_id(db, body.telegram_id)
    if user is None:
        user = User(telegram_id=body.telegram_id)
        db.add(user)
    user.telegram_username = body.telegram_username or ""
    user.first_name = member.get("first_name") or ""
    user.last_name = member.get("last_name") or ""
    user.phone_number = phone
    user.linked_via = "phone"
    await db.commit()
    return user


@router.post("/me", response_model=UserResponse)
async def me(
    user: User = Depends(get_user), mongo: MongoConnector = Depends(get_mongo)
):
    """Чи має цей telegram_id доступ; ні — 403, і бот просить номер.

    Прив'язаного номера вже може не бути в довіднику: людина його змінила.
    """
    if await mongo.find_member_by_phone(user.phone_number) is None:
        raise HTTPException(403, "not_linked")
    return user


@router.post("/login-code", response_model=LoginCodeResponse)
async def login_code(
    user: User = Depends(get_user),
    db: AsyncSession = Depends(get_db),
):
    """Код, яким людина входить на сторінці MCP. Видає бот на /mcp_login."""
    code = await login_codes.create(db, user.id)
    return LoginCodeResponse(code=code, expires_in=int(login_codes.TTL.total_seconds()))
