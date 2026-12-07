import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Collection
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

import httpx
import numpy as np

from src.config import settings
from src.connectors.r2 import presigned_get
from src.vectorstore.sticker_ranking import (
    SEMANTIC_THRESHOLD,
    SYNONYM_GROUPS,
    StickerRanking,
    normalize_text,
    swap_keyboard_layout,
)

logger = logging.getLogger(__name__)
DIMENSIONS = 3072
PAGE_SIZE = 30
QUERY_TIMEOUT = 2.5
TAGGED_TOPIC_FLOOR = 0.50


def query_vector(values: list[float]) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    if vector.shape != (DIMENSIONS,) or not np.isfinite(vector).all():
        raise ValueError("Некоректний вектор запиту")
    length = np.linalg.norm(vector)
    if not length or not np.isfinite(length):
        raise ValueError("Некоректна норма вектора запиту")
    return vector / length


class StickerIndex:
    def __init__(self, records: list[dict], vectors: np.ndarray, bot_id: int) -> None:
        self.bot_id = bot_id
        self._ranking = StickerRanking(records, vectors)
        self._strict = np.asarray(
            [i for i, row in enumerate(records) if row["standalone_score"] == 3],
            dtype=np.intp,
        )

    @classmethod
    def load(
        cls, source: Path | BinaryIO, expected_model: str, expected_bot: str
    ) -> "StickerIndex":
        with np.load(source, allow_pickle=False) as archive:
            model = archive["model"].item()
            bot_id = archive["bot_id"].item()
            bot_username = archive["bot_username"].item()
            records = json.loads(archive["records"].item())
            vectors = archive["vectors"].astype(np.float32, copy=False)
        if model != expected_model or model != "gemini-embedding-2":
            raise ValueError("Модель векторів стікерів не збігається з налаштуванням")
        if not isinstance(bot_id, int) or bot_id <= 0:
            raise ValueError("Каталог має некоректний ID Telegram-бота")
        if bot_username.casefold() != expected_bot.removeprefix("@").casefold():
            raise ValueError("Каталог стікерів підготовлено для іншого Telegram-бота")
        if not isinstance(records, list) or not records:
            raise ValueError("Каталог стікерів порожній або не має списку записів")
        if (
            vectors.shape != (len(records), DIMENSIONS)
            or not np.isfinite(vectors).all()
        ):
            raise ValueError("Вектори стікерів не відповідають каталогу")
        if not np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-3):
            raise ValueError("Вектори стікерів не нормалізовані")
        ids = set()
        for row in records:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("file_unique_id"), str)
                or not row["file_unique_id"]
                or not isinstance(row.get("file_id"), str)
                or not row["file_id"]
                or row.get("standalone_score") not in (1, 2, 3)
                or row["file_unique_id"] in ids
            ):
                raise ValueError("Некоректний або повторений запис стікера")
            ids.add(row["file_unique_id"])
        result = cls(records, vectors, bot_id)
        logger.info("Завантажено %d стікерів для @%s", len(records), bot_username)
        return result

    async def search(
        self, query: str, offset: int, embed: Callable[[str], Awaitable[list[float]]]
    ) -> tuple[list[dict[str, str]], int | None]:
        query = query.strip()
        ranking = self._ranking
        if query:

            async def rank(text: str) -> tuple[list[tuple[float, int]], int]:
                vector = query_vector(await embed(text))
                return await asyncio.to_thread(ranking.rank, text, vector)

            async with asyncio.timeout(QUERY_TIMEOUT):
                matches, lex_count = await rank(query)
                if not lex_count and len(query) >= 2:
                    swapped = swap_keyboard_layout(query)
                    if swapped != query:
                        alternate, alternate_count = await rank(swapped)
                        if alternate_count:
                            matches = alternate
            order = [i for _, i in matches]
        else:
            order = ranking.default_order

        end = offset + PAGE_SIZE
        items = [
            {
                "id": ranking.records[i]["file_unique_id"],
                "file_id": ranking.records[i]["file_id"],
            }
            for i in order[offset:end]
        ]
        return items, end if end < len(order) else None

    def pick(
        self, query: str, vector: list[float], recent: Collection[int | str]
    ) -> dict | None:
        if not len(self._strict):
            return None
        ranking = self._ranking
        scores = (ranking.vectors @ query_vector(vector))[self._strict]
        normalized = f" {normalize_text(query)} "
        names = [ranking.person_match(i, normalized) for i in self._strict]
        best_name = max(names)
        query_words = set(normalized.split())
        name_only = len(normalized.split()) == best_name
        aliases = {
            term
            for group in SYNONYM_GROUPS
            if query_words.intersection(group)
            for term in group
        }
        # Тематичний тег дозволяє врахувати сильний відносний збіг короткого запиту.
        spread = float(scores.std())
        relative_gate = float(scores.mean()) + 3.0 * spread
        tagged_gate = min(SEMANTIC_THRESHOLD, max(TAGGED_TOPIC_FLOOR, relative_gate))
        semantic_gate = max(SEMANTIC_THRESHOLD, relative_gate)
        candidates = []
        for pos, idx in enumerate(self._strict):
            score = float(scores[pos])
            if best_name:
                if names[pos] == best_name and (
                    name_only or score >= SEMANTIC_THRESHOLD
                ):
                    candidates.append((3, score, int(idx)))
            elif (
                topic := ranking.topic_match(idx, normalized, aliases)
            ) and score >= tagged_gate:
                candidates.append((topic, score, int(idx)))
            elif not aliases and spread and score >= semantic_gate:
                candidates.append((0, score, int(idx)))
        if not candidates:
            return None
        _, _, idx = max(
            candidates,
            key=lambda item: (
                item[0],
                ranking.records[item[2]]["file_unique_id"] not in recent,
                item[1],
            ),
        )
        return ranking.records[idx]


async def load_sticker_index() -> StickerIndex | None:
    path, key = settings.STICKERS_INDEX_PATH, settings.STICKERS_INDEX_R2_KEY
    if not (path or key):
        return None
    if not settings.INTERNAL_API_TOKEN:
        logger.warning("Каталог стікерів потребує INTERNAL_API_TOKEN")
        return None
    try:
        if path:
            source: Path | BinaryIO = Path(path)
        else:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(presigned_get(key))
                response.raise_for_status()
                source = BytesIO(response.content)
        return await asyncio.to_thread(
            StickerIndex.load,
            source,
            settings.GEMINI_EMBEDDING_MODEL,
            settings.TELEGRAM_BOT_USERNAME,
        )
    except Exception as exc:
        # У HTTP-помилці може міститися підписаний URL.
        logger.warning(
            "Не вдалося завантажити каталог стікерів (%s)", type(exc).__name__
        )
        return None
