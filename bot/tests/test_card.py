"""Перехід із картки інфобук-бота через справжній диспетчер: Telegram і бекенд
підмінено, а фільтри, порядок роутерів і стан розмови ті самі, що в main.py."""

import asyncio
import json
from datetime import datetime
from functools import partial

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    DeleteMessage,
    GetMe,
    SendMessage,
    SendRichMessage,
    SetMessageReaction,
)
from aiogram.types import Chat, Contact, Message, Update, User

from src.api_client import ApiClient
from src.handlers import chat, commands, onboarding
from src.private_only import PrivateOnly

KEY = "0123456789abcdef"
QUESTION = "Розкажи все про людину: Олена <Прикладенко>"
CARD = f"/start ib_{KEY}"
ROUTERS = (commands.router, onboarding.router, chat.router)


class Backend:
    """Бекенд, у якому людина прив'язується через /auth/link."""

    def __init__(self, linked: bool, card: int = 200, stream: int = 200, start: int = 204):
        self.linked, self.card, self.stream = linked, card, stream
        self.start = start
        self.asked: list[dict] = []
        self.starts: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body, path = json.loads(request.content), request.url.path
        user = {
            "telegram_id": 1,
            "telegram_username": "",
            "first_name": "Тест",
            "last_name": "Тестчук",
        }
        if path == "/auth/start":
            self.starts.append(body["source"])
            return httpx.Response(self.start)
        if path == "/auth/link":
            self.linked = True
            return httpx.Response(200, json=user)
        if not self.linked:
            return httpx.Response(403)
        if path == "/auth/me":
            return httpx.Response(200, json=user)
        if path == "/chat/card":
            assert body["key"] == KEY
            return httpx.Response(self.card, json={"question": QUESTION})
        assert path == "/chat/stream"
        self.asked.append(body)
        event = {"type": "reply", "text": "Досьє", "message_id": 5}
        return httpx.Response(self.stream, text=json.dumps(event) + "\n")


def message(**content) -> Message:
    return Message(
        message_id=10,
        date=datetime.now(),
        chat=Chat(id=1, type="private"),
        from_user=User(id=1, is_bot=False, first_name="Fixture"),
        **content,
    )


CONTACT = Contact(phone_number="+380000000001", first_name="Fixture", user_id=1)


def talk(
    monkeypatch,
    backend: Backend,
    *messages: Message,
    deleted: list[int] | None = None,
    can_delete: bool = True,
) -> list:
    """Проводить повідомлення через бота й вертає, що він надіслав у Telegram."""
    sent: list = []

    async def call(self, method, request_timeout=None):
        if isinstance(method, GetMe):
            return User(id=42, is_bot=True, first_name="Bot", username="fixture_bot")
        if isinstance(method, DeleteMessage):
            if not can_delete:
                raise TelegramBadRequest(method, "message can't be deleted")
            if deleted is not None:
                deleted.append(method.message_id)
        if isinstance(method, (SendMessage, SendRichMessage, SetMessageReaction)):
            sent.append(method)
        if isinstance(method, SendMessage):
            reply = Message(
                message_id=100 + len(sent),
                date=datetime.now(),
                chat=Chat(id=1, type="private"),
                text=method.text,
            )
            return reply.as_(self)
        return True

    async def run() -> None:
        dispatcher = Dispatcher()
        dispatcher.update.outer_middleware(PrivateOnly())
        dispatcher.include_routers(*ROUTERS)
        bot = Bot(token="42:FIXTURE")
        api = ApiClient(base_url="http://backend")
        try:
            for number, item in enumerate(messages, 1):
                await dispatcher.feed_update(
                    bot, Update(update_id=number, message=item), api_client=api
                )
        finally:
            await api.close()
            await bot.session.close()
            for router in ROUTERS:
                router._parent_router = None

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(backend)),
    )
    monkeypatch.setattr(Bot, "__call__", call)
    asyncio.run(run())
    return sent


def test_linked_member_sees_question_and_gets_answer(monkeypatch):
    backend = Backend(linked=True)
    question, answer = talk(monkeypatch, backend, message(text=CARD))
    assert question.text == "🔎 <b>Розкажи все про людину: Олена &lt;Прикладенко&gt;</b>"
    assert answer.rich_message.markdown == "Досьє"
    # Відповідь висить на показаному питанні, а не на службовому /start.
    assert answer.reply_parameters.message_id == 101
    assert [(b["message"], b["source"]) for b in backend.asked] == [
        (QUESTION, "infobook")
    ]


def test_question_survives_phone_confirmation(monkeypatch):
    backend = Backend(linked=False)
    ask_phone, welcome, question, answer = talk(
        monkeypatch, backend, message(text=CARD), message(contact=CONTACT)
    )
    assert ask_phone.reply_markup.keyboard[0][0].request_contact
    assert QUESTION not in ask_phone.text
    assert "Доступ відкрито" in welcome.text
    assert "Розкажи все про" in question.text
    assert answer.rich_message.markdown == "Досьє"
    assert len(backend.asked) == 1


def test_question_is_asked_once(monkeypatch):
    """Повторний контакт після відповіді веде у звичайне вітання."""
    backend = Backend(linked=False)
    contact = message(contact=CONTACT)
    sent = talk(monkeypatch, backend, message(text=CARD), contact, contact)
    assert len(backend.asked) == 1
    assert "Тицьни питання знизу" in sent[-1].text


def test_unknown_card_invites_to_type_a_name(monkeypatch):
    backend = Backend(linked=True, card=404)
    (reply,) = talk(monkeypatch, backend, message(text=CARD))
    assert "Напиши її ім'я й прізвище" in reply.text
    assert not backend.asked


def test_second_tap_while_answering_gets_reaction(monkeypatch):
    backend = Backend(linked=True, stream=429)
    question, reaction = talk(monkeypatch, backend, message(text=CARD))
    assert isinstance(question, SendMessage)
    assert isinstance(reaction, SetMessageReaction)
    # /start уже видалено, тож реакція — на показаному питанні
    assert reaction.message_id == 101


@pytest.mark.parametrize("text", ["/start", "/start щось", "/start ib", "/start other_1"])
def test_other_starts_greet_as_before(monkeypatch, text):
    backend = Backend(linked=True)
    (greeting,) = talk(monkeypatch, backend, message(text=text))
    assert greeting.text.startswith("З поверненням, Тест!")
    assert not backend.asked


def test_typed_question_has_no_source(monkeypatch):
    backend = Backend(linked=True)
    talk(monkeypatch, backend, message(text="Хто такий Тестчук?"))
    assert [(b["message"], b["source"]) for b in backend.asked] == [
        ("Хто такий Тестчук?", None)
    ]


@pytest.mark.parametrize(
    ("text", "starts"),
    [
        ("/start", [None]),
        ("/start mcp_login", ["mcp_login"]),
        (CARD, ["infobook"]),
        ("/help", []),
        ("/mcp_login", []),
    ],
)
def test_start_is_recorded_before_linking(monkeypatch, text, starts):
    backend = Backend(linked=False)
    assert talk(monkeypatch, backend, message(text=text))
    assert backend.starts == starts


def test_failed_start_record_does_not_stop_reply(monkeypatch):
    backend = Backend(linked=True, start=500)
    talk(monkeypatch, backend, message(text=CARD))
    assert [item["message"] for item in backend.asked] == [QUESTION]


@pytest.mark.parametrize(
    ("backend", "messages", "expected"),
    [
        (Backend(linked=True), [message(text=CARD)], [10]),
        (Backend(linked=True, card=404), [message(text=CARD)], []),
        (Backend(linked=True), [message(text="/start")], []),
        # /start до номера й сам контакт лишаються
        (
            Backend(linked=False),
            [message(text=CARD), message(contact=CONTACT)],
            [],
        ),
    ],
)
def test_only_answered_card_start_is_deleted(monkeypatch, backend, messages, expected):
    deleted: list[int] = []
    talk(monkeypatch, backend, *messages, deleted=deleted)
    assert deleted == expected


def test_answer_comes_even_if_start_stays(monkeypatch):
    backend = Backend(linked=True)
    _, answer = talk(monkeypatch, backend, message(text=CARD), can_delete=False)
    assert answer.rich_message.markdown == "Досьє"


def test_recognised_member_is_greeted_without_phone(monkeypatch):
    class Fresh(Backend):
        def __call__(self, request):
            response = super().__call__(request)
            if request.url.path == "/auth/me":
                return httpx.Response(200, json=response.json() | {"is_new": True})
            return response

    (greeting,) = talk(monkeypatch, Fresh(linked=True), message(text="/start"))
    assert greeting.text.startswith("Привіт, Тест! Знаю тебе з інфобуку")
    assert "номер" not in greeting.text
