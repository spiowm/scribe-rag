import html

import httpx
from aiogram import Bot, F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove

from src.api_client import ApiClient
from src.handlers.card import PENDING, ask_about_card

router = Router()

# Кому писати, коли доступу немає або він чужий.
OWNER = "@spiowm"

# Перше, що бачить людина після доступу. Відібрані за питаннями з проду й
# прогоном через бота від обзервера, бейбі, фула й алюмні: дають відповідь із
# бази навіть для свіжого обзервера. Досьє тримається на правилі «Розкажи все
# про X» у промпті бекенда.
STARTER_QUESTIONS = [
    "Знайди про мене все, що зможеш 🔎",
    "Просмаж мене по-бестівськи 🔥",
    "Привітай ментора з ДН від сім'ї 🎂",
    "Опиши мій BEST-досвід для CV",
]

# По одній у ряд, бо вдвох довші тексти обрізаються. Тап надсилає текст
# кнопки звичайним повідомленням, тож далі його обробляє chat.py.
starter_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=q)] for q in STARTER_QUESTIONS],
    resize_keyboard=True,
    one_time_keyboard=True,
    input_field_placeholder="Або напиши своє питання",
)


def help_text(username: str) -> str:
    """Що вміє бот: після /start, після підтвердження членства й на /help.

    HTML, бо в звичайному повідомленні rich-розмітка не потрібна. Нік береться
    з getMe, бо в стенда й проду різні боти, і стоїть окремим рядком у
    <code>: такий текст Telegram копіює одним тапом.
    """
    return (
        "🤖 <b>Я асистент BEST Lviv</b>\n"
        "Знаю про людей, івенти, процеси й документи осередку: шукаю в Notion, "
        "на дисках, до яких маєш доступ, і в архіві розсилки.\n"
        "\n"
        "💬 <b>Як питати</b>\n"
        "Розмову пам'ятаю, тож можна уточнювати.\n"
        "<i>Думання</i> — що я шукав, 📚 <i>Джерела</i> — звідки відповідь. "
        "Тапни, щоб розгорнути.\n"
        "👍 / 👎 під відповіддю допомагають мені ставати кращим.\n"
        "\n"
        "🔎 <b>В інших чатах</b>\n"
        "Набери мій нік і питання, і відповідь з'явиться просто в чаті. "
        "Нік, дужка і слово вставлять стікер: <code>)кава</code>\n"
        f"<code>@{username}</code>\n"
        "\n"
        "⌨️ <b>Команди</b>\n"
        "/new — нова розмова з чистого аркуша\n"
        "/drives — де я шукаю, вмикай і вимикай диски\n"
        "/digest — твій тиждень у BEST: листи, згадки, нове на дисках\n"
        "/stickers — вимкнути чи ввімкнути стікери й меми у відповідях\n"
        "/mcp_login — база BEST Lviv у твоєму Claude, Gemini чи ChatGPT\n"
        "/help — ця підказка"
    )


@router.message(Command("help"))
async def cmd_help(message: types.Message, bot: Bot):
    await message.reply(help_text((await bot.me()).username or ""), parse_mode="HTML")


@router.message(F.contact)
async def on_contact(
    message: types.Message, api_client: ApiClient, bot: Bot, state: FSMContext
):
    if message.from_user is None or message.contact is None:
        return
    c = message.contact
    if c.user_id != message.from_user.id:
        await message.answer("Поділись, будь ласка, своїм номером через кнопку")
        return

    try:
        user = await api_client.link(
            telegram_id=message.from_user.id,
            telegram_username=message.from_user.username or "",
            phone=c.phone_number,
        )
    except httpx.HTTPError:
        await message.answer(
            "Не вдалось перевірити зараз. Спробуй пізніше.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    if user is None:  # не член
        await message.answer(
            "Не знайшов цей номер в інфобуці BEST Lviv.\n\n"
            "Якщо ти член осередку, найпевніше в інфобуці записаний інший номер. "
            f"Напиши {OWNER}, щоб його оновити, і тоді натисни /start ще раз.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    if key := (await state.get_data()).get(PENDING):
        # Людина прийшла з картки інфобук-бота: спершу відповідь, по яку прийшла.
        await state.clear()
        await message.answer(
            f"Вітаю, {html.escape(user.first_name)}! Доступ відкрито. "
            "Що я ще вмію — /help",
            parse_mode="HTML",
            reply_markup=starter_kb,
        )
        await ask_about_card(message, key, api_client, bot)
        return

    await message.answer(
        f"Вітаю, {html.escape(user.first_name)}! Доступ відкрито.\n\n"
        f"{help_text((await bot.me()).username or '')}\n\n"
        "Тицьни питання знизу, щоб спробувати, або пиши своє.",
        parse_mode="HTML",
        reply_markup=starter_kb,
    )
