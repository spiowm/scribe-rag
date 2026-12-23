from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.user import User


async def get_user_by_telegram_id(db: AsyncSession, telegram_id: int) -> User | None:
    result = await db.execute(select(User).where(User.telegram_id == telegram_id))
    return result.scalar_one_or_none()


async def create_user(db: AsyncSession, user: User) -> User:
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def refresh_username(db: AsyncSession, user: User, username: str) -> None:
    """Запам'ятовує нік, з яким людина звернулась. Порожній — ніка вже немає."""
    if username != user.telegram_username:
        user.telegram_username = username
        await db.commit()


async def get_user_by_phones(db: AsyncSession, phones: list[str]) -> User | None:
    """Хто прив'язав один із цих номерів; кілька акаунтів — останній."""
    query = select(User).where(User.phone_number.in_(phones)).order_by(User.id.desc())
    return (await db.scalars(query)).first()


async def get_user_by_username(db: AsyncSession, username: str) -> User | None:
    result = await db.execute(
        select(User).where(func.lower(User.telegram_username) == username.lower())
    )
    return result.scalars().first()


async def toggle_stickers(db: AsyncSession, user: User) -> bool:
    """Перемикає стікер чи мем перед відповіддю й повертає новий стан."""
    user.stickers_enabled = not user.stickers_enabled
    await db.commit()
    return user.stickers_enabled
