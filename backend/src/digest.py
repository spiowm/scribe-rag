"""Особистий тижневий звіт: нові листи, згадки людини, нове на її дисках.

Без моделі: заміряно на чотирьох тижнях проду, що за тиждень починається кілька
тредів розсилки, а більшість згадок у документах — списки присутніх, реєстри
членів і відповіді форм. Тому звіт бере лише нові документи (правлені давні
згадують людину роками), без таблиць і без документів, де названо пів осередку.
"""

import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.connectors.mongo import MongoConnector
from src.ingestion.mail import message_url
from src.ingestion.pipeline import MIN_DRIVE_CHARS
from src.ingestion.schemas import GENERAL
from src.models.access import Drive
from src.models.document import Document
from src.models.user import User
from src.repository import access, mail
from src.text import APOSTROPHES, drop_apostrophes

KYIV = ZoneInfo("Europe/Kyiv")
PERIOD = timedelta(days=7)
# Понеділок, 10:00 за Києвом: листи про збори осередку виходять у неділю
# ввечері, самі збори — у четвер.
SEND_WEEKDAY, SEND_HOUR = 0, 10
# Якщо бот лежав довше, звіт цього тижня пропускається, а не приходить уночі
# чи посеред тижня.
SEND_WINDOW = timedelta(hours=12)
# Документ, де названо більше активних членів, — список, а не згадка людини.
CROWD = 15
MAX_LETTERS, MAX_MENTIONS, MAX_DRIVES, MAX_TITLES = 10, 5, 5, 3
SNIPPET = 80  # символів тексту з кожного боку згадки

WORD = re.compile(rf"[\w{APOSTROPHES}]+")
TABLE = re.compile(r"/spreadsheets/|\.(?:xlsx?|csv|ods)$", re.IGNORECASE)

ADJECTIVE = "ий ій а я ого ому им ім у ю ої ій ою і их ими".split()
FEMININE = "а я и і ї у ю ою ею єю ої ій о е".split()
NEUTER = "о а у ові ом і е".split()
MASCULINE = ["", *"а я у ю ові еві єві ом ем єм і ї е ь й и ів їв".split()]
SOFTENED = {"к": "ц", "г": "з", "х": "с"}


def surname_forms(last_name: str) -> set[str]:
    """Прізвище в усіх відмінках, малими літерами й без апострофів.

    Зайві форми не шкодять: слово має ще й починатися з великої літери.
    У подвійному прізвищі береться остання частина.
    """
    name = drop_apostrophes(last_name).strip().lower().split("-")[-1]
    if len(name) < 3:
        return set()
    if len(name) > 5 and re.search(r"(?:ий|ій|[сцз]ька)$", name):
        stem = name[:-1] if name.endswith("а") else name[:-2]
        forms = {stem + end for end in ADJECTIVE}
        if name.endswith("ій"):  # Гордій: не прикметник, Гордія, Гордієм
            forms |= {name[:-1] + end for end in MASCULINE if end}
        return forms
    if name[-1] in "ая":
        stem = name[:-1]
        forms = {stem + end for end in FEMININE}
        if stem[-1] in SOFTENED:  # Лілека → Лілеці
            forms.add(stem[:-1] + SOFTENED[stem[-1]] + "і")
        return forms
    if name[-1] == "о":
        return {name[:-1] + end for end in NEUTER}
    stem = name[:-1] if name[-1] in "йь" else name
    forms = {name} | {stem + end for end in MASCULINE}
    if match := re.fullmatch(
        r"(.+)(?:е(ць)|[ео](к))", name
    ):  # Швець → Швеця, Кравець → Кравця
        root = match[1] + (match[2] or match[3])[0]
        forms |= {root + end for end in MASCULINE if end}
    return forms


class Person:
    """Як упізнати людину в тексті: прізвище у відмінках або нік."""

    def __init__(self, member: dict, directory: list[dict]):
        self.forms = surname_forms(member.get("last_name") or "")
        self.first = drop_apostrophes(member.get("first_name") or "").strip().lower()
        self.nick = (member.get("telegram_username") or "").strip().lower()
        # Однофамільці, брат і сестра (-ський/-ська) чи прізвище, що збігається
        # з чиїмось іменем («Лев»): самого прізвища замало.
        same = sum(
            bool(self.forms & surname_forms(m.get("last_name") or ""))
            for m in directory
        )
        names = {(m.get("first_name") or "").strip().lower() for m in directory}
        self.needs_first = same > 1 or bool(self.forms & names)

    def find(self, text: str) -> int | None:
        """Місце першої згадки в тексті."""
        words = [
            (m.start(), m[0], drop_apostrophes(m[0]).lower())
            for m in WORD.finditer(text)
        ]
        for i, (start, raw, word) in enumerate(words):
            if len(self.nick) >= 5 and word == self.nick:
                return start
            if word not in self.forms or not raw.lstrip(APOSTROPHES)[:1].isupper():
                continue
            near = words[max(0, i - 2) : i] + words[i + 1 : i + 3]
            if not self.needs_first or any(
                w.startswith(self.first[:3]) for _, _, w in near if self.first
            ):
                return start
        return None


def snippet(text: str, at: int) -> str:
    """Рядок навколо згадки без розмітки."""
    start, end = max(0, at - SNIPPET), at + SNIPPET
    # Чернетки листів лежать у документах HTML-кодом; обрізаний на межі тег теж.
    cut = re.sub(r"\\?<[^<>]*>|^[^<>]*>|<[^<>]*$", " ", text[start:end])
    cut = re.sub(r"[*#|_`\[\]\\]+", " ", cut)
    cut = re.sub(r"\s*\n\s*", " / ", cut.strip())
    cut = re.sub(r"\s+", " ", cut)
    return ("…" if start else "") + cut + ("…" if end < len(text) else "")


def crowded(text: str, active: list[set[str]]) -> bool:
    """Чи це список людей: присутні, реєстр членів, графік чергувань."""
    words = {
        drop_apostrophes(w).lower()
        for w in WORD.findall(text)
        if w.lstrip(APOSTROPHES)[:1].isupper()
    }
    return sum(not forms.isdisjoint(words) for forms in active) > CROWD


def _tags(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"\w{3,}", text)} - {"best", "lviv"}


async def new_documents(
    db: AsyncSession, scopes: list[str], since: datetime, until: datetime
) -> list[Document]:
    """Документи, що з'явились за період. Перевіряється й дата правки: старий
    диск, щойно під'єднаний до індексу, — не новини. Запас у тиждень потрібен,
    бо в індекс файл потрапляє із синком, пізніше за правку."""
    edited_since = (since - PERIOD).astimezone(UTC)
    rows = await db.scalars(
        select(Document)
        .where(
            Document.scope.in_(scopes),
            Document.created_at >= since,
            Document.created_at < until,
            Document.last_edited >= edited_since.strftime("%Y-%m-%dT%H:%M:%S"),
            func.length(func.trim(Document.text)) >= MIN_DRIVE_CHARS,
        )
        .order_by(Document.last_edited.desc())
    )
    return list(rows)


async def build(
    db: AsyncSession, mongo: MongoConnector, user: User, now: datetime
) -> dict | None:
    """Звіт за останній тиждень. None — людини немає в довіднику.

    Права ті самі, що в пошуку: `access.caller` рахує їх наново щоразу, тож
    диск, до якого доступ забрали чи який вимкнули в `/drives`, у звіт не йде.
    """
    member, scopes = await access.caller(db, mongo, user)
    if member is None:
        return None
    since = now - PERIOD
    directory = await mongo.directory()
    person = Person(member, directory)
    email = access.email_key(member.get("email") or "")

    letters = []
    for letter, _ in reversed(await mail.first_letters(db, since, now)):
        own = access.email_key(letter.from_email) == email
        letters.append(
            {
                "subject": letter.subject,
                "url": message_url(letter.message_id),
                "mentioned": not own and person.find(letter.text) is not None,
            }
        )

    docs = await new_documents(db, scopes, since, now)
    rows = await db.execute(select(Drive.id, Drive.name))
    names = {i: access.drive_label(n) for i, n in rows.tuples()}
    active = [
        surname_forms(m.get("last_name") or "")
        for m in directory
        if m.get("state") == "Active"
    ]
    mentions = []
    for doc in docs:
        if TABLE.search(doc.url) or TABLE.search(doc.title):
            continue
        at = person.find(doc.text)
        if at is not None and not crowded(doc.text, active):
            mentions.append(
                {"title": doc.title, "url": doc.url, "text": snippet(doc.text, at)}
            )

    by_scope: dict[str, list[Document]] = defaultdict(list)
    for doc in docs:
        by_scope[doc.scope].append(doc)
    roles = _tags(" ".join(member.get("current_positions") or []))
    drives = [
        {
            "name": "Загальне" if scope == GENERAL else names.get(scope, "Диск"),
            "count": len(found),
            "docs": [{"title": d.title, "url": d.url} for d in found[:MAX_TITLES]],
            "own": bool(roles & _tags(names.get(scope, ""))),
        }
        for scope, found in by_scope.items()
    ]
    # Спершу диски, що збігаються з посадою: повний член бачить 19 дисків.
    drives.sort(key=lambda d: (not d["own"], -d["count"]))
    letters.sort(key=lambda x: not x["mentioned"])
    return {
        "since": since.isoformat(),
        "until": now.isoformat(),
        "letters": letters[:MAX_LETTERS],
        "more_letters": len(letters[MAX_LETTERS:]),
        "mentions": mentions[:MAX_MENTIONS],
        "drives": drives[:MAX_DRIVES],
        "more_documents": sum(d["count"] for d in drives[MAX_DRIVES:]),
    }


def last_slot(now: datetime) -> datetime:
    """Останній понеділок о 10:00 за Києвом, що вже настав."""
    local = now.astimezone(KYIV)
    slot = (local - timedelta(days=(local.weekday() - SEND_WEEKDAY) % 7)).replace(
        hour=SEND_HOUR, minute=0, second=0, microsecond=0
    )
    return slot if slot <= local else slot - timedelta(days=7)


async def set_enabled(
    db: AsyncSession, user: User, enabled: bool, now: datetime
) -> None:
    """Підписка. Щойно ввімкнена починається з наступного понеділка: звіт цього
    тижня людина вже бачить перед кнопкою."""
    user.digest_enabled = enabled
    if enabled:
        user.digest_sent_at = now
    await db.commit()


async def next_due(db: AsyncSession, now: datetime) -> User | None:
    """Наступний підписник, якому пора надіслати звіт, уже з позначкою.

    Зберігає позначку той, хто кличе, — коли звіт зібрано: збій довідника тоді
    лишає людину в черзі. Порядок випадковий, щоб збій на одній людині не
    спиняв решту. Якщо ж впаде вже бот, людина пропустить один звіт, а не
    отримає два.
    """
    slot = last_slot(now)
    if now - slot >= SEND_WINDOW:
        return None
    user = await db.scalar(
        select(User)
        .where(
            User.digest_enabled,
            or_(User.digest_sent_at.is_(None), User.digest_sent_at < slot),
        )
        .order_by(func.random())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if user is not None:
        user.digest_sent_at = now
    return user
