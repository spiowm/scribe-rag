def embed_text(rec: dict) -> str:
    parts = []
    if rec["caption"]:
        parts.append(f"Підпис: {rec['caption']}")
    if rec["album_caption"]:
        parts.append(f"Підпис групи: {rec['album_caption']}")
    if rec["text_in_image"]:
        parts.append(f"Текст на картинці: {rec['text_in_image']}")
    parts.append(f"Про що жарт: {rec['joke']}")
    if rec["people"]:
        parts.append(f"Люди: {', '.join(rec['people'])}")
    parts.append(f"Теми: {', '.join(rec['topics'])}")
    return "\n".join(parts)


import asyncio
import logging
import random
import statistics
from collections import deque

from llama_index.embeddings.google_genai import GoogleGenAIEmbedding
from qdrant_client import AsyncQdrantClient

from src.connectors.r2 import presigned_get
from src.vectorstore.sticker_ranking import SEMANTIC_THRESHOLD
from src.vectorstore.stickers import StickerIndex

logger = logging.getLogger(__name__)

# Наскільки мем має вистрибувати над середнім, щоб вважатись влучним.
# Старий режим без каталогу стікерів дозволяє випадкові фото-меми.
GATE = 3.0
# Поруч із каталогом стікерів фото-мем іде лише як влучний: на 21 запиті без
# стікера суддя дав 0 третині мемів із z 3.0–3.6 і жодному з z від 3.6.
STICKER_MODE_GATE = 3.6
# Скільки останніх мемів юзера пам'ятаємо, щоб не повторюватись одразу.
RECENT = 20
# Телеграм забирає файл одразу, тож підпису вистачає хвилин. Коли файл уже
# в нього, протермінований URL старих повідомлень не ламає.
URL_TTL = 120


class MemeRepository:
    def __init__(
        self,
        client: AsyncQdrantClient,
        collection: str,
        embedding_model: GoogleGenAIEmbedding,
        stickers: StickerIndex | None = None,
    ) -> None:
        # Клієнт спільний із QdrantRepository: сервер один, пул з'єднань теж
        # має бути один. Різні тут лише колекція й політика відбору.
        self.client = client
        self.collection = collection
        self.embedding_model = embedding_model
        self.stickers = stickers
        # Покази живуть у памʼяті: втрата на рестарті коштує одного повтору.
        self.recent: dict[int, deque[int | str]] = {}
        self.total = 0

    async def warm(self) -> int:
        """Розмір колекції. Потрібен, щоб брати скори по ВСІХ мемах за раз.

        Відсутня колекція — не помилка: меми це окраса, і бот мусить
        піднятись без них. Тоді total лишається нулем, а pick() віддає None.
        """
        try:
            info = await self.client.get_collection(self.collection)
        except Exception:
            logger.warning("колекції %s немає — меми вимкнені", self.collection)
            return 0
        self.total = info.points_count or 0
        return self.total

    async def pick(
        self, question: str, user_id: int, bot_id: int | None = None
    ) -> dict | None:
        """Добір медіа до питання, якщо доступний каталог чи колекція мемів."""
        stickers = self.stickers
        if stickers is not None and stickers.bot_id != bot_id:
            stickers = None
        if not self.total and stickers is None:
            return None
        try:
            return await self._choose(question, user_id, stickers)
        except Exception:
            logger.exception("пошук мема впав: %r", question)
            return None

    async def _choose(
        self, question: str, user_id: int, stickers: StickerIndex | None
    ) -> dict | None:
        vector = await self.embedding_model.aget_query_embedding(question)
        seen = self.recent.setdefault(user_id, deque(maxlen=RECENT))
        if stickers is not None:
            sticker = await asyncio.to_thread(stickers.pick, question, vector, seen)
            if sticker is not None:
                seen.append(sticker["file_unique_id"])
                return {"type": "sticker", "file_id": sticker["file_id"]}
        if not self.total:
            return None
        found = await self.client.query_points(
            self.collection,
            query=vector,
            limit=self.total,
            with_payload=True,
        )

        points = found.points
        scores = [point.score for point in points]
        if len(scores) < 2:
            return None
        mu, sd = statistics.mean(scores), statistics.pstdev(scores)
        if not sd:
            return None

        gate = GATE if stickers is None else STICKER_MODE_GATE
        related = [
            point
            for point in points
            if (point.score - mu) / sd >= gate
            and (stickers is None or point.score >= SEMANTIC_THRESHOLD)
        ]
        if stickers is not None and not related:
            return None

        # Порядок уступок, від кращого до гіршого. Повтор влучного стоїть вище
        # за свіжий випадковий: на вузькій темі влучних буває два-три, вони
        # вичерпуються за кілька питань, і далі випадковий мем виглядає так,
        # ніби бот не зрозумів питання.
        for pool in (
            [point for point in related if point.id not in seen],
            related,
            [point for point in points if point.id not in seen],
            points,
        ):
            if pool:
                chosen = random.choice(pool)
                break
        seen.append(chosen.id)
        payload = chosen.payload or {}
        logger.info(
            "мем %s (%s, z=%.2f): %s",
            chosen.id,
            f"влучний з {len(related)}"
            if (chosen.score - mu) / sd >= GATE
            else "випадковий",
            (chosen.score - mu) / sd,
            payload.get("joke", "")[:80],
        )
        return {
            "type": "meme",
            "url": presigned_get(f"memes/{chosen.id}.jpg", expires=URL_TTL),
            # Підпис групи — для мемів з альбому: там текст належить першому
            # повідомленню, а решта приходять порожні. Таких 48.
            "caption": payload.get("caption") or payload.get("album_caption") or "",
            "link": payload.get("link", ""),
        }
