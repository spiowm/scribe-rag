import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pymongo.errors import PyMongoError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies import get_admin, get_db, get_gdrive_connector, get_mongo
from src.api.schemas import AutosyncRequest, GroupImportRequest
from src.config import settings
from src.connectors.gdrive import GDriveConnector
from src.connectors.mongo import MongoConnector
from src.generation import agy_quota, models_check
from src.ingestion import autosync, mail_sync
from src.models.user import User
from src.repository import access, stats, users
from src.vectorstore.stickers import load_sticker_index

router = APIRouter(prefix="/admin", tags=["Admin"])
logger = logging.getLogger(__name__)


@router.post("/stats")
async def read_stats(
    request: Request,
    admin: User = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
    mongo: MongoConnector = Depends(get_mongo),
) -> dict:
    """Зведення для власника. Малює його бот — тут лише цифри."""
    problems = {
        **models_check.PROBLEMS,
        **mail_sync.problems(await mail_sync.get_state(db), datetime.now(UTC)),
    }
    configured = settings.STICKERS_INDEX_PATH or settings.STICKERS_INDEX_R2_KEY
    if configured and request.app.state.stickers is None:
        problems["Стікери"] = "каталог не завантажився, причина в логах бекенда"
    try:
        stale_nicks = await users.stale_nicks(db, mongo)
    except PyMongoError:
        # Решта зведення від довідника не залежить.
        logger.warning("ніки не звірено: довідник недоступний", exc_info=True)
        stale_nicks = []
    return {
        **await stats.overview(db),
        "problems": problems,
        "stale_nicks": stale_nicks,
        "agy_quota": await agy_quota.read_quota(),
    }


@router.post("/access")
async def read_access(
    admin: User = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Диски, групи в їхніх правах і свіжість експортів цих груп."""
    return await access.overview(db)


@router.post("/autosync")
async def read_autosync(
    admin: User = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Інтервал автосинку, час і результат останнього запуску; стан синку розсилки."""
    return {**await autosync.get_state(db), "mail": await mail_sync.get_state(db)}


@router.post("/autosync/set")
async def set_autosync(
    body: AutosyncRequest,
    admin: User = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await autosync.set_hours(db, body.hours)


@router.post("/stickers/reload")
async def reload_stickers(
    request: Request, admin: User = Depends(get_admin)
) -> dict[str, int]:
    """Перечитує каталог стікерів, щоб нові паки з'явились без редеплою."""
    state = request.app.state
    index = await load_sticker_index()
    if index is None:
        # Робочий каталог лишається: зіпсований файл не має вимкнути стікери.
        raise HTTPException(502, "stickers_not_loaded")
    before = state.stickers.size if state.stickers else 0
    state.stickers = state.memes.stickers = index
    return {"before": before, "after": index.size}


@router.post("/drives/refresh")
async def refresh_drives(
    admin: User = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
    gdrive: GDriveConnector = Depends(get_gdrive_connector),
) -> dict:
    """Перечитує список дисків і їхні права з Drive API."""
    try:
        await access.refresh_drives(db, gdrive)
    except access.DriveApiEmpty:
        raise HTTPException(502, "drive_api_empty") from None
    return await access.overview(db)


@router.post("/groups/import")
async def import_group(
    body: GroupImportRequest,
    admin: User = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
    mongo: MongoConnector = Depends(get_mongo),
) -> dict:
    """Замінює членство групи вмістом експорту CSV."""
    try:
        export = access.parse_export(body.content)
    except ValueError as exc:
        raise HTTPException(422, f"bad_export: {exc}") from exc

    known = await access.known_groups(db)
    if not known:
        raise HTTPException(409, "no_drives")
    # Підпис до файлу важливіший за назву всередині: назва групи в Google може
    # не збігатися з адресою, і тоді власник указує адресу явно.
    name = body.group or export.group
    group = access.resolve_group(name, known)
    if group is None:
        raise HTTPException(422, f"unknown_group: {name}")
    # Підпис — для файлу, чия назва групи не збігається з адресою. Якщо ж обидва
    # розпізнались і різні, це, найпевніше, не той файл: замінити не ту групу
    # означало б роздати й забрати доступи не тим людям.
    in_file = access.resolve_group(export.group, known)
    if body.group and in_file and in_file != group:
        raise HTTPException(422, f"group_mismatch: {in_file}")

    await access.import_group(db, group, export.members)
    directory = {access.email_key(e) for e in await mongo.emails()}
    overview = await access.overview(db)
    return {
        "group": group,
        "members": len(export.members),
        "skipped": export.skipped,
        "unmatched": sorted(e for e in export.members if e not in directory),
        "drives": [d["name"] for d in overview["drives"] if group in d["principals"]],
    }
