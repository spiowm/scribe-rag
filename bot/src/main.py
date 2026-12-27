import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
)

from src.api_client import ApiClient
from src.config import settings
from src.handlers import (
    access,
    admin,
    chat,
    commands,
    digest,
    drives,
    errors,
    inline_ask,
    inline_choice,
    onboarding,
    rating,
    stickers,
)
from src.private_only import PrivateOnly
from src.sender import Sender

logging.basicConfig(level=logging.INFO)

bot = Bot(
    token=settings.BOT_TOKEN,
    # Питання могли видалити, поки бот думав: відповідь іде без цитати.
    default=DefaultBotProperties(allow_sending_without_reply=True),
)
dp = Dispatcher()
# У групах і каналах доступний лише інлайн.
dp.update.outer_middleware(PrivateOnly())
dp.update.outer_middleware(Sender())

dp.include_router(errors.router)
dp.include_router(commands.router)
dp.include_router(onboarding.router)
dp.include_router(rating.router)
dp.include_router(admin.router)
dp.include_router(access.router)
dp.include_router(drives.router)
dp.include_router(digest.router)
# inline_ask перед inline_choice: той записує решту виборів, тобто стікери.
dp.include_router(inline_ask.router)
dp.include_router(stickers.router)
dp.include_router(inline_choice.router)
# chat.router останній: він бере будь-який текст, зокрема команди.
dp.include_router(chat.router)


# Ліміти Телеграма: 512 і 120 символів.
DESCRIPTION = (
    "Асистент BEST Lviv. Відповідає на питання про людей, івенти, процеси й "
    "документи осередку і дає посилання на джерела.\n\n"
    "Для членів BEST Lviv: натисни Start. Якщо не впізнаю тебе сам, попрошу номер "
    "телефону."
)
SHORT_DESCRIPTION = (
    "Асистент BEST Lviv: відповіді з бази знань осередку з посиланнями на джерела."
)


async def on_startup(dispatcher: Dispatcher, bot: Bot) -> None:
    dispatcher["api_client"] = ApiClient(base_url=settings.BACKEND_URL)
    # Меню команд живе на боці Телеграма, тому ставиться при старті.
    menu = [
        BotCommand(command="start", description="Старт"),
        BotCommand(command="new", description="Нова розмова"),
        BotCommand(command="drives", description="Де шукати"),
        BotCommand(command="digest", description="Мій тиждень у BEST"),
        BotCommand(command="stickers", description="Стікери у відповідях: вимк/увімк"),
        BotCommand(command="mcp_login", description="Код входу для MCP"),
        BotCommand(command="help", description="Що я вмію"),
    ]
    await bot.set_my_commands(menu, scope=BotCommandScopeAllPrivateChats())
    # Опис видно в порожньому чаті до Start, короткий — у профілі бота.
    await bot.set_my_description(DESCRIPTION)
    await bot.set_my_short_description(SHORT_DESCRIPTION)
    if settings.ADMIN_TELEGRAM_ID:
        # Окремою областю, а не в загальному меню: /admin не має світитись усім.
        await bot.set_my_commands(
            [
                *menu,
                BotCommand(command="admin", description="Зведення"),
                BotCommand(command="access", description="Доступи до дисків"),
                BotCommand(command="autosync", description="Автосинк"),
                BotCommand(command="stickers_reload", description="Перечитати стікери"),
            ],
            scope=BotCommandScopeChat(chat_id=settings.ADMIN_TELEGRAM_ID),
        )
    dispatcher["digest_task"] = asyncio.create_task(
        digest.loop(bot, dispatcher["api_client"])
    )


async def on_shutdown(dispatcher: Dispatcher) -> None:
    dispatcher["digest_task"].cancel()
    await asyncio.gather(chat.stop(), inline_ask.stop())
    await dispatcher["api_client"].close()


dp.startup.register(on_startup)
dp.shutdown.register(on_shutdown)


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
