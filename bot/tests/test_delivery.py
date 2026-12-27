"""Людина завжди щось бачить: відповідь, відмову чи прохання спитати ще раз."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage
from aiogram.types import Message

from src.handlers import chat, errors

METHOD = SendMessage(chat_id=42, text="x")
OFFLINE = TelegramNetworkError(METHOD, "timeout")
BUSY = TelegramRetryAfter(METHOD, "flood", retry_after=0)
BAD_MARKUP = TelegramBadRequest(METHOD, "can't parse")
REPLY = {"type": "reply", "text": "<b>Відповідь</b>", "message_id": 5}


def http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://backend/chat/stream")
    return httpx.HTTPStatusError(
        "", request=request, response=httpx.Response(status, request=request)
    )


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(chat.ChatActionSender, "typing", lambda **_: nullcontext())
    monkeypatch.setattr("src.retry.asyncio", SimpleNamespace(sleep=AsyncMock()))
    monkeypatch.setattr(chat, "alert", AsyncMock())


def question(sending=None) -> SimpleNamespace:
    return SimpleNamespace(
        chat=SimpleNamespace(id=42),
        from_user=SimpleNamespace(id=42, username="fixture_nick"),
        text="Що таке ІЯК?",
        message_id=1,
        reply=AsyncMock(),
        react=AsyncMock(),
        reply_rich=AsyncMock(side_effect=sending),
    )


def backend(*events, error: Exception | None = None) -> SimpleNamespace:
    async def chat_stream(**_):
        for event in events:
            yield event
        if error:
            raise error

    return SimpleNamespace(chat_stream=chat_stream)


def ask(message, api) -> None:
    asyncio.run(chat.handle_chat(message, api, bot=SimpleNamespace(id=1)))


@pytest.mark.parametrize("trouble", [OFFLINE, BUSY])
def test_ready_answer_is_sent_again(trouble):
    message = question(sending=[trouble, None])
    ask(message, backend(REPLY))
    assert message.reply_rich.await_count == 2
    message.reply.assert_not_awaited()


def test_rejected_markup_goes_as_plain_text():
    message = question(sending=[BAD_MARKUP, None])
    ask(message, backend(REPLY))
    assert message.reply_rich.await_args.kwargs["rich_message"].html == "Відповідь"


@pytest.mark.parametrize(
    ("sending", "api"),
    [
        ([OFFLINE, OFFLINE], backend(REPLY)),
        (None, backend({"type": "error", "text": "ліміт"})),
        (None, backend()),
        (None, backend(error=http_error(500))),
        (None, backend(error=httpx.ConnectError("немає"))),
    ],
)
def test_failure_is_told_to_the_person_and_the_owner(sending, api):
    message = question(sending)
    ask(message, api)
    message.reply.assert_awaited_once_with(errors.FAILED)
    chat.alert.assert_awaited_once()


def test_status_text_is_not_markup():
    message = question()
    draft = AsyncMock()
    api = backend({"type": "status", "text": "Пошук: Q&A <b>…"}, REPLY)
    bot = SimpleNamespace(id=1, send_rich_message_draft=draft)
    asyncio.run(chat.handle_chat(message, api, bot=bot))
    shown = [call.kwargs["rich_message"].html for call in draft.await_args_list]
    assert any("Q&amp;A &lt;b&gt;" in html for html in shown)
    assert not any("Q&A" in html for html in shown)


def test_second_question_gets_a_reaction_and_no_alert():
    message = question()
    ask(message, backend(error=http_error(429)))
    message.react.assert_awaited_once()
    message.reply.assert_not_awaited()
    chat.alert.assert_not_awaited()


@pytest.mark.parametrize("trouble", [None, OFFLINE])
def test_restart_asks_to_repeat(trouble):
    async def hanging(**_):
        await asyncio.Event().wait()
        yield

    async def run():
        message = question()
        message.reply.side_effect = trouble
        task = asyncio.create_task(
            chat.handle_chat(
                message, SimpleNamespace(chat_stream=hanging), bot=SimpleNamespace(id=1)
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await chat.stop()
        assert task.cancelled() and not chat._running
        return message

    message = asyncio.run(run())
    assert "Спитай ще раз" in message.reply.await_args.args[0]


@pytest.mark.parametrize("kind", ["message", "callback_query"])
def test_crashed_handler_still_answers(kind):
    update = SimpleNamespace(message=None, callback_query=None)
    target = SimpleNamespace(answer=AsyncMock())
    setattr(update, kind, target)
    event = SimpleNamespace(update=update, exception=httpx.ConnectError("немає"))
    asyncio.run(errors.on_error(event))
    assert target.answer.await_args.args[0] == errors.FAILED


def test_crash_after_the_button_was_answered_goes_to_the_chat():
    message = AsyncMock(spec=Message, answer=AsyncMock())
    button = SimpleNamespace(answer=AsyncMock(side_effect=BAD_MARKUP), message=message)
    update = SimpleNamespace(message=None, callback_query=button)
    asyncio.run(errors.on_error(SimpleNamespace(update=update, exception=OFFLINE)))
    message.answer.assert_awaited_once_with(errors.FAILED)
