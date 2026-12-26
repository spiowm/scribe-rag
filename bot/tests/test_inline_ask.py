import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import EditMessageText
from aiogram.types import ChosenInlineResult, InlineQuery, Update, User

from src.handlers import inline_ask, inline_choice, stickers
from src.private_only import PrivateOnly

USER = User(id=1, is_bot=False, first_name="Fixture", username="fixture_nick")
ROUTERS = (inline_ask.router, stickers.router, inline_choice.router)
DRIVES = {"drives": [{"name": "BTW", "on": True}, {"name": "EJF", "on": False}]}
METHOD = EditMessageText(text="x")


class Api:
    """Бекенд: диски людини й події однієї відповіді."""

    def __init__(self, drives=DRIVES, events=(), error=None):
        self.drives = AsyncMock(return_value=drives)
        self.search_stickers = AsyncMock(return_value=None)
        self.inline_chosen = AsyncMock()
        self.events, self.error, self.asked = events, error, []

    async def chat_stream(self, **kwargs):
        self.asked.append(kwargs)
        if self.error:
            raise self.error
        for event in self.events:
            if event is None:
                await asyncio.Event().wait()
            elif isinstance(event, float):
                await asyncio.sleep(event)
            else:
                yield event


@pytest.fixture
def telegram(monkeypatch):
    """Виклики Bot API замість мережі."""
    call = AsyncMock(return_value=True)
    monkeypatch.setattr(Bot, "__call__", call)
    monkeypatch.setattr(
        Bot, "me", AsyncMock(return_value=SimpleNamespace(username="fixture_bot"))
    )
    monkeypatch.setattr(inline_ask, "_drives", {})
    monkeypatch.setattr(inline_ask, "alert", AsyncMock())
    return call


async def feed(api: Api, **update) -> None:
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(PrivateOnly())
    dispatcher.include_routers(*ROUTERS)
    bot = Bot(token="42:FIXTURE")
    try:
        await dispatcher.feed_update(bot, Update(update_id=1, **update), api_client=api)
    finally:
        await bot.session.close()
        for router in ROUTERS:
            router._parent_router = None


def offer(telegram, api: Api, text: str):
    query = InlineQuery(id="q", from_user=USER, query=text, offset="", chat_type="group")
    asyncio.run(feed(api, inline_query=query))
    return telegram.await_args.args[0]


def chosen(result_id="ask:full", message_id="inline-1") -> ChosenInlineResult:
    return ChosenInlineResult(
        result_id=result_id,
        from_user=USER,
        query="Коли *МВ*?",
        inline_message_id=message_id,
    )


def edits(telegram) -> list[EditMessageText]:
    calls = [c.args[0] for c in telegram.await_args_list]
    assert all(isinstance(c, EditMessageText) for c in calls)
    # Кожна правка несе кнопку, інакше Telegram її прибере.
    assert all(c.reply_markup and c.inline_message_id == "inline-1" for c in calls)
    return calls


def test_offers_general_first_and_own_drives_second(telegram):
    general, full = offer(telegram, Api(), "? Коли <МВ>").results
    assert (general.id, full.id) == ("ask:general", "ask:full")
    assert general.title == "Спитати: Коли <МВ>"
    assert "BTW" in full.description and "EJF" not in full.description
    assert "&lt;МВ&gt;" in general.input_message_content.rich_message.html
    [[button]] = general.reply_markup.inline_keyboard
    assert button.url == "https://t.me/fixture_bot"


def test_long_drive_list_is_cut():
    assert inline_ask.drives_line(["A", "B", "C"]) == "+ A, B, C"
    assert inline_ask.drives_line(["A", "B", "C", "D", "E"]) == "+ A, B, C і ще 2"


def test_one_row_without_drives(telegram):
    answer = offer(telegram, Api(drives={"drives": []}), "МВ")
    assert [row.id for row in answer.results] == ["ask:general"]


@pytest.mark.parametrize(
    ("api", "text", "button"),
    [
        (Api(drives=None), "МВ", "Підтвердити членство"),
        (Api(), " ? ", "Напиши питання або ) і слово для стікера"),
    ],
)
def test_button_instead_of_rows(telegram, api, text, button):
    answer = offer(telegram, api, text)
    assert answer.results == []
    assert answer.button.text == button


def test_backend_failure_gives_empty_offer(telegram):
    api = Api()
    api.drives.side_effect = httpx.ConnectError("fixture")
    answer = offer(telegram, api, "МВ")
    assert answer.results == [] and answer.button is None


def test_parenthesis_goes_to_stickers(telegram):
    api = Api()
    offer(telegram, api, ")кава")
    api.search_stickers.assert_awaited_once_with(1, "кава", 0, 42, "group")
    api.drives.assert_not_awaited()


def test_drives_are_asked_once_per_minute(telegram):
    api = Api()
    offer(telegram, api, "М")
    offer(telegram, api, "МВ")
    api.drives.assert_awaited_once()


def test_answer_replaces_the_waiting_message(telegram, monkeypatch):
    monkeypatch.setattr(inline_ask, "EDIT_EVERY", 0.01)
    api = Api(
        events=[
            {"type": "status", "text": "Читаю документ"},
            0.05,
            {"type": "reply", "text": "У **березні**", "message_id": 5},
        ]
    )
    asyncio.run(feed(api, chosen_inline_result=chosen()))
    progress, final = edits(telegram)
    assert "Читаю документ" in progress.rich_message.html
    assert final.rich_message.markdown == (
        "<b>Коли &#42;МВ&#42;&#63;</b>\n\nУ **березні**"
    )
    assert api.asked[0]["inline"] == "full"
    assert api.asked[0]["message"] == "Коли *МВ*?"
    api.inline_chosen.assert_not_awaited()
    inline_ask.alert.assert_not_awaited()


def status_error(code: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        "fixture", request=httpx.Request("POST", "http://b"), response=httpx.Response(code)
    )


@pytest.mark.parametrize(
    ("api", "text", "alerts"),
    [
        (Api(error=status_error(429)), "Ще відповідаю", False),
        (Api(error=status_error(403)), "підтверди членство", False),
        (Api(error=status_error(500)), "Не вдалося", True),
        (Api(error=httpx.ReadTimeout("fixture")), "Не вдалося", True),
        (Api(events=[{"type": "error", "text": "ланцюг"}]), "Не вдалося", True),
        (Api(events=[]), "Не вдалося", True),
    ],
)
def test_every_failure_ends_the_waiting(telegram, api, text, alerts):
    asyncio.run(feed(api, chosen_inline_result=chosen()))
    [final] = edits(telegram)
    assert text in final.rich_message.markdown
    assert inline_ask.alert.await_count == alerts


def test_rejected_markup_and_flood_do_not_lose_the_answer(telegram):
    telegram.side_effect = [
        TelegramBadRequest(METHOD, "can't parse"),
        TelegramRetryAfter(METHOD, "flood", retry_after=0),
        True,
    ]
    api = Api(events=[{"type": "reply", "text": "Відповідь"}])
    asyncio.run(feed(api, chosen_inline_result=chosen()))
    final = edits(telegram)[-1]
    assert final.rich_message.markdown is None
    assert "Відповідь" in final.rich_message.html


def test_shutdown_finishes_open_messages(telegram):
    async def run():
        api = Api(events=[None])
        task = asyncio.create_task(feed(api, chosen_inline_result=chosen()))
        while not api.asked:
            await asyncio.sleep(0)
        await inline_ask.stop()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    [final] = edits(telegram)
    assert "перезапускається" in final.rich_message.markdown
    assert not inline_ask._running


def test_without_message_id_nothing_is_asked(telegram):
    api = Api()
    asyncio.run(feed(api, chosen_inline_result=chosen(message_id=None)))
    assert api.asked == []
    telegram.assert_not_awaited()


def test_sticker_choice_still_reaches_the_journal(telegram):
    api = Api()
    asyncio.run(feed(api, chosen_inline_result=chosen(result_id="sticker-1")))
    assert api.asked == []
    api.inline_chosen.assert_awaited_once()
