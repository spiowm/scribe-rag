"""Інструменти довідника членів."""

import logging
import re
from datetime import datetime

from google.genai import types

from src.connectors.mongo import MongoConnector, same_nick, telegram_nick
from src.dates import period_edge
from src.db import async_session_maker
from src.repository import users
from src.text import drop_apostrophes

logger = logging.getLogger(__name__)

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
                        enum=[
                            "Президенти",
                            "Монголи",
                            "Кролики",
                            "Білики",
                            "Легофемелі",
                        ],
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
        args,
        result.get("count"),
        len(result.get("groups") or []),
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


def members_label(args: dict) -> str:
    """Людською: «фули», «активні, родина Кролики», «діти Барана», «по родинах»."""
    statuses = {
        "Full": "фули",
        "Baby": "бейбі",
        "Observer": "обзервери",
        "Alumni": "алюмні",
    }
    groups = {
        "status": "по статусах",
        "state": "по активності",
        "family": "по родинах",
        "mentor": "по менторах",
    }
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
