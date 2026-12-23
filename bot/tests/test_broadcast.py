"""Розсилка: повторний запуск без дублів, розбір помилок і повтор після ліміту."""

import asyncio
import csv
from types import SimpleNamespace

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage

from src import broadcast

METHOD = SendMessage(chat_id=1, text="x")


def bad(text):
    return TelegramBadRequest(method=METHOD, message=text)


def forbidden(text):
    return TelegramForbiddenError(method=METHOD, message=text)


class FakeBot:
    def __init__(self, answers=None):
        self.answers = answers or {}
        self.sent = []
        self.markups = {}

    async def send_message(self, chat_id, _text, reply_markup=None, **_kwargs):
        self.sent.append(chat_id)
        self.markups[chat_id] = reply_markup
        queue = self.answers.get(chat_id)
        if queue and (error := queue.pop(0)):
            raise error

    async def send_chat_action(self, chat_id, _action):
        await self.send_message(chat_id, "")


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(broadcast, "asyncio", SimpleNamespace(sleep=sleep))
    return slept


def send(bot, people, journal, action="send"):
    return dict(asyncio.run(broadcast.run(bot, people, "Привіт", journal, action)))


def test_errors_are_told_apart_and_only_plain_errors_are_retried(tmp_path):
    journal = tmp_path / "m.journal.csv"
    bot = FakeBot(
        {
            2: [forbidden("Forbidden: bot was blocked by the user")],
            3: [bad("Bad Request: chat not found")],
            4: [forbidden("Forbidden: bot can't initiate conversation with a user")],
            5: [TelegramNetworkError(method=METHOD, message="timeout")],
            6: [bad("Bad Request: something new")],
            7: [forbidden("Forbidden: user is deactivated")],
        }
    )
    people = dict.fromkeys(range(1, 8), True)
    assert send(bot, people, journal) == {
        "ok": 1,
        "blocked": 1,
        "not_started": 2,
        "unknown": 1,
        "error": 1,
        "unreachable": 1,
    }
    again = FakeBot()
    assert send(again, people, journal) == {"уже було": 6, "ok": 1}
    assert again.sent == [6]


def test_flood_limit_waits_and_repeats_the_same_person(tmp_path, no_pauses):
    flood = TelegramRetryAfter(method=METHOD, message="Too Many", retry_after=17)
    bot = FakeBot({1: [flood, None]})
    assert send(bot, {1: True}, tmp_path / "j.csv") == {"ok": 1}
    assert bot.sent == [1, 1]
    assert 17 in no_pauses


def test_broken_markup_stops_at_the_first_person(tmp_path):
    bot = FakeBot({1: [bad("Bad Request: can't parse entities")]})
    with pytest.raises(TelegramBadRequest):
        send(bot, {1: True, 2: True}, tmp_path / "j.csv")
    assert bot.sent == [1]


def test_check_does_not_count_as_sent(tmp_path):
    journal = tmp_path / "j.csv"
    send(FakeBot(), {1: True}, journal, "check")
    assert send(FakeBot(), {1: True}, journal) == {"ok": 1}
    with journal.open(encoding="utf-8") as file:
        assert [r["action"] for r in csv.DictReader(file)] == ["check", "send"]


def test_only_unlinked_people_get_the_contact_button(tmp_path):
    path = tmp_path / "p.csv"
    path.write_text("telegram_id,linked\n1,1\n2,0\n2,0\n", encoding="utf-8")
    people = broadcast.read_people(path)
    assert people == {1: True, 2: False}
    bot = FakeBot()
    send(bot, people, tmp_path / "j.csv")
    assert bot.markups == {1: None, 2: broadcast.CONTACT}
