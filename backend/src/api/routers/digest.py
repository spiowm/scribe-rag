from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from src import digest
from src.api.dependencies import get_db, get_mongo, get_user
from src.api.schemas import DigestRequest
from src.connectors.mongo import MongoConnector
from src.models.user import User

router = APIRouter(prefix="/digest", tags=["Digest"])


@router.post("/")
async def read_digest(
    user: User = Depends(get_user),
    db: AsyncSession = Depends(get_db),
    mongo: MongoConnector = Depends(get_mongo),
) -> dict:
    """Звіт за останній тиждень на запит людини й чи ввімкнена розсилка."""
    report = await digest.build(db, mongo, user, datetime.now(UTC))
    return {"enabled": user.digest_enabled, "report": report}


@router.post("/set")
async def set_digest(
    body: DigestRequest,
    user: User = Depends(get_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await digest.set_enabled(db, user, body.enabled, datetime.now(UTC))
    return {"enabled": user.digest_enabled}


@router.post("/next")
async def next_digest(
    db: AsyncSession = Depends(get_db),
    mongo: MongoConnector = Depends(get_mongo),
) -> dict:
    """Наступний звіт за розкладом. `telegram_id` порожній — слати нікому;
    `report` порожній — людини вже немає в довіднику, її пропустити."""
    now = datetime.now(UTC)
    user = await digest.next_due(db, now)
    if user is None:
        return {"telegram_id": None, "report": None}
    report = await digest.build(db, mongo, user, now)
    await db.commit()
    return {"telegram_id": user.telegram_id, "report": report}
