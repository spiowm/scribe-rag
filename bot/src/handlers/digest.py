"""/digest: особистий звіт за тиждень і добровільна підписка на нього."""

import asyncio
import html
import logging
from contextlib import suppress
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router, types
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.api_client import ApiClient

logger = logging.getLogger(__name__)

router = Router()

KYIV = ZoneInfo("Europe/Kyiv")
PREFIX = "digest:"
# Час розсилки вирішує бекенд, тут лише як часто питати.
CHECK_SECONDS = 300
TITLE = 70  # символів назви; з лімітами бекенда весь звіт вміщається в 4096


def _link(item: dict, key: str = "title") -> str:
    title = item[key] or "без назви"
    if len(title) > TITLE:
        title = title[:TITLE].rstrip() + "…"
    title = html.escape(title)
    if not item["url"]:
        return title
    return f'<a href="{html.escape(item["url"])}">{title}</a>'


def render(report: dict) -> str:
    since, until = (
        datetime.fromisoformat(report[key]).astimezone(KYIV)
        for key in ("since", "until")
    )
    lines = [f"🗓 <b>Твій тиждень у BEST</b> · {since:%d.%m}–{until:%d.%m}"]
    if report["mentions"]:
        lines += ["", "👤 <b>Тебе згадали в нових документах</b>"]
        for m in report["mentions"]:
            lines.append(f"• {_link(m)}\n<i>{html.escape(m['text'])}</i>")
    if report["letters"]:
        lines += ["", "📬 <b>Нові листи розсилки</b>"]
        for letter in report["letters"]:
            mark = " — <b>там є ти</b>" if letter["mentioned"] else ""
            lines.append(f"• {_link(letter, 'subject')}{mark}")
        if report["more_letters"]:
            lines.append(f"• і ще {report['more_letters']}")
    if report["drives"]:
        lines += ["", "🗂 <b>Нове в документах</b>"]
        for drive in report["drives"]:
            shown = ", ".join(_link(d) for d in drive["docs"])
            rest = drive["count"] - len(drive["docs"])
            tail = f" і ще {rest}" if rest else ""
            lines.append(f"• {html.escape(drive['name'])}: {shown}{tail}")
        if report["more_documents"]:
            lines.append(f"• на інших дисках: ще {report['more_documents']}")
    if len(lines) == 1:
        lines += ["", "Тиша: ні листів, ні нових документів, які тобі видно."]
    return "\n".join(lines)


def keyboard(enabled: bool) -> InlineKeyboardMarkup:
    text = "🔕 Більше не надсилати" if enabled else "🔔 Надсилати щопонеділка"
    data = PREFIX + ("off" if enabled else "on")
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=data)]]
    )


@router.message(Command("digest"))
async def cmd_digest(message: types.Message, api_client: ApiClient):
    assert message.from_user
    data = await api_client.digest(message.from_user.id)
    if data is None:
        await message.reply("Спершу підтверди, що ти член BEST Lviv: /start")
        return
    if data["report"] is None:
        await message.reply("Не знайшов тебе в інфобуці, тож звіту не зберу.")
        return
    await message.reply(
        render(data["report"]),
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=keyboard(data["enabled"]),
    )


@router.callback_query(F.data.startswith(PREFIX))
async def on_toggle(callback: types.CallbackQuery, api_client: ApiClient):
    wanted = callback.data == PREFIX + "on"
    enabled = await api_client.set_digest(callback.from_user.id, wanted)
    if enabled is None:
        await callback.answer("Спершу підтверди, що ти член BEST Lviv: /start")
        return
    await callback.answer(
        "Надсилатиму щопонеділка о 10:00" if enabled else "Більше не надсилатиму"
    )
    if isinstance(callback.message, types.Message):
        # Подвійне натискання дає «message is not modified» — це не помилка.
        with suppress(TelegramBadRequest):
            await callback.message.edit_reply_markup(reply_markup=keyboard(enabled))


async def send_due(bot: Bot, api_client: ApiClient) -> int:
    """Надсилає звіти всім, кому пора. Бекенд уже позначив їх надісланими, тож
    збій пропускає тиждень однієї людини, а не дублює звіт."""
    sent = 0
    while (due := await api_client.next_digest())["telegram_id"] is not None:
        report, chat_id = due["report"], due["telegram_id"]
        if not report or not any(report[k] for k in ("letters", "mentions", "drives")):
            continue

        async def send() -> None:
            await bot.send_message(
                chat_id,
                render(report),
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=keyboard(True),
            )

        try:
            try:
                await send()
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after)
                await send()
            sent += 1
        except TelegramForbiddenError:
            # Бота заблоковано: підписка вимикається, щоб не стукати щотижня.
            await api_client.set_digest(chat_id, False)
        except Exception:
            logger.warning("тижневий звіт не надіслано", exc_info=True)
        await asyncio.sleep(0.1)
    return sent


async def loop(bot: Bot, api_client: ApiClient) -> None:
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        try:
            if sent := await send_due(bot, api_client):
                logger.info("тижневих звітів надіслано: %d", sent)
        except Exception:
            logger.warning("тижневі звіти: перевірка не вдалась", exc_info=True)
