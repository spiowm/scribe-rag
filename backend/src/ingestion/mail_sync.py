"""Нові листи розсилки зі скриньки бота через Gmail API.

Скринька `assistant.bot@` підписана на групу з доставкою кожного листа, тож
лист групи приходить і туди. Розбір той самий, що для Takeout (`parse_message`),
інший лише тред: `X-GM-THRID` є тільки в експорті, а в скриньці бота тред Gmail
має свій id. Тому тред береться з уже відомого листа, на який посилаються
`References`/`In-Reply-To`, і лише для нового треду — з id треду Gmail.
"""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesHeaderParser

from src.config import settings
from src.db import async_session_maker
from src.ingestion.mail import drop_garbled, index_letters, parse_message
from src.models.setting import Setting
from src.repository import mail as mail_rows

logger = logging.getLogger(__name__)

KEY = "mail_sync"
# Запас назад від найновішого листа в архіві: лист доходить із запізненням або
# з датою відправника в минулому. Повтори перезаписуються за `Message-ID`.
OVERLAP = timedelta(days=3)
# Архів порожній: скільки брати зі скриньки.
FIRST_RUN = timedelta(days=30)
# Глибина пошуку листів, яких ще немає в колекції: лист, збережений перед збоєм
# ембедингу чи Qdrant, наступні запуски мають підібрати.
INDEX_BACK = timedelta(days=90)
# Після старту застосунку: не разом з іншими задачами старту.
START_DELAY = 60
MESSAGE_ID = re.compile(r"<([^<>\s]+)>")
# Найдовша пауза між листами групи з 2023 року — 7 днів (заміряно 12.12.2026).
# Довша тиша скоріше означає, що скринька бота перестала отримувати листи.
QUIET = timedelta(days=10)


def group_address() -> str:
    return f"{settings.MAIL_GROUP}.googlegroups.com".lower()


def query(since: datetime) -> str:
    """Пошук Gmail: листи групи, отримані після `since`."""
    return f"list:{group_address()} after:{int(since.timestamp())}"


def header_facts(raw: bytes) -> tuple[bool, list[str]]:
    """Чи лист із групи (`List-Id`) і на які листи він відповідає, від кореня."""
    head = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    from_group = group_address() in str(head.get("List-Id", "")).lower()
    refs = f"{head.get('References', '')} {head.get('In-Reply-To', '')}"
    return from_group, list(dict.fromkeys(MESSAGE_ID.findall(refs)))


def assign_threads(items: list[tuple[dict, list[str], str]], known: dict) -> None:
    """Тред кожного листа. `items` — (рядок, посилання, тред Gmail) від найдавніших,
    `known` — тред листів, що вже є в архіві (і сам лист, і ті, на які він
    посилається). Лист, що вже є в архіві, свого треду не міняє: інакше
    перекриття з Takeout розділило б тред на два."""
    by_gmail: dict[str, str] = {}
    for row, refs, gmail_thread in items:
        thread = (
            known.get(row["message_id"])
            or next((known[ref] for ref in refs if ref in known), None)
            or by_gmail.get(gmail_thread)
            # десятковий запис, як `X-GM-THRID` в експорті
            or str(int(gmail_thread, 16))
        )
        row["thread_id"] = thread
        known[row["message_id"]] = thread
        by_gmail.setdefault(gmail_thread, thread)


async def sync(gmail, repo, now: datetime) -> dict:
    """Листи групи зі скриньки з останнього відомого в архіві: у Postgres, нові
    перші листи тредів — у колекцію `mail`."""
    async with async_session_maker() as db:
        newest = await mail_rows.newest_date(db)
    since = (newest or now - FIRST_RUN) - OVERLAP
    ids = await gmail.list_ids(query(since))
    stats = {"listed": len(ids), "stored": 0, "garbled": 0, "broken": 0, "foreign": 0}
    items = []
    for gmail_id in ids:
        raw, gmail_thread = await gmail.get_raw(gmail_id)
        try:
            from_group, refs = header_facts(raw)
            row = parse_message(raw) if from_group else None
        except Exception:  # noqa: BLE001 — один зламаний лист не спиняє решту
            stats["broken"] += 1
            continue
        if not from_group:
            stats["foreign"] += 1
            continue
        if row is None:
            stats["broken"] += 1
            continue
        if drop_garbled(row):
            stats["garbled"] += 1
        items.append((row, refs, gmail_thread))
    items.sort(key=lambda item: item[0]["date"])
    async with async_session_maker() as db:
        wanted = {row["message_id"] for row, _, _ in items}
        wanted |= {ref for _, refs, _ in items for ref in refs}
        assign_threads(items, await mail_rows.threads_of(db, wanted))
        stats["stored"] = await mail_rows.upsert_messages(
            db, [row for row, _, _ in items]
        )
    indexed = await index_letters(repo, since - INDEX_BACK, None)
    stats["indexed"] = indexed["letters"]
    return stats


async def get_state(db) -> dict:
    """Для адмінки: чи синк увімкнено, останній запуск і найновіший лист архіву."""
    row = await db.get(Setting, KEY)
    newest = await mail_rows.newest_date(db)
    return {
        **(row.value if row else {}),
        "enabled": bool(settings.GMAIL_TOKEN_JSON) and settings.MAIL_SYNC_MINUTES > 0,
        "minutes": settings.MAIL_SYNC_MINUTES,
        "newest": newest.isoformat() if newest else None,
    }


def problems(state: dict, now: datetime) -> dict[str, str]:
    """Тихі збої синку для зведення адміна: помилка запуску або довга тиша."""
    if not state["enabled"]:
        return {}
    error = (state.get("last_result") or {}).get("error")
    if error:
        return {"Синк розсилки": error}
    newest = state.get("newest")
    if newest and now - datetime.fromisoformat(newest) > QUIET:
        day = datetime.fromisoformat(newest)
        return {
            "Синк розсилки": f"найновіший лист від {day:%d.%m}: "
            "скринька бота ще отримує листи групи?"
        }
    return {}


async def run(app) -> dict:
    started = datetime.now(UTC)
    try:
        result = await sync(app.state.gmail, app.state.mail, started)
    except Exception as exc:
        logger.exception("mail sync: не вдався")
        result = {"error": repr(exc)[:300]}
    async with async_session_maker() as db:
        state = {
            "last_started": started.isoformat(),
            "last_finished": datetime.now(UTC).isoformat(),
            "last_result": result,
        }
        await db.merge(Setting(key=KEY, value=state))
        await db.commit()
    logger.info("mail sync: %s", result)
    return result


async def loop(app) -> None:
    await asyncio.sleep(START_DELAY)
    while True:
        try:
            await run(app)
        except Exception:
            logger.exception("mail sync: стан не збережено")
        await asyncio.sleep(settings.MAIL_SYNC_MINUTES * 60)
