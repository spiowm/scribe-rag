from datetime import datetime

from sqlalchemy import BigInteger, func
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base


class BotStart(Base):
    """Одне натискання Start, зокрема від тих, хто ще не дав номера.

    Бот може писати лише тим, хто його запускав, а `users` знає тільки
    прив'язаних. Тому тут telegram_id, а не посилання на `users`.
    """

    __tablename__ = "bot_starts"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, index=True)
    # infobook — картка інфобук-бота, mcp_login — сторінка входу; null — сам
    source: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
