from sqlalchemy import select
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


async def toggle_stickers(db: AsyncSession, user: User) -> bool:
    """Перемикає стікер чи мем перед відповіддю й повертає новий стан."""
    user.stickers_enabled = not user.stickers_enabled
    await db.commit()
    return user.stickers_enabled
