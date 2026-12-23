from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.connectors.mongo import MongoConnector, same_nick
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


async def stale_nicks(db: AsyncSession, mongo: MongoConnector) -> list[dict]:
    """Прив'язані люди, чий нік в інфобуці не той, з яким вони писали боту.

    Виправляти треба Google-таблицю: довідник у Mongo щоночі переписується з неї.
    """
    rows = await db.scalars(select(User).order_by(User.id))
    linked = {user.phone_number: user for user in rows}
    members = await mongo.find_members_by_phones(list(linked))
    stale = []
    for member in members:
        user = next(linked[p] for p in member["phone_number"] if p in linked)
        if not same_nick(member.get("telegram_username"), user.telegram_username):
            stale.append(
                {
                    "name": f"{member['last_name']} {member['first_name']}",
                    "infobook": member.get("telegram_username") or "",
                    "telegram": user.telegram_username,
                }
            )
    return sorted(stale, key=lambda row: row["name"])


async def toggle_stickers(db: AsyncSession, user: User) -> bool:
    """Перемикає стікер чи мем перед відповіддю й повертає новий стан."""
    user.stickers_enabled = not user.stickers_enabled
    await db.commit()
    return user.stickers_enabled
