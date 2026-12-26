"""Інструменти бази знань: пошук і читання документа."""

import logging
import re
from datetime import datetime
from typing import Any

from google.genai import types

from src.dates import local_time, period_edge
from src.db import async_session_maker
from src.generation.mail_tools import mail_thread
from src.generation.tool_spec import Limits, name_list
from src.ingestion.mail import SOURCE_PREFIX
from src.repository import documents
from src.vectorstore.qdrant import QdrantRepository

logger = logging.getLogger(__name__)

SEARCH_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="search_knowledge_base",
            description=(
                "Шукає у базі знань BEST Lviv. Два джерела в одному індексі:\n"
                "• **Notion** — сторінки про процеси, івенти, ролі, історію та традиції "
                "осередку, хендбуки по відділах, «як робити X» від попередників.\n"
                "• **Google Drive** — офіційні документи й архіви: статут, внутрішні "
                "правила, Code of Conduct, КСПЗ, LTSP, річні плани (AAP) і звіти "
                "(AAR, SAAR), мінетси зборів і виборів, мотиваційні листи та екшн-плани "
                "конкретних людей, міжнародні пропоузали, матеріали тренінгів (BKT, SIT).\n"
                "Тобто в базі є і «як у нас прийнято», і «що записано в документі», "
                "і «що саме вирішили на тих зборах». Архів розсилки — окремо, "
                "у search_mail.\n"
                "Про конкретну людину тут лежить те, чого немає в картці: що вона "
                "робила, говорила, за що її памʼятають. Саму картку — статус, родину, "
                "посади — бери з find_person, а на розгорнуте питання про людину клич "
                "обидва інструменти одним кроком.\n"
                "Викликай не лише тоді, коли потрібні факти, а й коли готуєш ідеї, "
                "план, аналіз чи пораду: щоб спиратись на те, як усе влаштовано саме "
                "в BEST, а не на загальні уявлення. Для ідей шукай схожі івенти й "
                "наявні напрацювання, для аналізу — як цей процес описаний у нас.\n"
                "Питають, що змінилось чи зʼявилось у документах за період, — "
                "задай `changed_after`.\n"
                "У кожного фрагмента є `url`: на ці сторінки й посилайся у відповіді."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Самодостатній пошуковий запит українською. Потрібен "
                            "завжди, крім переліку змін за `changed_after`."
                        ),
                    ),
                    "terms": types.Schema(
                        type=types.Type.ARRAY,
                        items=types.Schema(type=types.Type.STRING),
                        description=(
                            "Власні назви з питання, які мусять бути у фрагменті "
                            "дослівно: назви формувань і команд, івенти з номером, "
                            "хвилі набору, прізвища, прізвиська, назви документів. "
                            "Наприклад: SoDeep, ІЯК’17, осінь’14, Зразкевич, бірко, "
                            "BEST::HACKath0n.\n"
                            "Навіщо: пошук по змісту такі слова знаходить погано — "
                            "вони нічого не означають, а лише вказують на щось "
                            "конкретне. Якщо в питанні є така назва і ти не передаш "
                            "її тут, фрагмент про неї може не знайтись зовсім.\n"
                            "Передавай 1-2 назви в тій формі, у якій їх пишуть "
                            "у документах (називний відмінок, без відмінювання). "
                            "Звичайні слова сюди НЕ передавай — ні «традиція», "
                            "ні «виключення», ні «осередок», ні «фінанси»: "
                            "для них достатньо query."
                        ),
                    ),
                    "changed_after": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Лише документи, які додали чи правили не раніше цієї "
                            "дати: `2026-12-16` або `2026-12`. Задавай, тільки коли "
                            "питають про самі свіжі зміни в документах за період: "
                            "«що змінилось у базі за тиждень», «які файли оновили "
                            "цього місяця», «нові мінетси за останні дні».\n"
                            "Без query — перелік усіх таких документів від "
                            "найновіших (назва, шлях, дата, без тексту) і `total`; "
                            "з query — пошук лише серед них.\n"
                            "Це дата останньої правки файла, а НЕ події і не "
                            "чинності: старий протокол могли підправити вчора, а "
                            "чинні правила — не міняти роками. Тому для «коли "
                            "наступні збори», «які зараз правила», «хто в останньому "
                            "борді», «що було на осінньому івенті» не передавай: "
                            "фільтр сховає потрібний документ. Що саме змінилось у "
                            "тексті, з цього не видно."
                        ),
                    ),
                },
            ),
        )
    ]
)

GET_DOCUMENT_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="get_document",
            description=(
                "Читає документ бази знань ЦІЛКОМ, а не фрагментами.\n"
                "Навіщо: пошук віддає лише найближчі фрагменти з усієї бази, а один "
                "документ може мати 127 чанків. Тому на питання «дай усі X з "
                "цього документа» пошук фізично не може відповісти повно: "
                "у протоколі SAAR 17 голосувань, і один запит приносить 3 з них. "
                "Ти цього не бачиш — відповідь виглядає повною.\n"
                "Коли викликати:\n"
                "• потрібно ВСЕ з одного документа — усі голосування, весь склад, "
                "уся процедура, усі пункти статуту;\n"
                "• фрагменти схожі на уривки: обривається перелік, є голоси без "
                "імен, є пункт 3 без пунктів 1 і 2;\n"
                "• користувач каже, що відповідь неповна — не переформульовуй "
                "пошук по колу, бери документ.\n"
                "• фрагмент — опис таблиці («Таблиця. Повний вміст — "
                "get_document»): у пошуку лише шапка й два рядки, решта рядків — "
                "тільки в документі.\n"
                "• лист розсилки (`source_id` з search_mail): віддає весь тред — "
                "перший лист і відповіді з автором і датою.\n"
                "Не викликай, якщо на питання вже відповіли фрагменти: "
                "документ коштує більше контексту.\n"
                "Спершу зроби пошук, візьми `source_id` з його результату — "
                "вгадувати або складати його не можна."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "source_id": types.Schema(
                        type=types.Type.STRING,
                        description="`source_id` з результату пошуку, дослівно",
                    ),
                    "part": types.Schema(
                        type=types.Type.INTEGER,
                        description=(
                            "Частина великого документа, з 1. У відповіді є "
                            "`parts_total`: якщо їх більше однієї, а потрібного "
                            "ще немає — бери наступну. Частини йдуть у порядку "
                            "документа, тож заголовок розділу стоїть перед своїм "
                            "вмістом: так видно, чия це звітність."
                        ),
                    ),
                },
                required=["source_id"],
            ),
        )
    ]
)

# Notion віддає посилання з тексту сторінки відносними: `/p/<id>?pvs=25#<блок>`
# або `/<id>#<блок>`. Відкривається лише `app.notion.com/p/<id>`: так виглядають
# `documents.url` і посилання, що їх Notion сам пише абсолютними, а
# `app.notion.com/<id>` без `/p/` дає 404.
_NOTION_RELATIVE_LINK = re.compile(r"\]\(/(?:p/)?([0-9a-f]{32})([?#][^)\s]*)?\)")


def absolute_notion_links(text: str) -> str:
    """Робить відносні посилання Notion у markdown абсолютними."""
    return _NOTION_RELATIVE_LINK.sub(
        lambda m: f"](https://app.notion.com/p/{m[1]}{m[2] or ''})", text
    )


def _edited(value: str) -> str:
    """Час правки за Києвом: у джерел він в UTC, і пізній вечір став би
    попереднім днем."""
    return local_time(datetime.fromisoformat(value))


async def run_changed_documents(since: datetime, limit: int, scopes: list[str]) -> dict:
    """Перелік документів, змінених не раніше `since`, — без тексту: початок
    документа не показує, що в ньому змінилось."""
    try:
        async with async_session_maker() as db:
            rows, total = await documents.changed(db, since, scopes, limit)
    except Exception:
        logger.exception("tool search: перелік змін з %s не вдався", since)
        return {"error": "сховище документів тимчасово недоступне"}
    logger.info("tool search: зміни з %s -> %d з %d", since, len(rows), total)
    results = []
    for row in rows:
        item = {
            "source_id": row.source_id,
            "title": row.title,
            "url": row.url,
            "last_edited": _edited(row.last_edited),
        }
        if row.path:
            item["path"] = row.path
        results.append(item)
    return {"total": total, "results": results}


async def run_search(
    qdrant: QdrantRepository,
    args: dict,
    limits: Limits,
    scopes: list[str],
) -> dict:
    """Виконує пошук і готує результат для моделі; з `changed_after` і без
    запиту — перелік змінених документів."""
    terms = name_list(args.get("terms"))
    query = str(args.get("query") or "").strip() or " ".join(terms)
    try:
        since = period_edge(args.get("changed_after"), end=False)
    except ValueError as exc:
        return {"error": str(exc)}
    if not query:
        if since is None:
            return {"error": "потрібен query або changed_after"}
        return await run_changed_documents(since, limits.changed, scopes)
    try:
        hits = await qdrant.search(
            query, scopes, terms=terms, limit=limits.search, changed_after=since
        )
    except Exception:
        logger.exception("tool search failed: %r terms=%r", query, terms)
        return {"error": "пошук тимчасово недоступний"}

    logger.info("tool search: %r terms=%r -> %d фрагментів", query, terms, len(hits))
    results = []
    for h in hits:
        item = {
            "source_id": h.chunk.source_id,  # щоб можна було взяти документ цілком
            "title": h.chunk.title,
            "url": h.chunk.url,
            "text": absolute_notion_links(h.chunk.text),
        }
        # шлях є лише в файлів з Drive; у Notion його поки немає, і порожнє
        # поле в кожному з 25 фрагментів — це зайвий шум у контексті
        if h.chunk.path:
            item["path"] = h.chunk.path
        if h.chunk.section:
            item["section"] = h.chunk.section
        # Без фільтра дати немає: модель приймала б її за дату події.
        if since is not None:
            item["last_edited"] = _edited(h.chunk.last_edited)
        results.append(item)
    return {"results": results}


def search_label(args: dict) -> str:
    """«Запит», «запит (зміни з 2026-12-16)» чи «зміни з 2026-12-16»."""
    what = args.get("query") or ", ".join(name_list(args.get("terms")))
    if not (since := args.get("changed_after")):
        return what
    return f"{what} (зміни з {since})" if what else f"зміни з {since}"


async def run_get_document(
    source_id: str, part: Any, part_chars: int, scopes: list[str]
) -> dict:
    """Віддає повний текст документа — той самий, що пішов у чанкер.

    Тред розсилки бачать усі, тож `scopes` його не стосуються.
    """
    try:
        part = int(part or 1)
    except (TypeError, ValueError):
        return {"error": "part — ціле число від 1"}
    try:
        async with async_session_maker() as db:
            doc: Any
            if source_id.startswith(SOURCE_PREFIX):
                doc = await mail_thread(db, source_id.removeprefix(SOURCE_PREFIX))
            else:
                doc = await documents.get_document(db, source_id, scopes)
    except Exception:
        logger.exception("tool get_document failed: %r", source_id)
        return {"error": "сховище документів тимчасово недоступне"}

    if doc is None:
        logger.warning("tool get_document: немає документа %r", source_id)
        return {
            "error": (
                f"документа з source_id={source_id} немає. "
                "Візьми source_id дослівно з результату пошуку."
            )
        }

    # заміна до нарізки на частини: інакше межа частини може розрізати посилання
    text = absolute_notion_links(doc.text)
    total = max(1, -(-len(text) // part_chars))
    part = max(1, min(part, total))
    start = (part - 1) * part_chars

    logger.info(
        "tool get_document: %r частина %d/%d (%d символів)",
        doc.title,
        part,
        total,
        len(text),
    )
    result = {
        "title": doc.title,
        "url": doc.url,
        "last_edited": _edited(doc.last_edited),
        "part": part,
        "parts_total": total,
        "text": text[start : start + part_chars],
    }
    if doc.path:
        result["path"] = doc.path
    return result
