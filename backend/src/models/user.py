from datetime import datetime

from sqlalchemy import BigInteger, DateTime, String, false, func, true
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    telegram_username: Mapped[str] = mapped_column(String, nullable=False)
    first_name: Mapped[str] = mapped_column(String, nullable=False)
    last_name: Mapped[str] = mapped_column(String, nullable=False)
    phone_number: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # Стікер чи мем перед відповіддю; людина вимикає його командою /stickers.
    stickers_enabled: Mapped[bool] = mapped_column(server_default=true())
    # Щотижневий особистий звіт; вмикає лише сама людина в /digest.
    digest_enabled: Mapped[bool] = mapped_column(server_default=false())
    digest_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
