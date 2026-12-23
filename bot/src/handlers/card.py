"""Перехід із картки людини в інфобук-боті: t.me/<бот>?start=ib_<ключ>."""

import html
import logging

import httpx
from aiogram import Bot, types
from aiogram.exceptions import TelegramAPIError

from src.api_client import ApiClient
from src.handlers.chat import ask

logger = logging.getLogger(__name__)

PREFIX = "ib_"
# Під цим ім'ям ключ картки чекає у стані розмови на підтвердження номера.
PENDING = "card"


async def ask_about_card(
    message: types.Message, key: str, api_client: ApiClient, bot: Bot
) -> bool:
    """Ставить питання про людину з картки. False — номер ще не підтверджено."""
    assert message.from_user
    try:
        question = await api_client.card_question(message.from_user.id, key)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            return False
        if exc.response.status_code == 404:
            # Посилання бите, або ім'я в інфобуці відтоді виправили.
            await message.reply(
                "Не знайшов людину з цієї картки в інфобуці. "
                "Напиши її ім'я й прізвище, і я пошукаю."
            )
            return True
        logger.exception("картка не відкрилась")
    except httpx.HTTPError:
        logger.exception("картка не відкрилась")
    else:
        # Замість payload Telegram показує лише /start, тож питання треба назвати.
        asked = await message.answer(
            f"🔎 <b>{html.escape(question)}</b>", parse_mode="HTML"
        )
        # Кожен тап по картці лишав би в чаті /start; контакт із номером не чіпати.
        if message.text:
            try:
                await message.delete()
            except TelegramAPIError:
                logger.debug("/start не видалився", exc_info=True)
        await ask(message, question, api_client, bot, source="infobook", reply_to=asked)
        return True
    await message.reply("Вибач, зараз не можу відповісти. Спробуй трохи пізніше.")
    return True
