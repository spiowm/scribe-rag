"""Підтверджений номер важить більше за попередню прив'язку акаунта."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api.routers import auth
from src.api.schemas import LinkRequest
from src.models.user import User
from tests.postgres import database, needs_postgres

MEMBERS = {"0671234567": {"first_name": "Олена", "last_name": "Прикладенко"}}


def directory():
    return SimpleNamespace(find_member_by_phone=AsyncMock(side_effect=MEMBERS.get))


def request(phone: str) -> LinkRequest:
    return LinkRequest(telegram_id=7, telegram_username="olena", phone=phone)


@needs_postgres
@pytest.mark.parametrize("recognised_by_nick", [True, False])
def test_phone_decides_who_it_is(recognised_by_nick):
    async def main():
        async with database() as sessions:
            # З'єднання готові заздалегідь, інакше запити йшли б по черзі.
            async with sessions() as one, sessions() as two:
                await asyncio.gather(one.connection(), two.connection())
            if recognised_by_nick:
                async with sessions() as db:
                    db.add(
                        User(
                            telegram_id=7,
                            telegram_username="zrazok",
                            first_name="Тарас",
                            last_name="Зразок",
                            phone_number="0670000000",
                            linked_via="nick",
                        )
                    )
                    await db.commit()

            async def tap() -> User:
                async with sessions() as db:
                    return await auth.link(
                        request("+38 067 123-45-67"), directory(), db
                    )

            # два дотики до кнопки поспіль
            return await asyncio.gather(tap(), tap())

    for user in asyncio.run(main()):
        assert (user.first_name, user.phone_number) == ("Олена", "0671234567")
        assert user.linked_via == "phone"


def test_unknown_phone_changes_nothing():
    with pytest.raises(HTTPException, match="not_a_member"):
        asyncio.run(auth.link(request("+380990000000"), directory(), AsyncMock()))


def test_linked_account_without_a_directory_entry_is_asked_for_a_phone():
    with pytest.raises(HTTPException, match="not_linked"):
        asyncio.run(auth.me(SimpleNamespace(phone_number="0670000000"), directory()))
    known = SimpleNamespace(phone_number="0671234567")
    assert asyncio.run(auth.me(known, directory())) is known
