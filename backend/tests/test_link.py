"""Підтверджений номер важить більше за попередню прив'язку акаунта."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from src.api.routers import auth
from src.api.schemas import LinkRequest
from src.models.user import User

OLENA = {"first_name": "Олена", "last_name": "Прикладенко"}
MEMBERS = {"0671234567": OLENA}


def link(monkeypatch, user: User | None, phone="+38 067 123-45-67"):
    monkeypatch.setattr(
        auth.users, "get_user_by_telegram_id", AsyncMock(return_value=user)
    )
    db = SimpleNamespace(add=Mock(), commit=AsyncMock())
    mongo = SimpleNamespace(find_member_by_phone=AsyncMock(side_effect=MEMBERS.get))
    body = LinkRequest(telegram_id=7, telegram_username="olena", phone=phone)
    return asyncio.run(auth.link(body, mongo, db)), db


def test_new_account_is_linked(monkeypatch):
    user, db = link(monkeypatch, None)
    db.add.assert_called_once_with(user)
    assert (user.telegram_id, user.phone_number) == (7, "0671234567")


def test_phone_corrects_an_account_recognised_by_nick(monkeypatch):
    taras = User(
        telegram_id=7,
        telegram_username="zrazok",
        first_name="Тарас",
        last_name="Зразок",
        phone_number="0670000000",
        linked_via="nick",
    )
    user, db = link(monkeypatch, taras)
    assert user is taras
    assert (user.first_name, user.phone_number) == ("Олена", "0671234567")
    assert user.linked_via == "phone"
    db.add.assert_not_called()
    db.commit.assert_awaited_once()


def test_unknown_phone_changes_nothing(monkeypatch):
    with pytest.raises(HTTPException, match="not_a_member"):
        link(monkeypatch, None, phone="+380990000000")


def test_linked_account_without_a_directory_entry_is_asked_for_a_phone():
    mongo = SimpleNamespace(find_member_by_phone=AsyncMock(side_effect=MEMBERS.get))
    with pytest.raises(HTTPException, match="not_linked"):
        asyncio.run(auth.me(SimpleNamespace(phone_number="0670000000"), mongo))
    known = SimpleNamespace(phone_number="0671234567")
    assert asyncio.run(auth.me(known, mongo)) is known
