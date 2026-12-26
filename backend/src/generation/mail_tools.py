"""Інструменти архіву розсилки."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from google.genai import types
from sqlalchemy.ext.asyncio import AsyncSession

from src.dates import local_time, period_edge
from src.db import async_session_maker
from src.generation.tool_spec import Limits, name_list
from src.ingestion.mail import SOURCE_PREFIX, author, message_url, thread_text
from src.models.mail import MailMessage
from src.repository import mail as mail_rows
from src.vectorstore.mail import Letter, MailRepository

logger = logging.getLogger(__name__)

SEARCH_MAIL_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="search_mail",
            description=(
                "Шукає в архіві розсилки best-lviv@googlegroups.com з 2005 року — "
                "листах, які розсилали всьому осередку: оголошення й запрошення на "
                "івенти, набори на посади, звіти, результати виборів, привітання, "
                "обговорення.\n"
                "Тут історія: хто, коли й що організовував, як щось робили в "
                "певному році, що оголошували. Чинні правила й процеси спершу "
                "шукай у search_knowledge_base: розсилка доповнює базу, а не "
                "замінює. Не знайшлось у базі про минулу подію, людину чи "
                "традицію — пошукай тут.\n"
                "Лист — стан на свою дату: дедлайни, плани й склади з нього могли "
                "давно змінитись, тож завжди кажи, якого він року.\n"
                "Шукаються лише перші листи тредів. `replies` — скільки в треді "
                "відповідей; увесь тред з ними — get_document з `source_id` листа.\n"
                "Без query і terms — перелік листів за період від найновіших "
                "і `total`, скільки їх у періоді всього: так відповідають «що було "
                "в розсилці в березні 2025».\n"
                f"За раз — до {Limits().mail} листів; наступні тієї самої видачі — той самий "
                "виклик з `page` на 1 більше. З terms `total` — скільки всього "
                "листів із цими назвами: потрібні всі — гортай, доки не "
                "переглянеш стільки. Пошук лише за query гортай, поки листи ще "
                "про те, що шукаєш: далі вони тільки менш схожі.\n"
                "Вкладень (doc, pdf) у базі немає, лише назви в `attachments`: "
                "кажи, що файл є, і давай посилання на лист. `url` — лист у Google "
                "Groups, на нього й посилайся."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Самодостатній пошуковий запит українською. Не задавай, "
                            "щоб отримати перелік листів за період."
                        ),
                    ),
                    "terms": types.Schema(
                        type=types.Type.ARRAY,
                        items=types.Schema(type=types.Type.STRING),
                        description=(
                            "Власні назви, які мусять бути в листі дослівно: "
                            "прізвище, назва івенту чи формування. Як у "
                            "search_knowledge_base: 1-2 назви в називному відмінку, "
                            "звичайні слова — ні."
                        ),
                    ),
                    "date_from": types.Schema(
                        type=types.Type.STRING,
                        description="Листи не раніше: `2019`, `2019-09` чи `2019-09-15`.",
                    ),
                    "date_to": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Листи не пізніше, у тому ж форматі: `2019` — до кінця "
                            "2019 року включно."
                        ),
                    ),
                    "page": types.Schema(
                        type=types.Type.INTEGER,
                        description="Сторінка видачі, від 1: 2 — наступні листи.",
                    ),
                },
            ),
        )
    ]
)

# Скільки символів листа показувати в переліку без запиту.
MAIL_PREVIEW = 500

# Межа гортання: рідкісна назва — до 200 листів, а в році до 1,2 тис. тредів
# (2014), тож замість 30-ї сторінки краще звузити період.
MAIL_PAGES = 30


def _found_letter(letter: Letter, replies: dict[str, int]) -> dict:
    p = letter.payload
    item = {
        "source_id": p["source_id"],
        "title": p["title"],
        "url": p["url"],
        "date": local_time(datetime.fromtimestamp(p["ts"], UTC)),
        "author": author(p["author"], p["email"]),
        "replies": replies.get(p["thread_id"], 0),
    }
    if p.get("attachments"):
        item["attachments"] = p["attachments"]
    item["text"] = letter.text
    return item


def _listed_letter(row: MailMessage, replies: int) -> dict:
    text = row.text.strip()
    if len(text) > MAIL_PREVIEW:
        text = text[:MAIL_PREVIEW].rstrip() + "…"
    item = {
        "source_id": f"{SOURCE_PREFIX}{row.thread_id}",
        "title": row.subject or "(без теми)",
        "url": message_url(row.message_id),
        "date": local_time(row.date),
        "author": author(row.from_name, row.from_email),
        "replies": replies,
    }
    if row.attachments:
        item["attachments"] = ", ".join(row.attachments)
    item["text"] = text
    return item


async def run_search_mail(
    mail: MailRepository, args: dict, limit: int, max_chunks: int
) -> dict:
    """Листи розсилки: пошук за запитом у Qdrant або перелік за період з Postgres."""
    query = str(args.get("query") or "").strip()
    terms = name_list(args.get("terms"))
    try:
        since = period_edge(args.get("date_from"), end=False)
        until = period_edge(args.get("date_to"), end=True)
    except ValueError as exc:
        return {"error": str(exc)}
    if since and until and since >= until:
        return {"error": "date_from пізніше за date_to"}
    try:
        page = int(args.get("page", 1))
    except (TypeError, ValueError):
        return {"error": "page — ціле число від 1"}
    if page < 1:
        return {"error": "page — ціле число від 1"}
    if page > MAIL_PAGES:
        return {"error": f"page до {MAIL_PAGES}: звузь період чи пошук"}
    try:
        if query or terms:
            skip = (page - 1) * min(limit, max_chunks)
            letters = await mail.search(
                query or " ".join(terms), terms, since, until, limit, max_chunks, skip
            )
            total = await mail.term_total(terms, since, until) if terms else None
            async with async_session_maker() as db:
                replies = await mail_rows.reply_counts(
                    db, {letter.payload["thread_id"] for letter in letters}
                )
            logger.info(
                "tool search_mail: %r terms=%r page=%d -> %d листів, з назвами %s",
                query,
                terms,
                page,
                len(letters),
                total,
            )
            results = [_found_letter(x, replies) for x in letters]
            found = {"page": page, "results": results}
            return found if total is None else {"total": total, **found}
        async with async_session_maker() as db:
            rows, total = await mail_rows.latest(
                db, since, until, limit, (page - 1) * limit
            )
        logger.info("tool search_mail: перелік %r -> %d з %d", args, len(rows), total)
        return {
            "total": total,
            "page": page,
            "results": [_listed_letter(row, n) for row, n in rows],
        }
    except Exception:
        logger.exception("tool search_mail failed: %r", args)
        return {"error": "архів розсилки тимчасово недоступний"}


def mail_label(args: dict) -> str:
    """«Запит (2019 — …)», «листи 2025-03 — 2025-03» чи «найновіші листи»,
    з «, с. 2» для наступних сторінок."""
    what = args.get("query") or ", ".join(name_list(args.get("terms")))
    since, until = args.get("date_from"), args.get("date_to")
    when = f"{since or '…'} — {until or '…'}" if since or until else ""
    if what:
        label = f"{what} ({when})" if when else what
    else:
        label = f"листи {when}" if when else "найновіші листи"
    page = args.get("page")
    return f"{label}, с. {page}" if page and str(page) != "1" else label


@dataclass(frozen=True)
class MailThread:
    """Тред розсилки в тій самій формі, що й документ, для `get_document`."""

    title: str
    url: str
    last_edited: str
    text: str
    path: str = ""


async def mail_thread(db: AsyncSession, thread_id: str) -> MailThread | None:
    messages = await mail_rows.thread(db, thread_id)
    if not messages:
        return None
    first = messages[0]
    return MailThread(
        title=first.subject or "(без теми)",
        url=message_url(first.message_id),
        last_edited=messages[-1].date.isoformat(),
        text=thread_text(messages),
    )
