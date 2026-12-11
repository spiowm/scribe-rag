from datetime import datetime

from sqlalchemy import DateTime, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base


class MailMessage(Base):
    """Лист розсилки з очищеним текстом.

    Перший лист треду ембедиться в колекцію `mail`, відповіді лежать лише тут:
    `get_document` віддає тред цілим.
    """

    __tablename__ = "mail_messages"

    message_id: Mapped[str] = mapped_column(primary_key=True)
    thread_id: Mapped[str] = mapped_column(index=True)
    # З часовим поясом: у заголовку `Date` він свій у кожного відправника.
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    from_name: Mapped[str]
    from_email: Mapped[str]
    subject: Mapped[str]
    text: Mapped[str] = mapped_column(Text)
    attachments: Mapped[list[str]] = mapped_column(JSONB)  # лише назви файлів
