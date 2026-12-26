import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from google.genai import types
from sqlalchemy.ext.asyncio import AsyncSession

from src.connectors.mongo import MongoConnector, same_nick, telegram_nick
from src.db import async_session_maker
from src.ingestion.mail import (
    KYIV,
    SOURCE_PREFIX,
    author,
    local_time,
    message_url,
    thread_text,
)
from src.models.mail import MailMessage
from src.repository import documents
from src.repository import mail as mail_rows
from src.repository import users
from src.text import drop_apostrophes
from src.vectorstore.mail import Letter, MailRepository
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

QUERY_MEMBERS_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="query_members",
            description=(
                "Рахує й перелічує членів осередку за довідником. Єдине джерело "
                "чисел про склад: у текстах їх немає, тому пошук їх не знайде.\n"
                "**Обовʼязково** для: «скільки в нас X», «хто має статус X», "
                "«скільки людей у родині X», «чиї діти», «хто з менторів має "
                "найбільше дітей», «хто з набору X».\n"
                "Про набори: щоб сказати щось про людей одної хвилі — хто "
                "там найстарший, хто ще активний, скільки їх — спершу візьми "
                "**весь** набір через `joined_from`/`joined_to`. У `people` "
                "приходять дати народження й вступу, а ще **поточні посади** — "
                "єдине в базі, з чого видно, хто чим зараз зайнятий.\n"
                "Про дітей особливо: у текстах списки «Діти:» є лише для частини "
                "менторів, і часто **неповні** — тому число з пошуку буває меншим "
                "за справжнє. Для «скільки в когось дітей» бери цю тулзу, не пошук.\n"
                "НЕ бери її для: складу чинного борду, історії бордів, кількості "
                "заявок на набір — це є в документах, і там повніше "
                "(мінетси кажуть не лише скільки взяли, а й скільки подалось).\n"
                "У відповіді завжди є `count`. `people` приходить лише коли людей "
                "мало — інакше список зайняв би весь контекст. Якщо повернувся "
                "`ambiguous_mentor` — імені мало, перепитай, кого саме мають на увазі."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "status": types.Schema(
                        type=types.Type.STRING,
                        enum=["Observer", "Baby", "Full", "Alumni"],
                        description=(
                            "Рівень членства. Увага: не всі в борді фули — "
                            "нонборді-посади можуть обіймати бейбі."
                        ),
                    ),
                    "state": types.Schema(
                        type=types.Type.STRING,
                        enum=["Active", "Inactive"],
                        description="Активність. Це окреме від статусу поле.",
                    ),
                    "family": types.Schema(
                        type=types.Type.STRING,
                        enum=["Президенти", "Монголи", "Кролики", "Білики",
                              "Легофемелі"],
                        description="Бестівська родина.",
                    ),
                    "mentor": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Ментор (ангел). Зазвичай достатньо прізвища; порядок "
                            "слів і прізвиська теж розпізнаються."
                        ),
                    ),
                    "joined_from": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Вступили не раніше: `2024`, `2024-03` чи `2024-03-01`. "
                            "Разом із `joined_to` дає набір: люди одної хвилі "
                            "мають ОДНАКОВУ дату вступу, тож «весна 2024» — це "
                            "діапазон лютий-квітень 2024, «осінь24» — "
                            "вересень-листопад."
                        ),
                    ),
                    "joined_to": types.Schema(
                        type=types.Type.STRING,
                        description="Вступили не пізніше, у тому ж форматі.",
                    ),
                    "group_by": types.Schema(
                        type=types.Type.STRING,
                        enum=["status", "state", "family", "mentor"],
                        description=(
                            "Розбити на групи з підрахунком. Так відповідають "
                            "питання «хто з менторів найбільше», «як розподілені "
                            "по родинах», «скільки кого за статусами»."
                        ),
                    ),
                },
            ),
        )
    ]
)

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
                "За раз — до 10 листів; наступні тієї самої видачі — той самий "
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

FIND_PERSON_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="find_person",
            description=(
                "Знаходить людину в довіднику членів BEST Lviv за іменем, прізвищем "
                "або ніком у Telegram (`@nick`, `t.me/nick`). "
                "Повертає профіль: статус, активність, родину, дату вступу, ментора, "
                "контакти — і головне, історію посад та ролей на івентах.\n"
                "Це ЄДИНЕ джерело картки людини: статус, активність, родина, ангел, "
                "дата вступу, контакти, посади. У базі знань цих полів немає, "
                "і за імʼям вона шукає ненадійно, тож картку бери лише звідси.\n"
                "Але картка — ще не людина. Що людина робила й говорила, живе в базі "
                "знань: мінетси, промови, звітності, сторінки алюмні. Тому на "
                "«хто такий Х», «розкажи про Х», прожарку чи характеристику клич "
                "цей інструмент І пошук по базі одним кроком — вони йдуть паралельно. "
                "Виняток — коротке питання, на яке картка й відповідає («який у Х "
                "телефон», «Х ще фул?», «коли в неї день народження»).\n"
                "Передавай лише імʼя та/або прізвище, без питальних слів: «Мартинюк Дмитро», "
                "а не «хто такий Дмитро Мартинюк».\n"
                "Якщо повернеться кілька людей — не вгадуй, але й не мовчи: "
                "перелічи їх користувачеві й попроси уточнити. Показати список "
                "кандидатів — це не вигадка, а допомога. Те саме, коли точного збігу "
                "немає, але є схожі: спробуй імовірну повну форму імені "
                "(Лекс → Олексій, Діма → Дмитро) і покажи, кого знайшов."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "name": types.Schema(
                        type=types.Type.STRING,
                        description="Імʼя та/або прізвище людини або її нік у Telegram",
                    )
                },
                required=["name"],
            ),
        )
    ]
)


FIND_BY_POSITION_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="find_by_position",
            description=(
                "Знаходить людей за ПОСАДОЮ, коли імені не знають: «хто МО "
                "весняного MW», «хто PR-відповідальний CTF», «є вже МО МВ». "
                "find_person так не працює — він шукає лише за іменем.\n"
                "Посади в довіднику записані англійською, як у інфобуці, тому "
                "перекладай: «мо мв» → `MO MW`, «пр респонсібл» → "
                "`PR Responsible`, «хостес» → `Hostess`. Скорочення лишай "
                "скороченнями (MO, PR, DS, CR, LG, CT), не розкривай їх.\n"
                "**Шукай без року.** Роки в базі пишуть по-різному — "
                "`MO MW Autumn’26` і `MO MW Spring'2026` — тож рік у запиті "
                "відрізає правильні збіги. Спитали про цьогорічного МО МВ — "
                "передай `MO MW` і візьми рік уже з відповіді.\n"
                "Ролі борду шукаються за канонічним скороченням (`President`, "
                "`Treasurer`, `Secretary`, `VP4HR`, `VP4IT`, `VP4PR`, `VP4CR`, "
                "`VP4DS`, `VP4IR`). `VP4IT`, `VP for IT` і `Vice president for "
                "IT` — один запит: знайдуться обидві форми запису, і чинного "
                "борду, і минулих.\n"
                "У відповіді: `matched_current` — посада зараз, `matched_past` — "
                "колишня, і в самому рядку стоїть івент та рік; `board_role` — "
                "роль у чинному борді. Спершу йдуть ті, хто на посаді зараз. "
                "`count` більший за довжину `people` означає, що список урізано. "
                "Якщо прийшов `hint` — це вказівка, як перепитати, а не факт "
                "про осередок.\n"
                "Порожній результат означає лише, що в довіднику такого рядка "
                "немає: посади туди вносять руками й часто із запізненням. "
                "Це НЕ підстава сказати, що посада вакантна або що конкурс "
                "ще відкритий — таке можна лише з документа."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "position": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Назва посади англійською, без року й без питальних "
                            "слів: `MO MW`, `PR Responsible`, `Logistics Team`. "
                            "Знайдуться рядки, де стоять усі передані слова."
                        ),
                    )
                },
                required=["position"],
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


def name_list(value: Any) -> list[str]:
    """`terms` від моделі: замість списку буває один рядок, а в списку — числа."""
    if value is None:
        return []
    items = value if isinstance(value, list | tuple) else [value]
    return [str(item) for item in items if str(item).strip()]


def _edited(value: str) -> str:
    """Час правки за Києвом: у джерел він в UTC, і пізній вечір став би
    попереднім днем."""
    return local_time(datetime.fromisoformat(value))


async def run_search(
    qdrant: QdrantRepository,
    args: dict,
    limits: "Limits",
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

    logger.info(
        "tool search: %r terms=%r -> %d фрагментів", query, terms, len(hits)
    )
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


def _partial_match_note(name: str, people: list[dict]) -> str | None:
    """Попереджає, коли слова запиту збіглися в різних людей.

    `search_members` шукає за кожним словом окремо, тому на «Тарас Татарчинський»
    повертає Олексія Татарчинського і чотирьох тезок Тарасів — а людини з таким
    повним імʼям у довіднику немає. Модель приймала це за підтвердження, що Тарас
    Татарчинський існує, і добудовувала спорідненість («його брат Тарас»).
    """
    asked = [w.lower() for w in re.findall(r"\w{3,}", drop_apostrophes(name))]
    if len(asked) < 2 or telegram_nick(name):
        return None
    for person in people:
        full = f"{person.get('first_name', '')} {person.get('last_name', '')}"
        full = drop_apostrophes(full).lower()
        parts = full.split()
        if all(any(part.startswith(word) for part in parts) for word in asked):
            return None
    return (
        f"повного збігу за «{name}» немає — серед знайдених є тезки й однофамільці. "
        "Не виводь зі спільного прізвища спорідненості."
    )


async def _member_by_fresh_nick(mongo: MongoConnector, name: str) -> list[dict]:
    """Людина за ніком, якого в інфобуці ще немає, але з яким вона писала боту."""
    nick = telegram_nick(name)
    if nick is None:
        return []
    async with async_session_maker() as db:
        user = await users.get_user_by_username(db, nick)
    member = await mongo.find_member_by_phone(user.phone_number) if user else None
    return [{k: v for k, v in member.items() if k != "_id"}] if member else []


async def _fresh_nick(member: dict) -> dict:
    """Поля картки з ніком, з яким людина востаннє писала боту.

    Інфобук ведуть руками, і після зміни ніка посилання в ньому мертве. Нік
    інфобука лишається поруч: людина могла давно не писати боту, а таблицю
    тим часом виправили.
    """
    async with async_session_maker() as db:
        user = await users.get_user_by_phones(db, member.get("phone_number") or [])
    if user is None or same_nick(
        user.telegram_username, member.get("telegram_username")
    ):
        return {}
    nick = user.telegram_username
    return {
        "telegram_username": nick,
        "telegram_link": f"https://t.me/{nick}" if nick else "",
        "telegram_username_in_infobook": member.get("telegram_username") or "",
    }


# Скільки збігів віддавати; скільки їх усього — у `matched`.
PEOPLE_SHOWN = 5


async def run_find_person(mongo: MongoConnector, name: str) -> dict:
    """Шукає людину в інфобуці"""
    try:
        docs = await mongo.search_members(name)
        if not docs:
            docs = await _member_by_fresh_nick(mongo, name)
        matched, docs = len(docs), docs[:PEOPLE_SHOWN]
        if docs:
            docs[0] = {**docs[0], **await _fresh_nick(docs[0])}
    except Exception:
        logger.exception("tool find_person failed: %r", name)
        return {"error": "довідник членів тимчасово недоступний"}

    logger.info("tool find_person: %r -> %d осіб", name, matched)
    if not docs:
        return {"people": [], "matched": 0}

    # Технічні поля для таблиці інфобука, а не факти про людину: дати в них
    # масово переписують при зміні борду, і модель робила з них висновки
    # («завершила активність у квітні»).
    HIDDEN = ("status_last_changed", "state_last_changed")

    def serialize(d: dict) -> dict:
        return {
            k: (v.isoformat() if isinstance(v, datetime) else v)
            for k, v in d.items()
            if k not in HIDDEN
        }

    # Повний профіль лише найкращому збігу: щоб перепитати «кого саме», решті
    # досить короткого.
    SHORT = ("first_name", "last_name", "status", "state", "family", "member_since")
    people = [serialize(docs[0])] + [
        serialize({k: v for k, v in d.items() if k in SHORT}) for d in docs[1:]
    ]
    result = {"people": people, "matched": matched}
    notes = []
    if note := _partial_match_note(name, people):
        notes.append(note)
    if matched > len(people):
        notes.append(
            f"Показано {len(people)} із {matched}: попроси уточнити імʼя чи прізвище."
        )
    if notes:
        result["note"] = " ".join(notes)
    return result


CYRILLIC = re.compile(r"[а-яіїєґА-ЯІЇЄҐ]")


async def run_find_by_position(mongo: MongoConnector, position: str) -> dict:
    """Шукає людей за посадою в інфобуці"""
    try:
        result = await mongo.find_by_position(position)
    except Exception:
        logger.exception("tool find_by_position failed: %r", position)
        return {"error": "довідник членів тимчасово недоступний"}

    logger.info(
        "tool find_by_position: %r -> %d осіб", position, result.get("count", 0)
    )
    if not result.get("count"):
        # Порожньо буває з двох різних причин, і модель мусить їх розрізняти:
        # кириличний запит — це наша помилка виклику, а не факт про осередок.
        if CYRILLIC.search(position):
            result["hint"] = (
                "Посади в довіднику записані англійською. Повтори запит "
                "англійською назвою: «мо мв» → MO MW, «пі ар» → PR Responsible, "
                "«президент» → President."
            )
        else:
            result["hint"] = (
                "Такого рядка в довіднику немає. Спробуй коротше (без року й без "
                "назви івенту) або пошукай документи про вибори. Порожній "
                "результат НЕ означає, що посада вакантна."
            )
    return result


_DATE = re.compile(r"(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?")


def period_edge(value: Any, end: bool) -> datetime | None:
    """`2019`, `2019-09` чи `2019-09-15` за Києвом: початок цього періоду, а
    для `end` — перша мить після нього, щоб `date_to=2019` охоплював увесь рік."""
    text = str(value or "").strip()
    if not text:
        return None
    match = _DATE.fullmatch(text)
    try:
        if match is None:
            raise ValueError
        year, month, day = (int(x) if x else None for x in match.groups())
        if day is not None:
            first = date(year, month, day)  # type: ignore[arg-type]
            after = first + timedelta(days=1)
        elif month is not None:
            first = date(year, month, 1)
            after = date(year + month // 12, month % 12 + 1, 1)
        else:
            first, after = date(year, 1, 1), date(year + 1, 1, 1)
    except (ValueError, OverflowError):
        raise ValueError(
            f"дата «{text}» не розпізнана: потрібно 2019, 2019-09 або 2019-09-15"
        ) from None
    day_ = after if end else first
    return datetime(day_.year, day_.month, day_.day, tzinfo=KYIV)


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


@dataclass(frozen=True)
class MailThread:
    """Тред розсилки в тій самій формі, що й документ, для `get_document`."""

    title: str
    url: str
    last_edited: str
    text: str
    path: str = ""


async def _mail_thread(db: AsyncSession, thread_id: str) -> MailThread | None:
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
                doc = await _mail_thread(db, source_id.removeprefix(SOURCE_PREFIX))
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
        doc.title, part, total, len(text),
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


MEMBER_FILTERS = ("status", "state", "family", "mentor")


async def run_query_members(mongo: MongoConnector, args: dict) -> dict:
    """Підрахунки по довіднику.

    Береться лише те, що є в декларації: MCP-клієнт може надіслати будь-що.
    """
    args = {k: v for k, v in args.items() if v not in (None, "")}
    query = {k: str(args[k]) for k in MEMBER_FILTERS if k in args}
    if group_by := args.get("group_by"):
        if group_by not in MEMBER_FILTERS:
            return {"error": f"group_by — одне з: {', '.join(MEMBER_FILTERS)}"}
        query["group_by"] = group_by
    try:
        query["joined_from"] = period_edge(args.get("joined_from"), end=False)
        query["joined_before"] = period_edge(args.get("joined_to"), end=True)
    except ValueError as exc:
        return {"error": str(exc)}
    try:
        result = await mongo.query_members(**query)
    except Exception:
        logger.exception("tool query_members failed: %r", args)
        return {"error": "довідник членів тимчасово недоступний"}

    logger.info(
        "tool query_members: %r -> count=%s groups=%s",
        args, result.get("count"), len(result.get("groups") or []),
    )
    return {
        k: (
            [
                {
                    kk: (vv.isoformat() if isinstance(vv, datetime) else vv)
                    for kk, vv in person.items()
                }
                for person in v
            ]
            if k == "people"
            else v
        )
        for k, v in result.items()
    }


@dataclass(frozen=True)
class Limits:
    """Скільки інструменти віддають за раз — залежить від того, хто питає.

    Бот викидає результати інструментів після кожної відповіді, а MCP-клієнт
    тримає їх у контексті всю розмову, тож йому потрібні менші порції.
    """

    search: int = 25  # фрагментів на основний запит і на кожен термін окремо
    document_part: int = 60_000  # символів у частині документа, ~20 тис. токенів
    changed: int = 100  # документів у переліку змін: за тиждень їх 25–150
    mail: int = 10  # листів розсилки
    mail_chunks: int = 20  # фрагментів у цих листах разом


@dataclass(frozen=True)
class ToolSpec:
    """Усе про один інструмент в одному місці.

    Раніше це знання було розкидане: декларація тут, маршрутизація й назва для
    людини в chain.py, емодзі в роутері. Додати інструмент означало чотири
    правки в трьох файлах — і одну з них ми справді забули, отримавши дубль
    декларації, на якому впав API.
    """

    declaration: types.Tool
    # (залежності, аргументи, ліміти, scopes) -> результат. Залежності — будь-що
    # з .qdrant, .mail і .mongo: у бота це RagChain, у MCP — app.state. scopes —
    # що користувачу можна бачити в базі знань; довідника й розсилки не стосується.
    run: Callable[[Any, dict, Limits, list[str]], Awaitable[dict]]
    label: str  # як дія зветься для людини: «Пошук в базі»
    icon: str  # для згорнутого блока в повідомленні
    arg: str | None = None  # який аргумент показати поруч із назвою
    # Коли одного аргумента мало (у query_members їх вісім), опис збирається так.
    describe: Callable[[dict], str] | None = None


def _members_label(args: dict) -> str:
    """Людською: «фули», «активні, родина Кролики», «діти Барана», «по родинах»."""
    statuses = {"Full": "фули", "Baby": "бейбі", "Observer": "обзервери",
                "Alumni": "алюмні"}
    groups = {"status": "по статусах", "state": "по активності",
              "family": "по родинах", "mentor": "по менторах"}
    parts = []
    if args.get("status"):
        parts.append(statuses.get(args["status"], args["status"]))
    if args.get("state"):
        parts.append("активні" if args["state"] == "Active" else "неактивні")
    if args.get("family"):
        parts.append(f"родина {args['family']}")
    if args.get("mentor"):
        parts.append(f"діти {args['mentor']}")
    if args.get("joined_from") or args.get("joined_to"):
        parts.append("набір")
    if args.get("group_by"):
        parts.append(groups.get(args["group_by"], args["group_by"]))
    return ", ".join(parts)


def _search_label(args: dict) -> str:
    """«Запит», «запит (зміни з 2026-12-16)» чи «зміни з 2026-12-16»."""
    what = args.get("query") or ", ".join(name_list(args.get("terms")))
    if not (since := args.get("changed_after")):
        return what
    return f"{what} (зміни з {since})" if what else f"зміни з {since}"


def _mail_label(args: dict) -> str:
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


def _by_name(*specs: ToolSpec) -> dict[str, ToolSpec]:
    """Ключ беремо з декларації, щоб реєстр не розійшовся з тим, що бачить модель."""
    registry: dict[str, ToolSpec] = {}
    for spec in specs:
        for decl in spec.declaration.function_declarations or []:
            if decl.name:
                registry[decl.name] = spec
    return registry


TOOLS = _by_name(
    ToolSpec(
        declaration=SEARCH_TOOL,
        run=lambda deps, args, limits, scopes: run_search(
            deps.qdrant, args, limits, scopes
        ),
        label="Пошук в базі",
        icon="🔎",
        describe=_search_label,
    ),
    ToolSpec(
        declaration=SEARCH_MAIL_TOOL,
        run=lambda deps, args, limits, _scopes: run_search_mail(
            deps.mail, args, limits.mail, limits.mail_chunks
        ),
        label="Пошук у розсилці",
        icon="📨",
        describe=_mail_label,
    ),
    ToolSpec(
        declaration=FIND_PERSON_TOOL,
        run=lambda deps, args, _limits, _scopes: run_find_person(
            deps.mongo, args.get("name", "")
        ),
        label="Перегляд профілю",
        icon="👤",
        arg="name",
    ),
    ToolSpec(
        declaration=FIND_BY_POSITION_TOOL,
        run=lambda deps, args, _limits, _scopes: run_find_by_position(
            deps.mongo, args.get("position", "")
        ),
        label="Пошук за посадою",
        icon="🏷",
        arg="position",
    ),
    ToolSpec(
        declaration=GET_DOCUMENT_TOOL,
        # документ читається з Postgres, залежності тут не потрібні
        run=lambda _deps, args, limits, scopes: run_get_document(
            args.get("source_id", ""),
            args.get("part"),
            limits.document_part,
            scopes,
        ),
        label="Читання документа",
        icon="📄",
    ),
    ToolSpec(
        declaration=QUERY_MEMBERS_TOOL,
        run=lambda deps, args, _limits, _scopes: run_query_members(
            deps.mongo, args
        ),
        label="Перегляд інфобука",
        icon="📊",
        describe=_members_label,
    ),
)

# Те, що йде в модель: порядок збережено, бо dict пам'ятає порядок вставки.
DECLARATIONS = [spec.declaration for spec in TOOLS.values()]
