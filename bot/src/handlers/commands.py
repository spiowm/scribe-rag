import html
import logging

import httpx
from aiogram import Bot, F, Router, types
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

from src.api_client import ApiClient
from src.config import settings
from src.handlers.card import PENDING, PREFIX, ask_about_card
from src.handlers.onboarding import help_text, starter_kb

logger = logging.getLogger(__name__)
router = Router()


@router.message.middleware()
async def record_start(handler, message: types.Message, data: dict):
    """Записує кожен /start з джерелом переходу; збій запису відповіді не зупиняє."""
    command: CommandObject | None = data.get("command")
    if command and command.command == "start" and message.from_user:
        args = command.args or ""
        source = "infobook" if args.startswith(PREFIX) else None
        if args == "mcp_login":
            source = args
        try:
            await data["api_client"].started(message.from_user.id, source)
        except httpx.HTTPError as exc:
            logger.warning("Старт не записано: %r", exc)
    return await handler(message, data)


kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Поділитись своїм номером", request_contact=True)]],
    resize_keyboard=True,
    one_time_keyboard=True,
)


# Посилання зі сторінки входу: t.me/<бот>?start=mcp_login. Стоїть вище за
# cmd_start, бо Command("start") теж зловив би /start mcp_login.
@router.message(CommandStart(deep_link=True, magic=F.args == "mcp_login"))
@router.message(Command("mcp_login"))
async def cmd_mcp_login(message: types.Message, api_client: ApiClient):
    assert message.from_user
    login = await api_client.login_code(message.from_user.id)
    if login is None:
        await message.reply(
            "Спершу підтверди, що ти член BEST Lviv: поділись номером телефону. "
            "Після цього повтори /mcp_login.",
            reply_markup=kb,
        )
        return
    await message.reply(
        '🔌 <b>Підключи базу BEST Lviv до свого AI-чату</b>\n'
        "\n"
        '<b>1.</b> Додай конектор: <a href="https://gemini.google.com/customize/connectors">Gemini</a>'
        ' · <a href="https://claude.ai/new?modal=add-custom-connector#customize/connectors/yours">Claude</a>'
        ' · <a href="https://chatgpt.com/plugins">ChatGPT</a>\n'
        "\n"
        f"Назва: <code>BEST Lviv</code>\n"
        f"URL: <code>{settings.MCP_URL}</code>\n"
        "\n"
        f"<b>2.</b> На сторінці входу встав цей код:\n"
        f"<code>{login['code']}</code>\n"
        "\n"
        '<b>3.</b> У Gemini / ChatGPT починай з <code>@BEST Lviv</code>\n'
        "\n"
        f"<i>Код діє {login['expires_in'] // 60} хв і спрацює один раз.</i>",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


# Кнопка «Дізнатись більше» на картці людини в інфобук-боті. Теж вище за cmd_start.
@router.message(CommandStart(deep_link=True, magic=F.args.startswith(PREFIX)))
async def cmd_card(
    message: types.Message,
    command: CommandObject,
    api_client: ApiClient,
    bot: Bot,
    state: FSMContext,
):
    assert message.from_user and command.args
    key = command.args.removeprefix(PREFIX)
    if await ask_about_card(message, key, api_client, bot):
        return
    # Питання чекає на номер: його поставить on_contact.
    await state.update_data({PENDING: key})
    await message.reply(
        f"Привіт, {html.escape(message.from_user.first_name)}! Я асистент BEST Lviv "
        "і розповім про людину з картки, щойно підтвердиш, що ти член осередку.\n\n"
        "🔐 Поділись номером телефону кнопкою знизу.",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.message(Command("start"))
async def cmd_start(message: types.Message, api_client: ApiClient, bot: Bot):
    assert message.from_user
    help_body = help_text((await bot.me()).username or "")
    # /start прилітає й від уже прив'язаних: з меню, після очищення чату,
    # з посилання на бота. Їм кнопка з номером ні до чого.
    try:
        user = await api_client.me(
            message.from_user.id, message.from_user.username or ""
        )
    except httpx.HTTPError:
        user = None  # бекенд недоступний: показуємо кнопку, прив'язка сама скаже, що не так
    if user is not None:
        hello = f"З поверненням, {html.escape(user.first_name)}!"
        if user.is_new:
            # Хибно впізнати можна, якщо нік у довіднику вже належить іншому.
            hello = (
                f"Привіт, {html.escape(user.first_name)}! Знаю тебе з інфобуку, "
                "тож доступ уже відкрито. Якщо це не ти, напиши @spiowm."
            )
        await message.reply(
            f"{hello}\n\n"
            f"{help_body}\n\n"
            "Тицьни питання знизу, щоб спробувати, або пиши своє.",
            parse_mode="HTML",
            reply_markup=starter_kb,
        )
        return

    name = html.escape(message.from_user.first_name)
    await message.reply(
        f"Привіт, {name}!\n\n"
        f"{help_body}\n\n"
        "🔐 <b>Спершу</b> підтверди, що ти член BEST Lviv: поділись номером "
        "телефону кнопкою знизу.",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.message(Command("new"))
async def cmd_new(message: types.Message, api_client: ApiClient):
    assert message.from_user
    if await api_client.new_session(message.from_user.id):
        await message.reply("Нова розмова розпочата")
    else:
        await message.reply("Спершу підтверди, що ти член BEST Lviv: /start")


@router.message(Command("stickers"))
async def cmd_stickers(message: types.Message, api_client: ApiClient):
    assert message.from_user
    enabled = await api_client.toggle_stickers(message.from_user.id)
    if enabled is None:
        await message.reply("Спершу підтверди, що ти член BEST Lviv: /start")
    elif enabled:
        await message.reply("Стікери й меми знову з тобою. /stickers — вимкнути")
    else:
        await message.reply("Стікери й меми вимкнено. /stickers — увімкнути знову")
