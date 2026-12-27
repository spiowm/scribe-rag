from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.connectors.mongo import MongoConnector, same_nick
from src.models.user import User


async def get_user_by_telegram_id(db: AsyncSession, telegram_id: int) -> User | None:
    result = await db.execute(select(User).where(User.telegram_id == telegram_id))
    return result.scalar_one_or_none()


async def recognise(
    db: AsyncSession, mongo: MongoConnector, telegram_id: int, username: str
) -> User | None:
    """Відкриває доступ без номера тому, кого видно з інфобуку. None — бот має
    попросити номер."""
    found = await mongo.recognise(telegram_id, username)
    if found is None:
        return None
    member, via = found
    phones = member.get("phone_number") or []
    if not phones:
        return None
    # Номер — ключ до запису довідника. Якщо за ним уже прив'язано інший акаунт,
    # нік міг перейти до чужої людини, тож тут вирішує лише номер. Той самий
    # акаунт тут буває, коли перші повідомлення приходять парою.
    if owner := await get_user_by_phones(db, phones):
        return owner if owner.telegram_id == telegram_id else None
    created = await db.scalar(
        insert(User)
        .values(
            telegram_id=telegram_id,
            telegram_username=username,
            first_name=member.get("first_name") or "",
            last_name=member.get("last_name") or "",
            phone_number=phones[0],
            linked_via=via,
        )
        .on_conflict_do_nothing(index_elements=[User.telegram_id])
        .returning(User.id)
    )
    await db.commit()
    user = await get_user_by_telegram_id(db, telegram_id)
    if user is not None and created is not None:
        user.is_new = True
    return user


async def link(
    db: AsyncSession, telegram_id: int, username: str, member: dict, phone: str
) -> User:
    """Прив'язує акаунт до члена, чий номер підтверджено. Одним запитом, бо
    кнопку з номером натискають і двічі поспіль."""
    values = {
        "telegram_username": username,
        "first_name": member.get("first_name") or "",
        "last_name": member.get("last_name") or "",
        "phone_number": phone,
        "linked_via": "phone",
    }
    user = await db.scalar(
        insert(User)
        .values(telegram_id=telegram_id, **values)
        .on_conflict_do_update(index_elements=[User.telegram_id], set_=values)
        .returning(User),
        execution_options={"populate_existing": True},
    )
    await db.commit()
    assert user is not None  # рядок є після вставки й після оновлення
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
