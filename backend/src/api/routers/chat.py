import asyncio
import json
import logging
import re
import time
from dataclasses import replace

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies import (
    get_db,
    get_memes,
    get_mongo,
    get_rag_chain,
    get_user,
)
from src.api.schemas import CardRequest, ChatRequest, ChatResponse, RateRequest
from src.config import settings
from src.connectors.mongo import MongoConnector
from src.generation.chain import LAST_RUN, RagChain, run_record
from src.generation.prompts import drive_context, inline_context
from src.generation.sources import tag_sources
from src.generation.tools import TOOLS
from src.ingestion.schemas import GENERAL
from src.models.message import Message
from src.models.user import User
from src.repository import access, chats, users
from src.vectorstore.memes import MemeRepository

router = APIRouter(
    prefix="/chat",
    tags=["Chat"],
)
logger = logging.getLogger(__name__)

# Один запит на юзера за раз. Без цього два повідомлення, надіслані поспіль,
# читають однакову історію й пишуть пари впереміш: заміряно, що відповідь на
# довге питання лягає в БД після відповіді на коротке, і наступного разу модель
# читає їх як відповіді не на ті питання.
BUSY: dict[int, float] = {}
# Страховка від зависання: якщо запит упав так, що finally не спрацював,
# юзер не мусить лишитись заблокованим назавжди.
BUSY_TTL = 300.0
# Медіа надсилається, лише поки відповідь ще готується (на проді від ~10 с),
# тож ліміт покриває вектор запиту й вибір моделлю з запасом на формулу.
MEDIA_TIMEOUT = 10.0
# Слова, з яких складаються продовження без власної теми: «ще», «може ще щось?».
FILLER = re.compile(
    r"щ+е+|ше+|ну|а|і|та|так|може|щось|якісь|різне|дай|давай|більше|далі|"
    r"раз|спробуй|продовжуй"
)
MEDIA_CONTEXT_LIMIT = 300


def _has_topic(text: str) -> bool:
    words = re.findall(r"\w+", text.lower())
    return not words or any(not FILLER.fullmatch(w) for w in words)


def media_query(message: str, history: list[Message]) -> str:
    """Текст для добору реакції: до «ще» додається те, про що мова.

    Сама довжина не ознака: «що таке бек» коротке, але зрозуміле, і чужа тема
    перед ним погіршує вибір.
    """
    if _has_topic(message):
        return message
    for past in reversed(history):
        if past.role == "user" and _has_topic(past.content):
            return f"{past.content[:MEDIA_CONTEXT_LIMIT]}\n{message}"
    return message


async def pick_media(
    memes: MemeRepository, text: str, user: User, bot_id: int | None
) -> dict | None:
    if not user.stickers_enabled:
        # Людина вимкнула реакції (/stickers): ні ембедингу, ні виклику моделі.
        return None
    try:
        async with asyncio.timeout(MEDIA_TIMEOUT):
            return await memes.pick(text, user.id, bot_id)
    except TimeoutError:
        return None
    except Exception as exc:
        logger.warning("Не вдалося підібрати медіа (%s)", type(exc).__name__)
        return None


def take_slot(user_id: int) -> None:
    """Займає єдиний слот юзера або відмовляє 429."""
    started = BUSY.get(user_id)
    if started is not None and time.monotonic() - started < BUSY_TTL:
        raise HTTPException(429, "busy")
    BUSY[user_id] = time.monotonic()


def free_slot(user_id: int) -> None:
    BUSY.pop(user_id, None)


def build_footer(run: dict, seconds: float, window: chats.Window) -> str:
    """Службовий рядок: хто відповів, якою моделлю, скільки часу, що в памʼяті."""
    provider = "agy" if run.get("provider") == "agy" else "api"
    cut = "…" if window.truncated else ""
    mem = (
        f"Ctx: {cut}{len(window.messages)} messages · "
        f"{window.tokens / 1000:.1f}k/{chats.HISTORY_TOKEN_BUDGET // 1000}k"
    )
    line = f"{provider} | {run.get('model', '?')} | {seconds:.0f}s | {mem}"
    return f"\n\n<sub>_{line}_</sub>"


def build_record(run: dict, seconds: float, window: chats.Window) -> dict:
    """Запис біля відповіді; `cut` — пам'ять уже не вміщала початок розмови."""
    record = run_record(run, seconds)
    if window.truncated:
        record["cut"] = True
    return record


async def build_context_hint(
    db: AsyncSession, session_id: int, window: chats.Window
) -> str:
    """Підказка про /new, коли початок розмови вже не вміщається в пам'ять.

    Лише один раз: на першій такій відповіді. Якщо попередня відповідь уже
    мала `cut`, підказку бачили, і під кожним повідомленням вона б набридла.
    Рахується до запису нової відповіді, бо інакше «попередньою» стане вона.
    """
    if not window.truncated or await chats.last_reply_cut(db, session_id):
        return ""
    # Команда поза курсивом: `/new_` Телеграм міг би прочитати як іншу команду.
    return (
        "\n\n<sub>_Розмова вже довга, і її початок я забуваю._ /new — почати нову</sub>"
    )


def build_tools_block(run: dict) -> str:
    """Згорнуте «Думання» перед відповіддю: що саме бот робив."""
    calls = run.get("calls") or []
    if not calls:
        return ""
    items = "<br>".join(
        f"↳ {TOOLS[name].icon if name in TOOLS else '⚙'} {text}" for name, text in calls
    )
    return (
        f"<details><summary><sub>_Думання ({len(calls)})_</sub></summary>\n"
        f"<sub>_{items}_</sub>\n</details>\n\n"
    )


@router.post("/rate", status_code=204)
async def rate_message(
    request: RateRequest,
    user: User = Depends(get_user),
    db: AsyncSession = Depends(get_db),
):
    """Лайк або дизлайк на відповідь бота."""
    if not await chats.set_rating(db, request.message_id, user.id, request.value):
        raise HTTPException(404, "message_not_found")


@router.post("/session/new", status_code=204)
async def new_session(
    user: User = Depends(get_user),
    db: AsyncSession = Depends(get_db),
):
    await chats.create_session(db, user.id)


@router.post("/stickers")
async def toggle_stickers(
    user: User = Depends(get_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Вмикає або вимикає стікер чи мем перед відповіддю."""
    return {"enabled": await users.toggle_stickers(db, user)}


@router.post("/card", dependencies=[Depends(get_user)])
async def card_question(
    request: CardRequest,
    mongo: MongoConnector = Depends(get_mongo),
) -> dict:
    """Питання про людину, з чиєї картки в інфобук-боті прийшли.

    Картку бачать усі в чаті, зокрема не члени, тому ім'я за ключем віддається
    лише тому, хто підтвердив номер.
    """
    member = await mongo.find_member_by_card(request.key)
    if member is None:
        raise HTTPException(404, "card_not_found")
    name = " ".join(f"{member['first_name']} {member['last_name']}".split())
    # «Розкажи все про» вмикає в промпті правило досьє з кількома пошуками, а
    # «людину:» дозволяє лишити ім'я в називному: відмінювати його нема чим.
    return {"question": f"Розкажи все про людину: {name}"}


@router.post("/stream")
async def process_message_stream(
    request: ChatRequest,
    chain: RagChain = Depends(get_rag_chain),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_user),
    memes: MemeRepository = Depends(get_memes),
):
    """Те саме, що /chat/, але статуси йдуть одразу, а відповідь — у кінці.

    Питання з інлайну не бачить розмови з ботом і не потрапляє в неї: відповідь
    читає весь чужий чат. З тієї ж причини до неї не додаються реакція,
    «Думання» і службовий рядок.
    """
    inline = request.inline
    take_slot(user.id)
    try:
        if inline:
            session = await chats.create_session(db, user.id, inline=True)
            window, hint = chats.Window([], 0, False), ""
        else:
            session = await chats.get_or_create_session(db, user.id)
            window = await chats.get_history_window(db, session.id)
            hint = await build_context_hint(db, session.id, window)
        member, scopes = await access.caller(db, chain.mongo, user)
        drives = await access.drive_facts(db, user.id, member, settings.GOOGLE_DRIVES)
        if inline == "general":
            scopes = [GENERAL]
            # Без доступів «Шукав у» під джерелами показує лише загальну базу.
            drives = replace(drives, reasons={})
        where = "" if inline == "general" else drive_context(drives)
        if inline:
            where = f"{where}\n\n{inline_context(inline)}".strip()
    except BaseException:
        # стрім іще не почався, тож його finally слот не звільнить
        free_slot(user.id)
        raise

    events: asyncio.Queue[str] = asyncio.Queue()
    started = time.monotonic()

    async def run() -> tuple[str, dict]:
        reply = await chain.generate_reply(
            request.message,
            window.messages,
            member,
            scopes,
            on_event=events.put_nowait,
            drives=where,
        )
        return reply, LAST_RUN.get() or {}

    async def stream():
        task = asyncio.create_task(run())
        media = asyncio.create_task(
            asyncio.sleep(0)  # в інлайн-повідомленні лише текст
            if inline
            else pick_media(
                memes,
                media_query(request.message, window.messages),
                user,
                request.bot_id,
            )
        )
        getter = asyncio.create_task(events.get())
        pending = {task, getter, media}
        sent_media: dict | None = None
        try:
            while not task.done():
                done, _ = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                pending.difference_update(done)
                if getter in done:
                    yield json.dumps({"type": "status", "text": getter.result()}) + "\n"
                    getter = asyncio.create_task(events.get())
                    pending.add(getter)
                if media in done and not task.done() and (picked := media.result()):
                    sent_media = {"type": picked["type"], "id": picked.get("id")}
                    yield json.dumps(picked) + "\n"

            media.cancel()
            if getter.done():
                yield json.dumps({"type": "status", "text": getter.result()}) + "\n"
            else:
                getter.cancel()
            while not events.empty():
                yield (
                    json.dumps({"type": "status", "text": events.get_nowait()}) + "\n"
                )
            reply, info = task.result()
            seconds = time.monotonic() - started
            await chats.add_message(db, session.id, "user", request.message)
            # У БД — без позначок: історія йде назад у модель, і вона
            # почала б писати їх сама.
            record = build_record(info, seconds, window)
            if sent_media is not None:
                # Яку реакцію людина побачила до відповіді: стікер (file_unique_id)
                # чи мем (id точки в колекції мемів).
                record["media"] = sent_media
            if request.source is not None:
                record["source"] = request.source
            if inline:
                record["inline"] = inline
            answer = await chats.add_message(db, session.id, "assistant", reply, record)
            shown = await tag_sources(db, reply, drives)
            if not inline:
                shown = (
                    build_tools_block(info)
                    + shown
                    + hint
                    + build_footer(info, seconds, window)
                )
            yield (
                json.dumps(
                    {
                        "type": "reply",
                        # id потрібен боту, щоб кнопки оцінки знали, що оцінюють
                        "message_id": answer.id,
                        "text": shown,
                    }
                )
                + "\n"
            )
        except Exception as exc:  # noqa: BLE001
            yield json.dumps({"type": "error", "text": str(exc)}) + "\n"
        finally:
            free_slot(user.id)
            for pending_task in (media, getter, task):
                pending_task.cancel()
            await asyncio.gather(media, getter, task, return_exceptions=True)

    return StreamingResponse(stream(), media_type="application/x-ndjson")


@router.post("/", response_model=ChatResponse)
async def process_message(
    request: ChatRequest,
    chain: RagChain = Depends(get_rag_chain),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_user),
):
    take_slot(user.id)
    try:
        session = await chats.get_or_create_session(db, user.id)
        window = await chats.get_history_window(db, session.id)
        hint = await build_context_hint(db, session.id, window)

        member, scopes = await access.caller(db, chain.mongo, user)
        drives = await access.drive_facts(db, user.id, member, settings.GOOGLE_DRIVES)
        started = time.monotonic()
        reply = await chain.generate_reply(
            request.message,
            window.messages,
            member,
            scopes,
            drives=drive_context(drives),
        )
        seconds = time.monotonic() - started

        run = LAST_RUN.get() or {}
        await chats.add_message(db, session.id, "user", request.message)
        await chats.add_message(
            db, session.id, "assistant", reply, build_record(run, seconds, window)
        )
        shown = await tag_sources(db, reply, drives)
        return ChatResponse(
            reply=build_tools_block(run)
            + shown
            + hint
            + build_footer(run, seconds, window)
        )
    finally:
        free_slot(user.id)
