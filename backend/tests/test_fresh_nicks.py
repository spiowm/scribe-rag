"""Нік у Telegram змінюють, а інфобук ведуть руками: бот пам'ятає свіжий."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.api.dependencies import get_db, get_user
from src.connectors.mongo import same_nick
from src.generation import member_tools
from src.repository import users

MEMBER = {
    "first_name": "Олена",
    "last_name": "Прикладенко",
    "phone_number": ["0000000001"],
    "telegram_username": "old_nick",
    "telegram_link": "https://t.me/old_nick",
}


def linked(nick: str, phone: str = "0000000001") -> SimpleNamespace:
    return SimpleNamespace(telegram_username=nick, phone_number=phone)


def test_same_nick():
    assert same_nick("Some_Nick", "@some_nick")
    assert same_nick("t.me/some_nick", "some_nick ")
    assert same_nick("", None)
    assert not same_nick("some_nick", "some_nick1")
    assert not same_nick("some_nick", "")


@pytest.mark.parametrize(
    ("sent", "stored", "commits"),
    [
        ({"telegram_username": "new_nick"}, "new_nick", 1),
        ({"telegram_username": "old_nick"}, "old_nick", 0),
        ({"telegram_username": ""}, "", 1),
        # Виклик без ніка (решта ендпоінтів, старий бот) нічого не стирає.
        ({}, "old_nick", 0),
    ],
)
def test_request_refreshes_nick(monkeypatch, sent, stored, commits):
    user = linked("old_nick")
    db = SimpleNamespace(commit=AsyncMock())
    monkeypatch.setattr(users, "get_user_by_telegram_id", AsyncMock(return_value=user))
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: db

    @app.post("/probe")
    async def probe(user=Depends(get_user)) -> str:
        return user.telegram_username

    with TestClient(app) as client:
        response = client.post("/probe", json={"telegram_id": 7, **sent})
        assert response.json() == stored
        assert db.commit.await_count == commits
        # Нік у заголовку діє так само: ним бот супроводжує кожну команду
        response = client.post(
            "/probe", json={"telegram_id": 7}, headers={"X-Telegram-Username": "header"}
        )
        assert response.json() == "header"


def find(monkeypatch, name: str, found: list[dict], user) -> dict:
    monkeypatch.setattr(member_tools, "async_session_maker", lambda: nullcontext())
    monkeypatch.setattr(users, "get_user_by_phones", AsyncMock(return_value=user))
    monkeypatch.setattr(users, "get_user_by_username", AsyncMock(return_value=user))
    mongo = SimpleNamespace(
        search_members=AsyncMock(return_value=found),
        find_member_by_phone=AsyncMock(return_value={"_id": 1, **MEMBER}),
    )
    return asyncio.run(member_tools.run_find_person(mongo, name))


def test_card_shows_fresh_nick_and_keeps_infobook_one(monkeypatch):
    found = find(monkeypatch, "Прикладенко", [dict(MEMBER)], linked("new_nick"))
    person = found["people"][0]
    assert person["telegram_username"] == "new_nick"
    assert person["telegram_link"] == "https://t.me/new_nick"
    assert person["telegram_username_in_infobook"] == "old_nick"


@pytest.mark.parametrize("user", [None, linked("Old_Nick")])
def test_card_stays_as_is_without_newer_nick(monkeypatch, user):
    found = find(monkeypatch, "Прикладенко", [dict(MEMBER)], user)
    assert found["people"] == [MEMBER]


def test_person_is_found_by_nick_missing_from_infobook(monkeypatch):
    person = find(monkeypatch, "@new_nick", [], linked("new_nick"))["people"][0]
    assert (person["last_name"], person["telegram_username"]) == (
        "Прикладенко",
        "new_nick",
    )
    assert "_id" not in person


def test_unknown_name_does_not_go_through_nicks(monkeypatch):
    assert find(monkeypatch, "Невідоменко", [], linked("new_nick"))["matched"] == 0


def test_stale_nicks_list():
    people = [linked("new_nick"), linked("SAME_nick", "0000000002")]
    same = {**MEMBER, "phone_number": ["0000000002"], "telegram_username": "same_nick"}
    db = SimpleNamespace(scalars=AsyncMock(return_value=people))
    mongo = SimpleNamespace(find_members_by_phones=AsyncMock(return_value=[MEMBER, same]))
    assert asyncio.run(users.stale_nicks(db, mongo)) == [
        {"name": "Прикладенко Олена", "infobook": "old_nick", "telegram": "new_nick"}
    ]
