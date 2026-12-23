"""Доступ без номера: кого впізнає довідник і коли все одно потрібен номер."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.connectors.mongo import MongoConnector
from src.repository import users

OLENA = {"_id": 1, "telegram_username": "@Olena_P", "phone_number": ["0000000001"]}
TARAS = {"_id": 2, "telegram_username": "t.me/zrazok", "phone_number": ["0000000002"]}
TWIN_A = {"_id": 3, "telegram_username": "shared", "phone_number": ["0000000003"]}
TWIN_B = {"_id": 4, "telegram_username": "Shared", "phone_number": ["0000000004"]}
MEMBERS = [OLENA, TARAS, TWIN_A, TWIN_B]


def directory(log: dict[int, list]) -> MongoConnector:
    async def find(*_args):
        for member in MEMBERS:
            yield member

    async def distinct(_field, query):
        return log.get(query["user_id"], [])

    mongo = MongoConnector.__new__(MongoConnector)
    mongo._members = SimpleNamespace(find=find)
    mongo._infobook_log = SimpleNamespace(distinct=distinct)
    return mongo


@pytest.mark.parametrize(
    ("log", "username", "expected"),
    [
        ([], "olena_p", (OLENA, "nick")),
        (["Olena_P"], "olena_p", (OLENA, "infobook_id")),
        # нік змінено після того, як людина користувалась інфобук-ботом
        (["zrazok", None], "taras_new", (TARAS, "infobook_id")),
        # ознаки вказують на різних людей
        (["zrazok"], "olena_p", None),
        # один нік на двох
        ([], "shared", None),
        (["stranger"], "stranger", None),
        ([None, ""], "", None),
    ],
)
def test_member_is_recognised(log, username, expected):
    assert asyncio.run(directory({7: log}).recognise(7, username)) == expected


@pytest.mark.parametrize(
    ("member", "owner"),
    [
        (OLENA, SimpleNamespace(telegram_id=1)),  # номер уже за іншим акаунтом
        ({**OLENA, "phone_number": []}, None),
        ({**OLENA, "phone_number": None}, None),
    ],
)
def test_phone_is_still_needed(monkeypatch, member, owner):
    monkeypatch.setattr(users, "get_user_by_phones", AsyncMock(return_value=owner))
    mongo = SimpleNamespace(recognise=AsyncMock(return_value=(member, "nick")))
    db = SimpleNamespace(scalar=AsyncMock(), commit=AsyncMock())
    assert asyncio.run(users.recognise(db, mongo, 7, "olena_p")) is None
    db.scalar.assert_not_awaited()


def test_second_of_two_first_messages_gets_access(monkeypatch):
    owner = SimpleNamespace(telegram_id=7)
    monkeypatch.setattr(users, "get_user_by_phones", AsyncMock(return_value=owner))
    mongo = SimpleNamespace(recognise=AsyncMock(return_value=(OLENA, "nick")))
    assert asyncio.run(users.recognise(SimpleNamespace(), mongo, 7, "olena_p")) is owner
