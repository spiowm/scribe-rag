import asyncio
import contextlib
import html
import logging
import time

import httpx
from aiogram import Bot, F, Router, types
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputRichMessage
from aiogram.utils.chat_action import ChatActionSender

from src import rich
from src.api_client import ApiClient
from src.handlers.admin import alert
from src.handlers.errors import FAILED
from src.handlers.rating import keyboard
from src.handlers.stickers import PREFIX

logger = logging.getLogger(__name__)

router = Router()

# Ліміт підпису в Телеграма — 1024 символи разом із посиланням на пост.
CAPTION_MAX = 400

# Замінює плашку «via @бот», яку бот своєму повідомленню поставити не може:
# відкриває інлайн-видачу стікерів у цьому ж чаті. Слово після дужки
# необов'язкове: без нього видача за замовчуванням.
SEARCH_KEYBOARD = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🔍 Шукати стікери", switch_inline_query_current_chat=PREFIX
            )
        ]
    ]
)


def meme_caption(event: dict) -> str:
    """Текст під мемом: підпис із каналу і лінк на пост, більше нічого.

    Обрізання — до екранування: обрив усередині `&amp;` зламав би розбір HTML,
    і мем не надіслався б зовсім.
    """
    head = html.escape((event.get("caption") or "").strip()[:CAPTION_MAX])
    link = event.get("link")
    parts = [
        head,
        f'<a href="{link}">🔗 пост у каналі</a>' if link else "",
    ]
    return "\n\n".join(part for part in parts if part)


async def send_waiting_media(message: types.Message, event: dict) -> None:
    try:
        if event["type"] == "sticker":
            await message.answer_sticker(
                sticker=event["file_id"], reply_markup=SEARCH_KEYBOARD
            )
        else:
            await message.answer_photo(
                photo=event["url"],
                caption=meme_caption(event),
                parse_mode="HTML",
                reply_markup=SEARCH_KEYBOARD,
            )
    except Exception:
        logger.warning("Медіа під час очікування не надіслано", exc_info=True)


# Повідомлення «дійшло, але прочитати не вмію» замість тиші. Стікерів тут немає:
# їх у цей чат надсилає кнопка SEARCH_KEYBOARD.
@router.message(
    F.photo | F.voice | F.audio | F.video | F.video_note | F.animation | F.document
)
async def handle_media(message: types.Message):
    await message.reply("Поки читаю лише текст. Напиши питання словами.")


@router.message(F.text)
async def handle_chat(message: types.Message, api_client: ApiClient, bot: Bot):
    if message.from_user is None or message.text is None:
        return
    await ask(message, message.text, api_client, bot)


# Питання, на які бот саме відповідає.
_running: set[asyncio.Task] = set()


async def stop() -> None:
    """Обриває відповіді в роботі перед зупинкою бота; `ask` каже про це людині."""
    tasks = list(_running)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def ask(
    message: types.Message,
    text: str,
    api_client: ApiClient,
    bot: Bot,
    source: str | None = None,
    reply_to: types.Message | None = None,
) -> None:
    """Ставить питання бекенду й відповідає на `reply_to` (типово на `message`).

    Текст окремо, бо питання з картки інфобук-бота людина не набирала: її
    повідомлення там — /start або контакт, а питання написав бот. До того ж
    /start на той час уже видалено, тож відповідати й реагувати на нього не можна.
    """
    target = reply_to or message
    task = asyncio.current_task()
    assert task
    _running.add(task)
    try:
        answer = await wait_for_answer(message, target, text, api_client, bot, source)
        if problem := answer.get("problem"):
            await fail(message, target, bot, problem, text)
            return
        message_id = answer.get("message_id")
        await rich.send(
            target.reply_rich,
            answer["text"],
            keyboard(message_id) if message_id else None,
        )
    except asyncio.CancelledError:
        # Збій Telegram тут не має підмінити собою скасування.
        with contextlib.suppress(TelegramAPIError):
            await target.reply("Бот перезапускається. Спитай ще раз за хвилину.")
        raise
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 429:
            # Попередня відповідь ще пишеться. Реакція замість тексту, щоб
            # десяток повідомлень поспіль не дав десяток реплаїв.
            await target.react([types.ReactionTypeEmoji(emoji="💅")])
        elif status == 403:
            await target.reply("Спершу підтверди членство — натисни /start")
        else:
            await fail(message, target, bot, f"бекенд віддав {status}", text)
    except Exception as exc:
        logger.exception("відповідь не дійшла")
        await fail(message, target, bot, f"{type(exc).__name__}: {exc}", text)
    finally:
        _running.discard(task)


async def fail(
    message: types.Message, target: types.Message, bot: Bot, problem: str, text: str
) -> None:
    # Спершу власнику: якщо Телеграм не приймає повідомлень, reply теж упаде.
    await alert(bot, message.from_user, problem, text)
    await target.reply(FAILED)


async def wait_for_answer(
    message: types.Message,
    target: types.Message,
    text: str,
    api_client: ApiClient,
    bot: Bot,
    source: str | None,
) -> dict:
    """Чекає на відповідь бекенда, показуючи етапи й надсилаючи мем чи стікер.

    Вертає подію `reply` або `{"problem": причина}`.
    """
    assert message.from_user
    state = "Думаю…"
    started = time.monotonic()

    async def draft() -> None:
        """Чернетка з етапом і секундами. Її збій не має валити відповідь."""
        shown = f"{html.escape(state)} · {int(time.monotonic() - started)} с"
        try:
            await bot.send_rich_message_draft(
                chat_id=message.chat.id,
                draft_id=message.message_id,
                rich_message=InputRichMessage(
                    html=f"<tg-thinking>{shown}</tg-thinking>"
                ),
            )
        except Exception:
            logger.debug("чернетка не оновилась", exc_info=True)

    async def ticker() -> None:
        # Пауза перед першою чернеткою навмисна: мем приходить швидше і стає в
        # чаті вище за неї. До того часу видно індикатор набору.
        while True:
            await asyncio.sleep(2)
            await draft()

    answer = {"problem": "порожня відповідь"}
    media_task: asyncio.Task[None] | None = None
    async with ChatActionSender.typing(chat_id=message.chat.id, bot=bot):
        tick = asyncio.create_task(ticker())
        try:
            async for event in api_client.chat_stream(
                message=text,
                telegram_id=message.from_user.id,
                telegram_username=message.from_user.username or "",
                bot_id=bot.id,
                source=source,
            ):
                if event["type"] == "status":
                    state = event["text"]
                    await draft()
                elif event["type"] in {"meme", "sticker"} and media_task is None:
                    # Надсилання медіа не затримує читання подій відповіді.
                    media_task = asyncio.create_task(send_waiting_media(target, event))
                elif event["type"] == "reply":
                    answer = event
                elif event["type"] == "error":
                    answer = {"problem": event.get("text") or "ланцюг упав"}
        finally:
            tick.cancel()
            if media_task is not None:
                media_task.cancel()
    return answer
