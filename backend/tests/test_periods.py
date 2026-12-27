"""Межі періодів, які рахує сама база: найновіший лист і новини дисків."""

import asyncio
from datetime import UTC, datetime, timedelta

from src import digest
from src.models.document import Document
from src.models.mail import MailMessage
from src.repository import mail
from tests.postgres import database, needs_postgres

NOW = datetime.now(UTC)


def letter(message_id: str, date: datetime) -> MailMessage:
    return MailMessage(
        message_id=message_id,
        thread_id=message_id,
        date=date,
        from_name="",
        from_email="",
        subject="",
        text="",
        attachments=[],
    )


@needs_postgres
def test_letter_from_the_future_does_not_stop_the_mail_sync():
    async def main():
        async with database() as sessions, sessions() as db:
            db.add_all([letter("a", NOW), letter("b", NOW + timedelta(days=900))])
            await db.commit()
            return await mail.newest_date(db)

    assert asyncio.run(main()) == NOW


@needs_postgres
def test_file_edited_just_before_the_week_is_still_new():
    def file(source_id: str, edited: datetime) -> Document:
        return Document(
            source_id=source_id,
            source="gdrive",
            title=source_id,
            last_edited=edited.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            text="текст документа " * 20,
            created_at=NOW - timedelta(days=6),
        )

    async def main():
        async with database() as sessions, sessions() as db:
            week = NOW - digest.PERIOD
            db.add_all(
                [
                    file("щойно", week - timedelta(hours=5)),
                    file("давно", week - timedelta(days=60)),
                ]
            )
            await db.commit()
            found = await digest.new_documents(db, ["general"], week, NOW)
            return [doc.source_id for doc in found]

    assert asyncio.run(main()) == ["щойно"]
