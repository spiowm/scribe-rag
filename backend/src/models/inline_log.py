from datetime import datetime

from sqlalchemy import ForeignKey, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base
from src.models.user import User  # noqa: F401  — на неї посилається user_id нижче


class InlineSearch(Base):
    """Одна сторінка інлайн-видачі: `@бот запит` (стікери) чи `@бот ?запит` (документи).

    Telegram надсилає запит майже на кожну надруковану літеру, тож рядок —
    це стан набору, а не завершене питання.
    """

    __tablename__ = "inline_searches"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str]  # sticker | document
    query: Mapped[str]
    page_offset: Mapped[int]
    # Тип чату, з якого шукали (sender, private, group, supergroup, channel).
    # Сам чат Telegram боту не повідомляє.
    chat_type: Mapped[str | None]
    # У порядку видачі: file_unique_id стікерів або source_id документів.
    results: Mapped[list[str]] = mapped_column(JSONB)
    ms: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class InlineChoice(Base):
    """Результат інлайн-видачі, який людина надіслала в чат.

    Приходить, лише якщо в BotFather увімкнено /setinlinefeedback.
    """

    __tablename__ = "inline_choices"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str]
    query: Mapped[str]
    # file_unique_id стікера чи source_id документа; сирий id результату,
    # якщо відповідної видачі в журналі не знайшлося.
    result: Mapped[str]
    rank: Mapped[int | None]  # позиція у видачі, з 1
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
