import html
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router, types
from aiogram.filters import Command, CommandObject

from src.api_client import ApiClient
from src.config import settings
from src.handlers.rating import MARKS

logger = logging.getLogger(__name__)

router = Router()

KYIV = ZoneInfo("Europe/Kyiv")
AUTOSYNC_USAGE = "/autosync 24 — синк кожні 24 год, /autosync off — вимкнути."
SOURCES = {"notion": "Notion", "gdrive": "Drive"}

# Вікна квоти agy, як їх називає `/usage`.
WINDOWS = {"5h": "5 год", "weekly": "тиждень"}

# Скільки символів питання й відповіді лізе в рядок зведення.
QUESTION_HEAD, ANSWER_HEAD = 70, 90
# Ліміт Телеграма. Він рахує символи без тегів, тож тут виходить із запасом.
MESSAGE_MAX = 4096
# Скільки людей із застарілим ніком показати.
STALE_NICKS = 15
# Скільки символів журналу викликів і одного аргумента в ньому.
CALLS_HEAD, ARG_HEAD = 160, 40
# Значок і головний аргумент інструмента. Аргумент — за назвою, а не першим:
# JSONB зберігає ключі за довжиною, і в get_document першим стає `part`.
TOOLS = {
    "search_knowledge_base": ("🔎", "query"),
    "search_mail": ("📨", "query"),
    "find_person": ("👤", "name"),
    "find_by_position": ("🏷", "position"),
    "get_document": ("📄", "source_id"),
    "query_members": ("📊", None),
}


def split_html(text: str) -> list[str]:
    """Ділить текст на повідомлення між рядками: теги відкриваються й
    закриваються в межах рядка, тож розмітка лишається цілою."""
    parts = [""]
    for line in text.split("\n"):
        if parts[-1] and len(parts[-1]) + len(line) + 1 > MESSAGE_MAX:
            parts.append(line)
        else:
            parts[-1] += f"\n{line}" if parts[-1] else line
    return parts


async def alert(
    bot: Bot, user: types.User | None, reason: str, question: str
) -> None:
    """Каже власнику, що комусь не відповіли.

    Запасного API немає, тож людина бачить лише «спробуй пізніше», а скаржаться
    на це рідко.
    """
    if settings.ADMIN_TELEGRAM_ID is None:
        return
    who = (
        f"@{user.username}"
        if user and user.username
        else f"id {user.id if user else '?'}"
    )
    text = (
        "⚠️ <b>Бот не відповів</b>\n\n"
        f"Кому: {html.escape(who)}\n"
        f"Питання: {html.escape(question[:200])}\n"
        f"Причина: {html.escape(reason[:300])}"
    )
    try:
        await bot.send_message(settings.ADMIN_TELEGRAM_ID, text, parse_mode="HTML")
    except Exception:
        # Сповіщення про збій не має ставати ще одним збоєм.
        logger.warning("сповіщення власнику не дійшло", exc_info=True)


def render_run(run: dict | None) -> str:
    """Журнал прогону одним рядком: що кликала модель і скільки це коштувало.

    Повний журнал (аргументи, source_id) — у `messages.run`, тут лише щоб
    побачити, чи шукала модель узагалі й чим.
    """
    if not run:
        return ""
    calls = []
    for call in run.get("calls") or []:
        args = call.get("args") or {}
        icon, key = TOOLS.get(call.get("tool"), ("⚙", None))
        # Без головного аргумента — усі: перелік листів без query показує період.
        value = (args.get(key) if key else None) or " ".join(map(str, args.values()))
        mark = "↻" if "repeat_of" in call else ("⚠" if "error" in call else "")
        calls.append(f"{icon}{mark} {str(value or '')[:ARG_HEAD]}".strip())
    line = " · ".join(calls).replace("\n", " ") or "без інструментів"
    if len(line) > CALLS_HEAD:
        line = line[:CALLS_HEAD] + "…"
    tail = f"{run.get('steps', 0)} кр., {run.get('seconds', 0):.0f} с"
    if run.get("fallback"):
        tail += ", fallback"
    return f"\n<code>{html.escape(line)}</code> — {tail}"


def _nick(nick: str) -> str:
    return f"@{html.escape(nick)}" if nick else "без ніка"


def render_quota(quota: dict) -> list[str]:
    """Залишок підписки agy. Квота спільна з іншими запусками того ж акаунта."""
    if "error" in quota:
        return [f"🔋 Ліміт agy: ✗ {html.escape(quota['error'])}"]
    lines = ["🔋 <b>Ліміт agy, залишок</b>"]
    for group in quota["groups"]:
        parts = []
        for window in group["windows"]:
            left, reset = window["left"], window.get("reset")
            part = WINDOWS.get(window["window"], str(window["window"]))
            part += f" {left:.0%}" if left is not None else " ?"
            # Час оновлення потрібен, лише коли щось уже витрачено.
            if reset and left is not None and left < 1:
                part += f" (оновиться {_when(reset)})"
            parts.append(part)
        lines.append(f"{html.escape(group['name'])}: {html.escape(' · '.join(parts))}")
    return lines


def render(data: dict) -> str:
    """Малює зведення. Бекенд віддає лише цифри, вигляд — тут."""
    median = data.get("median_secs")
    lines = [
        f"📊 <b>Зведення за {data['days']} дн.</b>",
        "",
        f"Людей: {data['users']} · питали {data['users_active']}",
        (
            f"Питань: {data['questions_window']}"
            f" (сьогодні {data['questions_today']}, усього {data['questions']})"
        ),
        f"Медіана відповіді: {median:.0f} с" if median else "Медіана відповіді: —",
        f"Оцінки: 👍 {data['likes']} · 👎 {data['dislikes']}",
        (
            f"Інлайн: питань {data.get('inline_questions', 0)}"
            f" (з дисками {data.get('inline_full', 0)})"
            f" від {data.get('inline_askers', 0)} людей"
            f" · стікерів {data.get('sticker_choices', 0)}"
        ),
        (
            f"Start: людей {data.get('starters', 0)}"
            f" (без номера {data.get('unlinked', 0)})"
            f" · переходів з карток {data.get('card_taps', 0)}"
        ),
    ]
    for key, text in (data.get("problems") or {}).items():
        lines.insert(1, f"⚠️ <b>{html.escape(key)}</b>: {html.escape(text)}")
    if quota := data.get("agy_quota"):
        lines += ["", *render_quota(quota)]
    if data.get("top_chosen"):
        lines += ["", "<b>Стікери: що шукали й надіслали</b>"]
    for row in data.get("top_chosen") or []:
        query = html.escape(row["query"][:QUESTION_HEAD] or "без тексту")
        rank = row.get("median_rank")
        place = f", місце ~{rank:.0f}" if rank is not None else ""
        lines.append(f"🖼 {query} — {row['times']}{place}")
    stale = data.get("stale_nicks") or []
    if stale:
        lines += ["", "<b>Нік в інфобуці застарів</b>"]
        lines += [
            f"{html.escape(row['name'])}: {_nick(row['infobook'])} → {_nick(row['telegram'])}"
            for row in stale[:STALE_NICKS]
        ]
        if len(stale) > STALE_NICKS:
            lines.append(f"…і ще {len(stale) - STALE_NICKS}")
    if data["rated"]:
        lines += ["", "<b>Останні оцінки</b>"]
    for row in data["rated"]:
        mark = MARKS.get(row["rating"], "•")
        question = html.escape(
            (row["question"] or "—").replace("\n", " ")[:QUESTION_HEAD]
        )
        body = row["answer"].replace("\n", " ")
        cut = "…" if len(body) > ANSWER_HEAD else ""
        answer = html.escape(body[:ANSWER_HEAD])
        lines.append(
            f"{mark} <b>{question}</b>\n<i>{answer}{cut}</i>"
            + render_run(row.get("run"))
        )
    return "\n".join(lines)


@router.message(Command("admin"), F.from_user.id == settings.ADMIN_TELEGRAM_ID)
async def cmd_admin(message: types.Message, api_client: ApiClient):
    assert message.from_user
    data = await api_client.stats(message.from_user.id)
    if data is None:
        await message.reply("Бекенд не визнав мене адміном — звір ADMIN_TELEGRAM_ID")
        return
    for part in split_html(render(data)):
        await message.reply(part, parse_mode="HTML")


def _when(iso: str) -> str:
    return f"{datetime.fromisoformat(iso).astimezone(KYIV):%d.%m %H:%M}"


def render_mail(mail: dict) -> str:
    """Синк розсилки одним рядком: найновіший лист видно навіть без помилок."""
    newest = mail.get("newest")
    tail = f"; найновіший лист {_when(newest)}" if newest else ""
    if not mail.get("enabled"):
        return f"📬 Синк розсилки вимкнено{tail}."
    result, finished = mail.get("last_result") or {}, mail.get("last_finished")
    if not finished:
        return f"📬 Розсилка кожні {mail.get('minutes')} хв, перший синк ще не завершився{tail}."
    if "error" in result:
        return f"📬 ✗ Розсилка, {_when(finished)}: {html.escape(result['error'])}"
    line = (
        f"📬 ✓ Розсилка кожні {mail.get('minutes')} хв, останній синк {_when(finished)}: "
        f"листів у вікні {result.get('listed', 0)}, нових тредів {result.get('indexed', 0)}"
    )
    skipped = sum(result.get(key, 0) for key in ("foreign", "broken"))
    if skipped:
        line += f", пропущено {skipped}"
    return line + tail


def render_autosync(state: dict) -> str:
    hours = state.get("hours") or 0
    last = state.get("last_started")
    if not hours:
        lines = ["🔄 Автосинк вимкнено."]
    elif last:
        next_run = datetime.fromisoformat(last) + timedelta(hours=hours)
        lines = [
            f"🔄 Автосинк кожні {hours} год, наступний ≈ {_when(next_run.isoformat())}."
        ]
    else:
        lines = [f"🔄 Автосинк кожні {hours} год, перший — за кілька хвилин."]

    result, finished = state.get("last_result"), state.get("last_finished")
    if last and (not finished or finished < last):
        lines.append(f"Синк від {_when(last)} ще триває.")
    if result and finished:
        lines.append(f"\nОстанній синк, завершено {_when(finished)}:")
        for key, name in SOURCES.items():
            r = result.get(key) or {}
            if "error" in r:
                lines.append(f"✗ {name}: {html.escape(r['error'])}")
                continue
            line = (
                f"✓ {name}: змінено {r.get('changed', 0)}, "
                f"прибрано {r.get('removed', 0)}, збоїв {r.get('failed', 0)}"
            )
            if r.get("ocr_failed"):
                line += f", OCR не вдався {r['ocr_failed']}"
            lines.append(line)
        drives = result.get("drives") or {}
        if "error" in drives:
            lines.append(f"✗ Права дисків: {html.escape(drives['error'])}")
        else:
            lines.append("✓ Права дисків оновлено")
    if state.get("mail"):
        lines.append("\n" + render_mail(state["mail"]))
    lines.append(f"\n<i>{AUTOSYNC_USAGE}</i>")
    return "\n".join(lines)


@router.message(Command("autosync"), F.from_user.id == settings.ADMIN_TELEGRAM_ID)
async def cmd_autosync(
    message: types.Message, command: CommandObject, api_client: ApiClient
):
    assert message.from_user
    arg = (command.args or "").strip().lower()
    if not arg:
        data = await api_client.admin_call("autosync", message.from_user.id)
    elif arg in ("off", "0") or arg.isdigit():
        hours = 0 if arg == "off" else int(arg)
        data = await api_client.admin_call(
            "autosync/set", message.from_user.id, hours=hours
        )
    else:
        await message.reply(f"Не зрозумів. {AUTOSYNC_USAGE}")
        return
    if "error" in data:
        await message.reply(f"Бекенд відмовив: {data['error']}")
        return
    await message.reply(render_autosync(data), parse_mode="HTML")


@router.message(
    Command("stickers_reload"), F.from_user.id == settings.ADMIN_TELEGRAM_ID
)
async def cmd_stickers_reload(message: types.Message, api_client: ApiClient):
    assert message.from_user
    data = await api_client.admin_call("stickers/reload", message.from_user.id)
    if "error" in data:
        await message.reply(
            f"Каталог стікерів не перечитано, лишається те, що було: {data['error']}"
        )
        return
    await message.reply(
        f"Каталог стікерів перечитано: було {data['before']}, стало {data['after']}."
    )
