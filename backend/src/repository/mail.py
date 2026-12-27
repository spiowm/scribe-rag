from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.models.mail import MailMessage


async def upsert_messages(db: AsyncSession, rows: list[dict]) -> int:
    """Ключ `message_id`: повторний імпорт перезаписує, а дубль листа в
    архіві стає одним рядком."""
    if not rows:
        return 0
    unique = list({row["message_id"]: row for row in rows}.values())
    stmt = insert(MailMessage).values(unique)
    stmt = stmt.on_conflict_do_update(
        index_elements=[MailMessage.message_id],
        set_={
            column: stmt.excluded[column]
            for column in (
                "thread_id",
                "date",
                "from_name",
                "from_email",
                "subject",
                "text",
                "attachments",
            )
        },
    )
    await db.execute(stmt)
    await db.commit()
    return len(unique)


def _first_letters(since: datetime | None, until: datetime | None):
    """Перший (найраніший) лист кожного треду й кількість відповідей у треді.

    Не за відсутністю `In-Reply-To`: у третини тредів він є й у першого листа,
    здебільшого в пересиланнях.
    """
    ranked = select(
        MailMessage,
        func.row_number()
        .over(
            partition_by=MailMessage.thread_id,
            order_by=(MailMessage.date, MailMessage.message_id),
        )
        .label("n"),
        func.count().over(partition_by=MailMessage.thread_id).label("size"),
    ).subquery()
    letter = aliased(MailMessage, ranked)
    stmt = select(letter, (ranked.c.size - 1).label("replies")).where(ranked.c.n == 1)
    if since is not None:
        stmt = stmt.where(ranked.c.date >= since)
    if until is not None:
        stmt = stmt.where(ranked.c.date < until)
    return stmt, ranked


async def first_letters(
    db: AsyncSession, since: datetime | None = None, until: datetime | None = None
) -> list[tuple[MailMessage, int]]:
    """Перші листи тредів, що почались у [since, until), від найраніших."""
    stmt, ranked = _first_letters(since, until)
    rows = await db.execute(stmt.order_by(ranked.c.date))
    return [(letter, replies) for letter, replies in rows.tuples()]


async def latest(
    db: AsyncSession,
    since: datetime | None,
    until: datetime | None,
    limit: int,
    skip: int = 0,
) -> tuple[list[tuple[MailMessage, int]], int]:
    """Перші листи періоду від найновіших після перших `skip` і скільки тредів
    почалось у ньому всього."""
    stmt, ranked = _first_letters(since, until)
    order = (ranked.c.date.desc(), ranked.c.message_id)
    rows = await db.execute(stmt.order_by(*order).offset(skip).limit(limit))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    return [(letter, replies) for letter, replies in rows.tuples()], total or 0


async def reply_counts(db: AsyncSession, thread_ids: set[str]) -> dict[str, int]:
    if not thread_ids:
        return {}
    rows = await db.execute(
        select(MailMessage.thread_id, func.count() - 1)
        .where(MailMessage.thread_id.in_(thread_ids))
        .group_by(MailMessage.thread_id)
    )
    return {thread_id: replies for thread_id, replies in rows.tuples()}


async def thread(db: AsyncSession, thread_id: str) -> list[MailMessage]:
    rows = await db.scalars(
        select(MailMessage)
        .where(MailMessage.thread_id == thread_id)
        .order_by(MailMessage.date, MailMessage.message_id)
    )
    return list(rows)


async def newest_date(db: AsyncSession) -> datetime | None:
    """Дата найновішого листа в архіві. Дату ставить відправник: лист із
    майбутнього спинив би синк, який шукає все після неї."""
    return await db.scalar(
        select(func.max(MailMessage.date)).where(MailMessage.date <= func.now())
    )


async def threads_of(db: AsyncSession, message_ids: set[str]) -> dict[str, str]:
    """Тред кожного з цих листів, що вже є в архіві."""
    if not message_ids:
        return {}
    rows = await db.execute(
        select(MailMessage.message_id, MailMessage.thread_id).where(
            MailMessage.message_id.in_(message_ids)
        )
    )
    return dict(rows.tuples().all())
