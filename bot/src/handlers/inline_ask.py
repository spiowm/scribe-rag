"""Питання боту з будь-якого чату: `@бот коли МВ`.

Вибраний рядок одразу надсилає в чат повідомлення «Шукаю…» від імені людини,
а бот редагує його за `inline_message_id`, тож додавати бота в чат не треба.
Telegram дає цей id, лише якщо в BotFather увімкнено /setinlinefeedback і під
повідомленням є inline-кнопка.
"""

import asyncio
import html
import logging
import time

import httpx
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputRichMessage,
    InputRichMessageContent,
)

from src import rich
from src.api_client import ApiClient
from src.handlers import stickers
from src.handlers.admin import alert

logger = logging.getLogger(__name__)
router = Router()

PREFIX = "ask:"
GENERAL, FULL = "general", "full"
# Запит приходить майже на кожну літеру, а диски людини міняються рідко.
DRIVES_TTL = 60.0
DRIVES_TIMEOUT = 3.0
# Частіші правки одного повідомлення впираються в ліміт Телеграма.
EDIT_EVERY = 3.0
# Опис рядка в Telegram короткий, а дисків буває майже двадцять.
DRIVES_SHOWN = 3
FAILED = "Не вдалося відповісти. Спробуй трохи пізніше."

_drives: dict[int, tuple[float, list[str]]] = {}
_running: set[asyncio.Task] = set()


async def enabled_drives(api_client: ApiClient, telegram_id: int) -> list[str] | None:
    """Назви дисків, де бот шукає для людини. None — членство не підтверджено."""
    cached = _drives.get(telegram_id)
    if cached and time.monotonic() - cached[0] < DRIVES_TTL:
        return cached[1]
    async with asyncio.timeout(DRIVES_TIMEOUT):
        view = await api_client.drives(telegram_id)
    if view is None:
        return None
    names = [drive["name"] for drive in view["drives"] if drive["on"]]
    _drives[telegram_id] = (time.monotonic(), names)
    return names


def clean(query: str) -> str:
    """Питання без `?` на початку: раніше так шукали документи."""
    return query.strip().lstrip("?").strip()


def drives_line(names: list[str]) -> str:
    rest = len(names) - DRIVES_SHOWN
    tail = f" і ще {rest}" if rest > 0 else ""
    return f"+ {', '.join(names[:DRIVES_SHOWN])}{tail}"


def waiting(question: str, state: str) -> InputRichMessage:
    return InputRichMessage(
        html=f"<p><b>{html.escape(question)}</b></p><p><i>{html.escape(state)}</i></p>"
    )


async def open_bot(bot: Bot) -> InlineKeyboardMarkup:
    """Без кнопки Telegram не дасть `inline_message_id`. Посилання, а не колбек:
    натискання з чужих чатів `PrivateOnly` відкидає."""
    url = f"https://t.me/{(await bot.me()).username}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Відкрити бота", url=url)]]
    )


@router.inline_query(~F.query.startswith(stickers.PREFIX))
async def offer(query: InlineQuery, api_client: ApiClient, bot: Bot) -> None:
    question = clean(query.query)
    results: list[InlineQueryResultArticle] = []
    button = None
    try:
        drives = await enabled_drives(api_client, query.from_user.id)
    except (httpx.HTTPError, ValueError, TimeoutError) as exc:
        logger.warning("Диски для інлайну недоступні (%s)", type(exc).__name__)
    else:
        if drives is None:
            button = InlineQueryResultsButton(
                text="Підтвердити членство", start_parameter="ask"
            )
        elif not question:
            button = InlineQueryResultsButton(
                text=f"Напиши питання або {stickers.PREFIX} і слово для стікера",
                start_parameter="ask",
            )
        else:
            rows = [
                (GENERAL, f"Спитати: {question}", "Загальна база, довідник, розсилка")
            ]
            if drives:
                rows.append(
                    (
                        FULL,
                        "Спитати з моїми дисками",
                        f"{drives_line(drives)}\nВідповідь побачить увесь чат",
                    )
                )
            markup = await open_bot(bot)
            results = [
                InlineQueryResultArticle(
                    id=PREFIX + mode,
                    title=title,
                    description=description,
                    input_message_content=InputRichMessageContent(
                        rich_message=waiting(question, "Шукаю…")
                    ),
                    reply_markup=markup,
                )
                for mode, title, description in rows
            ]
    try:
        await query.answer(results, cache_time=0, is_personal=True, button=button)
    except TelegramBadRequest:
        logger.debug("Телеграм відхилив відповідь на інлайн-запит", exc_info=True)


@router.chosen_inline_result(F.result_id.startswith(PREFIX))
async def answer(chosen: ChosenInlineResult, api_client: ApiClient, bot: Bot) -> None:
    if chosen.inline_message_id is None:
        logger.warning("інлайн-питання без inline_message_id, редагувати нічого")
        return
    task = asyncio.current_task()
    assert task
    _running.add(task)
    message = Shared(bot, chosen.inline_message_id, clean(chosen.query))
    try:
        await message.run(chosen, api_client)
    except asyncio.CancelledError:
        await message.finish("Бот перезапускається. Спитай ще раз за хвилину.")
        raise
    finally:
        _running.discard(task)


async def stop() -> None:
    """Дописує незавершені відповіді перед зупинкою бота, інакше вони назавжди
    лишилися б на «Шукаю…»."""
    tasks = list(_running)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class Shared:
    """Одне інлайн-повідомлення в чужому чаті, від «Шукаю…» до відповіді."""

    def __init__(self, bot: Bot, inline_message_id: str, question: str):
        self.bot = bot
        self.id = inline_message_id
        self.question = question
        self.state = self.shown = "Шукаю…"

    async def edit(self, content: InputRichMessage) -> None:
        await self.bot.edit_message_text(
            inline_message_id=self.id,
            rich_message=content,
            # Без повторної розмітки кнопка зникає.
            reply_markup=await open_bot(self.bot),
        )

    async def show_progress(self) -> None:
        while True:
            await asyncio.sleep(EDIT_EVERY)
            if self.state == self.shown:
                continue
            state = self.state
            try:
                await self.edit(waiting(self.question, state))
                self.shown = state
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after)
            except Exception:
                logger.debug("етап пошуку не показано", exc_info=True)

    async def finish(self, reply: str) -> None:
        """Ставить остаточний текст: з розміткою, інакше голий, інакше відмову."""
        title = html.escape(self.question)
        versions = [
            InputRichMessage(
                markdown=f"<b>{rich.literal(self.question)}</b>\n\n{rich.prepare(reply)}"
            ),
            InputRichMessage(html=f"<b>{title}</b>\n\n{rich.plain(reply)}"),
            waiting(self.question, FAILED),
        ]
        for version in versions:
            try:
                try:
                    await self.edit(version)
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(exc.retry_after)
                    await self.edit(version)
                return
            except TelegramBadRequest:
                logger.warning("інлайн-відповідь відхилено", exc_info=True)
            except Exception:
                logger.exception("інлайн-відповідь не доставлено")
                return

    async def run(self, chosen: ChosenInlineResult, api_client: ApiClient) -> None:
        progress = asyncio.create_task(self.show_progress())
        reply = problem = None
        text = FAILED
        try:
            async for event in api_client.chat_stream(
                message=self.question,
                telegram_id=chosen.from_user.id,
                telegram_username=chosen.from_user.username or "",
                bot_id=self.bot.id,
                inline=chosen.result_id.removeprefix(PREFIX),
            ):
                if event["type"] == "status":
                    self.state = event["text"]
                elif event["type"] == "reply":
                    reply = event["text"]
                elif event["type"] == "error":
                    problem = event.get("text") or "ланцюг упав"
            if not reply and not problem:
                problem = "порожня відповідь"
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 429:
                text = "Ще відповідаю на твоє попереднє питання. Спитай трохи згодом."
            elif status == 403:
                text = "Спершу підтверди членство: відкрий бота й натисни Start."
            else:
                problem = f"бекенд віддав {status}"
        except Exception as exc:
            logger.exception("інлайн-запит не дійшов")
            problem = f"{type(exc).__name__}: {exc}"
        finally:
            progress.cancel()
            # Запізніла правка з етапом не має лягти поверх відповіді.
            await asyncio.gather(progress, return_exceptions=True)
        await self.finish(reply or text)
        if problem:
            await alert(self.bot, chosen.from_user, problem, self.question)
