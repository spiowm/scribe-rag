"""Архів розсилки: mbox → `mail_messages` → колекція `mail`.

Розбір листа (`parse_message`) — чиста функція: текст із text/plain (html лише
запасний), без цитат попередніх листів, рядка «... пише:», підпису й футера
групи. У пересиланні (`Fwd:` у темі) пересланий лист і є змістом, тож він
лишається з маркером `[Переслано]`, а прибирається лише шапка From/Date/Subject.

Вкладення не читаються: у листі лишаються їхні назви, а файл відкривається
за посиланням на лист. Посилання будується з `Message-ID`: футера групи з ним
в архівних листах немає.

Ембедиться лише перший лист треду (найраніший за датою): відповіді в
розсилці майже завжди короткі й без нових фактів. Вони лежать у Postgres і
приходять у `get_document` разом із тредом.

Запуск з `backend/`:

    uv run --env-file ../.env python -m src.ingestion.mail load <topics.mbox>
    uv run --env-file ../.env python -m src.ingestion.mail index --since 2025-01-01 --dry-run
"""

import argparse
import asyncio
import email
import logging
import re
import unicodedata
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime
from email import policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import BinaryIO
from urllib.parse import quote
from zoneinfo import ZoneInfo

from llama_index.core.schema import MetadataMode, TextNode

from src.config import settings
from src.ingestion.chunker import TOKENIZER, Chunker

logger = logging.getLogger(__name__)

KYIV = ZoneInfo("Europe/Kyiv")

# `source_id` треду у видачі пошуку й у `get_document`.
SOURCE_PREFIX = "mail:"

# Кирилиця, яку Google Groups зберіг уже зіпсованою: U+FFFD, прочитаний як
# cp1251 чи latin-1, або сам U+FFFD замість більшості літер. Такий текст не
# відновити. У тексті частка U+FFFD — до 0,04 у цілих листах і від 0,71 у
# зіпсованих, у темі — до 0,19 і від 0,58 (усі листи архіву, 11.12.2026).
GARBLED = ("пїЅ", "ï¿½")
GARBLED_SHARE = 0.3

ATTRIBUTION = re.compile(
    r"(wrote|пише|написа\w*|писал\w*|schrieb|a écrit|napisał\w*)\s*:\s*$", re.I
)
OUTLOOK_SPLIT = re.compile(
    r"^\s*-{2,}\s*(Original Message|Forwarded message|Пересланное сообщение|"
    r"Переслане повідомлення|Исходное сообщение)\s*-{2,}\s*$",
    re.I | re.M,
)
# Лінія підкреслень — розділювач Outlook лише тоді, коли за нею шапка листа.
# В оголошеннях нею ділять блоки, і зріз по ній губив зміст (522 листи).
UNDERLINE = re.compile(r"^\s*_{20,}\s*$")
# Футер групи до кінця листа, разом із рядком `--` над ним. Початок фрази —
# у тому самому рядку: з `.` замість `[^\n]` короткий лист зникав цілим, бо
# 200 символів перед футером захоплювали весь його текст.
GROUPS_FOOTER = re.compile(
    r"(?:^--\s*\n)?^[^\n]{0,200}(?:You received this message because you are "
    r"subscribed|Ви отримали це повідомлення, тому що|Вы получили это сообщение).*",
    re.S | re.M,
)
# Теги на кшталт `[BEST Lviv]` бувають і перед `Fwd:`.
_TAGS = r"^\s*(?:\[[^\]]*\]\s*)*"
FWD_SUBJECT = re.compile(_TAGS + r"(fwd?|пересл\w*|tr)\s*:", re.I)
REPLY_SUBJECT = re.compile(
    _TAGS + r"(re|aw|odp|на|отв\w*|відп\w*)\s*(\[\d+\])?\s*:", re.I
)
# Шапка пересланого листа. Без `Fwd:` у темі вона теж означає пересилання,
# якщо лист не відповідь: тему часто переписують (186 перших листів
# губили пересланий текст і лишали «дивіться нижче»).
FORWARDED = re.compile(
    r"^\s*-{2,}\s*(Forwarded message|Пересланное сообщение|Переслане повідомлення)"
    r"\s*-{2,}\s*$",
    re.I | re.M,
)
FWD_HEADER = re.compile(
    r"^\s*(From|Date|Sent|Subject|To|Cc|Від|Дата|Тема|Кому|Копія|От|Отправлено)\s*:",
    re.I,
)
QUOTE_MARK = re.compile(r"^(\s*>)+ ?")
# Рядок, з якого починається атрибуція цитати: дата, час, «On …» чи адреса.
ATTRIBUTION_START = re.compile(r"\d{4}|\d{1,2}:\d{2}|^On |користувач|<\S+@")


class HtmlToText(HTMLParser):
    """Текст html-листа без цитат (`blockquote`, `gmail_quote`) і стилів."""

    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "table", "ul", "ol"}
    HIDDEN = {"style", "script", "head"}
    NESTED = {"blockquote", "div", "style", "script", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        cls = dict(attrs).get("class") or ""
        quote_block = tag == "blockquote" or (tag == "div" and "gmail_quote" in cls)
        if tag in self.HIDDEN or quote_block:
            self.skip += 1
            return
        if self.skip:
            # вкладені блоки всередині прихованого рахуються, щоб вийти з нього
            # на його власному закривальному тезі
            if tag in self.NESTED:
                self.skip += 1
            return
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if self.skip:
            if tag in self.NESTED:
                self.skip -= 1
            return
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = HtmlToText()
    try:
        parser.feed(html)
    except Exception:  # noqa: BLE001 — битий html: хоч текст без тегів
        return re.sub(r"<[^>]+>", " ", html)
    return "".join(parser.out)


def outlook_split(lines: list[str], i: int) -> bool:
    """Чи з рядка `i` починається пересланий або цитований лист."""
    line = QUOTE_MARK.sub("", lines[i])
    if OUTLOOK_SPLIT.match(line):
        return True
    if not UNDERLINE.match(line):
        return False
    after = (QUOTE_MARK.sub("", x) for x in lines[i + 1 : i + 3])
    return any(FWD_HEADER.match(x) for x in after if x.strip())


def unwrap_forward(text: str) -> str:
    """Пересланий лист — це і є зміст: без маркерів цитування й шапки пересилання."""
    out, in_head = [], False
    lines = text.split("\n")
    for i, line in enumerate(lines):
        bare = QUOTE_MARK.sub("", line)
        if outlook_split(lines, i):
            out.append("[Переслано]")
            in_head = True
            continue
        if in_head:
            if FWD_HEADER.match(bare) or not bare.strip():
                continue
            in_head = False
        out.append(bare)
    return "\n".join(out)


def drop_signature(text: str) -> str:
    """Без підпису `-- ` наприкінці, якщо він короткий."""
    signature = re.search(r"\n-- ?\n", text)
    if signature and len(text) - signature.start() < 1500:
        return text[: signature.start()]
    return text


def strip_quotes(text: str, fwd: bool = False, reply: bool = True) -> str:
    """Власний текст листа: без цитат, атрибуції, підпису й футера групи.

    `>` без атрибуції перед ним у листі, що не відповідь, — не цитата, а
    маркер списку чи вставлений без шапки текст: лишається без маркерів
    (171 перший лист губив так програму чи умови)."""
    text = text.replace("\r\n", "\n")
    if fwd:
        text = unwrap_forward(text)
    else:
        lines = text.split("\n")
        split = next((i for i in range(len(lines)) if outlook_split(lines, i)), None)
        if split is not None:
            text = "\n".join(lines[:split])
    text = GROUPS_FOOTER.sub("", text)
    lines = text.split("\n")
    first_quote = next(
        (i for i, line in enumerate(lines) if line.lstrip().startswith(">")), None
    )
    if first_quote is not None:
        head = lines[:first_quote]
        # Атрибуція стоїть перед цитатою і буває перенесена на 2–3 рядки.
        end = len(head)
        while end and not head[end - 1].strip():
            end -= 1
        tail = " ".join(x.strip() for x in head[max(0, end - 3) : end])
        attributed = bool(ATTRIBUTION.search(tail))
        if attributed:
            cut = end - 1
            for i in range(max(0, end - 3), end):
                if ATTRIBUTION_START.search(head[i]):
                    cut = i
                    break
            head = head[:cut]
        if attributed or reply:
            rest = [x for x in lines[first_quote:] if not x.lstrip().startswith(">")]
        else:
            rest = [QUOTE_MARK.sub("", x) for x in lines[first_quote:]]
        lines = head + rest
    # Підпис — у кожній частині окремо: інакше підпис того, хто переслав,
    # забирав і пересланий лист за ним (158 листів).
    text = "\n".join(
        drop_signature(part)
        for part in re.split(r"\n(?=\[Переслано\]$)", "\n".join(lines), flags=re.M)
    )
    text = re.sub(r"\[image: [^\]]*\]", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def body_text(message: EmailMessage) -> str:
    try:
        body = message.get_body(("plain", "html"))
    except Exception:  # noqa: BLE001 — зламана структура MIME
        body = None
    if body is None:
        return ""
    try:
        content = body.get_content()
    except Exception:  # noqa: BLE001 — невідоме кодування
        raw = body.get_payload(decode=True) or b""
        content = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else ""
    if body.get_content_type() == "text/html":
        return html_to_text(content)
    return content


def clean(value: str) -> str:
    """NFC і без NUL: Postgres не приймає NUL у тексті."""
    return unicodedata.normalize("NFC", value.replace("\x00", ""))


def parse_message(raw: bytes) -> dict | None:
    """Рядок `mail_messages` або None, якщо в листа немає id чи дати."""
    try:
        message = email.message_from_bytes(raw, policy=policy.default)
        message_id = str(message.get("Message-ID", "")).strip().strip("<>")
        sent = parsedate_to_datetime(str(message.get("Date", "")))
    except Exception:  # noqa: BLE001 — один зламаний лист не зупиняє імпорт
        return None
    if not message_id:
        return None
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=UTC)
    try:
        name, address = parseaddr(str(message.get("From", "")))
    except Exception:  # noqa: BLE001
        name, address = "", ""
    subject = " ".join(str(message.get("Subject", "") or "").split())
    body = body_text(message)
    reply = bool(REPLY_SUBJECT.match(subject))
    fwd = bool(FWD_SUBJECT.match(subject)) or (
        not reply and bool(FORWARDED.search(body))
    )
    text = strip_quotes(body, fwd=fwd, reply=reply)
    attachments = []
    for part in message.walk():
        if part.is_multipart() or part.get_content_type().startswith("image/"):
            continue
        filename = part.get_filename()
        disposition = str(part.get("Content-Disposition", "")).lower()
        if filename or disposition.startswith("attachment"):
            attachments.append(clean(str(filename or ""))[:200])
    return {
        "message_id": clean(message_id),
        # Тред Gmail; у листа без нього тред — він сам.
        "thread_id": clean(str(message.get("X-GM-THRID") or message_id)),
        "date": sent,
        "from_name": clean(name),
        "from_email": clean(address.lower()),
        "subject": clean(subject),
        "text": clean(text),
        "attachments": [a for a in attachments if a],
    }


def drop_garbled(row: dict) -> bool:
    """Прибирає зіпсовані текст і тему. True — щось прибрано.

    Сам лист лишається: інакше першим у треді ставала б відповідь на нього, і
    в індекс ішли б короткі «Re:» (124 таких у 2005–2009 роках).
    """
    hit = False
    for key in ("text", "subject"):
        value = row[key]
        visible = len(value) - sum(c.isspace() for c in value)
        if any(mark in value for mark in GARBLED) or (
            visible and value.count("\ufffd") / visible > GARBLED_SHARE
        ):
            row[key] = ""
            hit = True
    return hit


def iter_mbox(stream: BinaryIO) -> Iterator[bytes]:
    """Листи mbox по одному, без читання всього файлу: архів важить 29 ГБ.

    Новий лист починається рядком `From ` після порожнього рядка; такий рядок
    у тексті листа mbox екранує як `>From `.
    """
    buf: list[bytes] = []
    prev_blank = True
    for line in stream:
        if line.startswith(b"From ") and prev_blank and buf:
            yield b"".join(buf)
            buf = []
        buf.append(line)
        prev_blank = line in (b"\n", b"\r\n")
    if buf:
        yield b"".join(buf)


def message_url(message_id: str) -> str:
    """Лист у Google Groups; відкривається за `Message-ID` і без футера групи."""
    return (
        f"https://groups.google.com/d/msgid/{settings.MAIL_GROUP}/"
        f"{quote(message_id, safe='')}"
    )


def local_time(moment: datetime) -> str:
    return moment.astimezone(KYIV).strftime("%Y-%m-%d %H:%M")


def author(name: str, address: str) -> str:
    if name and address and name != address:
        return f"{name} <{address}>"
    return name or address


def letter_nodes(letter, chunker: Chunker) -> list[TextNode]:
    """Фрагменти першого листа треду для колекції `mail`.

    Ембедиться шапка (тема, дата, автор, назви вкладень) і текст: нарізка та
    сама, що в базі. Решта payload додається після нарізки, як `scope` у базі:
    SentenceSplitter віднімає від бюджету фрагмента довжину всіх метаданих.
    """
    embedded = {
        "title": letter.subject or "(без теми)",
        "date": letter.date.astimezone(KYIV).date().isoformat(),
        "author": letter.from_name or letter.from_email,
    }
    if letter.attachments:
        embedded["attachments"] = ", ".join(letter.attachments)
    nodes = chunker._split(letter.text, embedded)
    payload = {
        "source_id": f"{SOURCE_PREFIX}{letter.thread_id}",
        "message_id": letter.message_id,
        "thread_id": letter.thread_id,
        "url": message_url(letter.message_id),
        "email": letter.from_email,
        "ts": int(letter.date.timestamp()),
    }
    for i, node in enumerate(nodes):
        # Сталий id: повторний імпорт перезаписує ті самі точки.
        node.id_ = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{letter.message_id}#{i}"))
        node.metadata.update(payload, chunk=i)
        node.excluded_embed_metadata_keys += [*payload, "chunk"]
    return nodes


def thread_text(messages: list) -> str:
    """Тред цілим для `get_document`: кожен лист з номером, датою, автором і
    посиланням, щоб можна було послатись і на окрему відповідь."""
    first = messages[0]
    parts = [
        f"Тред розсилки «{first.subject or '(без теми)'}», листів: {len(messages)}"
    ]
    for n, message in enumerate(messages, 1):
        head = [
            f"── {n}. {local_time(message.date)} · "
            f"{author(message.from_name, message.from_email)}",
            message_url(message.message_id),
        ]
        if n > 1 and message.subject and message.subject != first.subject:
            head.append(f"Тема: {message.subject}")
        if message.attachments:
            head.append(f"Вкладення: {', '.join(message.attachments)}")
        parts.append("\n".join(head) + "\n\n" + (message.text or "(без тексту)"))
    return "\n\n".join(parts)


def day_start(value: str) -> datetime:
    """`YYYY-MM-DD` — початок цього дня за Києвом."""
    day = date.fromisoformat(value)
    return datetime(day.year, day.month, day.day, tzinfo=KYIV)


async def load(paths: Iterable[str]) -> dict:
    """Усі листи mbox у `mail_messages`. Без ембедингу, тож нічого не коштує."""
    from src.db import async_session_maker
    from src.repository import mail as mail_rows

    stats = {"read": 0, "stored": 0, "garbled": 0, "broken": 0}
    batch: list[dict] = []
    async with async_session_maker() as db:
        for path in paths:
            with open(path, "rb") as stream:
                for raw in iter_mbox(stream):
                    stats["read"] += 1
                    row = parse_message(raw)
                    if row is None:
                        stats["broken"] += 1
                        continue
                    if drop_garbled(row):
                        stats["garbled"] += 1
                    batch.append(row)
                    if len(batch) >= 500:
                        stats["stored"] += await mail_rows.upsert_messages(db, batch)
                        batch = []
                    if stats["read"] % 5000 == 0:
                        logger.info("прочитано %d листів", stats["read"])
        stats["stored"] += await mail_rows.upsert_messages(db, batch)
    return stats


async def index(since: datetime | None, until: datetime | None, dry_run: bool) -> dict:
    """`index_letters` з власними клієнтами ембедингу й Qdrant, для CLI."""
    from llama_index.embeddings.google_genai import GoogleGenAIEmbedding
    from qdrant_client import AsyncQdrantClient

    from src.vectorstore.mail import MailRepository
    from src.vectorstore.qdrant import QDRANT_TIMEOUT

    embedding = GoogleGenAIEmbedding(
        model_name=settings.GEMINI_EMBEDDING_MODEL,
        api_key=settings.GEMINI_API_KEY,
        num_workers=2,
        embed_batch_size=10,
        retries=6,
        retry_min_seconds=2,
        retry_max_seconds=60,
    )
    client = AsyncQdrantClient(url=settings.QDRANT_URL, timeout=QDRANT_TIMEOUT)
    repo = MailRepository(client, settings.QDRANT_MAIL_COLLECTION, embedding)
    try:
        return await index_letters(repo, since, until, dry_run)
    finally:
        await client.close()


async def index_letters(
    repo, since: datetime | None, until: datetime | None, dry_run: bool = False
) -> dict:
    """Перші листи тредів, яких ще немає в колекції `mail`: нарізати й ембедити.

    Пишеться порціями цілих листів: обрив не лишає листа з частиною фрагментів,
    а повторний запуск продовжує з того, що ще не записано. Повний запуск (без
    меж періоду) ще й прибирає з колекції листи, що вже не перші у своєму треді
    (довантажено старіший) або лишились без тексту. Змінений текст того самого
    листа не оновлюється: після зміни парсера колекцію треба створити заново.
    """
    from src.db import async_session_maker
    from src.repository import mail as mail_rows

    if not dry_run:
        await repo.ensure_collection()
    done = await repo.indexed_ids()
    async with async_session_maker() as db:
        firsts = [
            letter
            for letter, _ in await mail_rows.first_letters(db, since, until)
            if letter.text.strip()
        ]
    stale = set()
    if since is None and until is None:
        stale = done - {letter.message_id for letter in firsts}
        if not dry_run:
            await repo.remove(stale)
    letters = [letter for letter in firsts if letter.message_id not in done]
    chunker = Chunker()
    stats = {"letters": len(letters), "chunks": 0, "stale": len(stale)}
    if dry_run:
        stats["tokens"] = 0  # cl100k, як у нарізці
    batch: list[TextNode] = []
    for n, letter in enumerate(letters, 1):
        nodes = letter_nodes(letter, chunker)
        stats["chunks"] += len(nodes)
        if dry_run:
            stats["tokens"] += sum(
                len(TOKENIZER(node.get_content(metadata_mode=MetadataMode.EMBED)))
                for node in nodes
            )
            continue
        batch += nodes
        if len(batch) >= 100 or n == len(letters):
            await repo.add(batch)
            batch = []
            logger.info("записано %d з %d листів", n, len(letters))
    return stats


def _main() -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(prog="python -m src.ingestion.mail")
    commands = parser.add_subparsers(dest="command", required=True)
    load_cmd = commands.add_parser("load", help="mbox → mail_messages (без ембедингу)")
    load_cmd.add_argument("mbox", nargs="+")
    index_cmd = commands.add_parser(
        "index", help="перші листи тредів → колекція mail (ембединг Gemini)"
    )
    index_cmd.add_argument("--since", help="перший лист не раніше, YYYY-MM-DD")
    index_cmd.add_argument("--until", help="перший лист раніше за цю дату, YYYY-MM-DD")
    index_cmd.add_argument(
        "--dry-run", action="store_true", help="лише порахувати листи й токени"
    )
    args = parser.parse_args()
    if args.command == "load":
        result = asyncio.run(load(args.mbox))
    else:
        since = day_start(args.since) if args.since else None
        until = day_start(args.until) if args.until else None
        result = asyncio.run(index(since, until, args.dry_run))
    print(result)


if __name__ == "__main__":
    _main()
