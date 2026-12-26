import asyncio
import html
import logging
import time

import httpx
from aiogram import Bot, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputRichMessage
from aiogram.utils.chat_action import ChatActionSender

from src import rich
from src.api_client import ApiClient
from src.handlers.admin import alert
from src.handlers.rating import keyboard
from src.handlers.stickers import PREFIX

logger = logging.getLogger(__name__)

router = Router()

# Ліміт підпису в Телеграма — 1024 символи. Заміряно по корпусу: підпис із
# каналу доходить до 858, тож обрізаємо з запасом і в ліміт не впираємось.
CAPTION_MAX = 400

# Кнопка під мемом вставляє ім'я бота в поле вводу цього ж чату й одразу
# відкриває інлайн-видачу стікерів: так само діє плашка «via @бот», яку бот
# своєму повідомленню поставити не може. Дужка вмикає саме стікери, а слово
# після неї необов'язкове: без нього видача за замовчуванням.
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

    Екрануємо, бо йде з parse_mode=HTML: `<` у тексті валить розбір
    («can't parse entities»), і тоді мем не надсилається зовсім. Обрізаємо до
    екранування, бо обрив усередині `&amp;` дав би те саме.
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


@router.message()
async def handle_chat(message: types.Message, api_client: ApiClient, bot: Bot):
    if message.from_user is None or message.text is None:
        return
    await ask(message, message.text, api_client, bot)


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
    assert message.from_user
    target = reply_to or message
    async with ChatActionSender.typing(chat_id=message.chat.id, bot=bot):
        async def draft(text: str) -> None:
            """Чернетка «Думаю…» — окраса, і її збій не має валити відповідь.

            На довгій відповіді тикер стукає сюди щодві секунди, тобто на
            двохвилинній генерації це шістдесят викликів до Телеграма. Один
            колись відвалюється по таймауту, і раніше TelegramNetworkError
            вилітав із хендлера разом із готовою відповіддю.
            """
            try:
                await bot.send_rich_message_draft(
                    chat_id=message.chat.id,
                    draft_id=message.message_id,
                    rich_message=InputRichMessage(
                        html=f"<tg-thinking>{text}</tg-thinking>"
                    ),
                )
            except Exception:
                logger.debug("чернетка не оновилась", exc_info=True)

        reply = None
        answer_id = None
        state = "Думаю…"
        started = time.monotonic()

        async def ticker() -> None:
            """Цокає секунди в чернетці, поки ланцюг мовчить."""
            while True:
                await asyncio.sleep(2)
                await draft(f"{state} · {int(time.monotonic() - started)} с")

        tick = asyncio.create_task(ticker())
        media_task: asyncio.Task[None] | None = None
        try:
            # Чернетку не малюємо одразу: мем приходить на ~0.7 с, а тикер
            # спить дві секунди перед першим малюнком — так картинка
            # виявляється в чаті першою. Проміжок прикриває індикатор набору.
            async for event in api_client.chat_stream(
                message=text,
                telegram_id=message.from_user.id,
                telegram_username=message.from_user.username or "",
                bot_id=bot.id,
                source=source,
            ):
                if event["type"] == "status":
                    state = event["text"]
                    await draft(f"{state} · {int(time.monotonic() - started)} с")
                elif event["type"] in {"meme", "sticker"} and media_task is None:
                    # Надсилання медіа не затримує читання подій відповіді.
                    media_task = asyncio.create_task(send_waiting_media(target, event))
                elif event["type"] == "reply":
                    reply = event["text"]
                    answer_id = event.get("message_id")
                elif event["type"] == "error":
                    await target.reply(
                        "Вибач, зараз не можу відповісти. Спробуй трохи пізніше."
                    )
                    await alert(
                        bot, message.from_user, event.get("text") or "ланцюг упав", text
                    )
                    return
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                # Ще пишемо попередню відповідь. Реакція замість тексту, щоб
                # десяток надісланих поспіль повідомлень не дав десяток реплаїв.
                await target.react([types.ReactionTypeEmoji(emoji="💅")])
                return
            elif exc.response.status_code == 403:
                await target.reply("Спершу підтверди членство — натисни /start")
                return
            await target.reply(
                "Вибач, зараз не можу відповісти. Спробуй трохи пізніше."
            )
            await alert(
                bot, message.from_user, f"бекенд віддав {exc.response.status_code}", text
            )
            return
        except Exception as exc:
            # Бекенд ліг, таймаут, обрив стріму: раніше це вилітало з хендлера
            # й людина не бачила взагалі нічого.
            logger.exception("запит не дійшов")
            await target.reply(
                "Вибач, зараз не можу відповісти. Спробуй трохи пізніше."
            )
            await alert(
                bot, message.from_user, f"{type(exc).__name__}: {exc}", text
            )
            return
        finally:
            tick.cancel()
            if media_task is not None:
                media_task.cancel()

    if not reply:
        await target.reply("Спершу підтверди членство — натисни /start")
        return
    logger.info("reply: %d символів, починається з %r", len(reply), reply[:80])
    try:
        await target.reply_rich(
            rich_message=InputRichMessage(markdown=rich.prepare(reply)),
            reply_markup=keyboard(answer_id) if answer_id else None,
        )
    except TelegramBadRequest:
        # Решту збоїв розбору наперед не передбачити, а готова відповідь
        # важливіша за розмітку, тож вона йде голим текстом.
        logger.warning("markdown не розібрався, відповідь іде текстом", exc_info=True)
        await target.reply_rich(
            rich_message=InputRichMessage(html=rich.plain(reply)),
            reply_markup=keyboard(answer_id) if answer_id else None,
        )
