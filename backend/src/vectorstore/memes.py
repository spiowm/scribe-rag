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
from src.vectorstore.media_picker import MediaPicker
from src.vectorstore.sticker_ranking import SEMANTIC_THRESHOLD
from src.vectorstore.stickers import StickerIndex, describe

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
# Скільки найближчих фото-мемів іде в пул мовної моделі поруч зі стікерами.
POOL_MEMES = 8
# Після цього моделі вважаються такими, що не відповіли, і працює формула.
# Разом із вектором запиту це має вкластися в MEDIA_TIMEOUT чату.
PICK_TIMEOUT = 7.0


def describe_meme(payload: dict) -> str:
    """Опис фото-мема для мовної моделі."""
    caption = payload.get("caption") or payload.get("album_caption") or ""
    parts = [
        f"фото-мем | підпис: {caption[:150] or '-'}",
        f"текст на картинці: {(payload.get('text_in_image') or '-')[:150]}",
        f"на картинці: {(payload.get('visual') or '')[:200]}",
        f"жарт: {payload.get('joke') or ''}",
    ]
    if payload.get("people"):
        parts.append(f"люди: {', '.join(payload['people'])}")
    return " | ".join(parts)


class MemeRepository:
    def __init__(
        self,
        client: AsyncQdrantClient,
        collection: str,
        embedding_model: GoogleGenAIEmbedding,
        stickers: StickerIndex | None = None,
        picker: MediaPicker | None = None,
    ) -> None:
        # Клієнт спільний із QdrantRepository: сервер один, пул з'єднань теж
        # має бути один. Різні тут лише колекція й політика відбору.
        self.client = client
        self.collection = collection
        self.embedding_model = embedding_model
        self.stickers = stickers
        self.picker = picker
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
        if stickers is None or self.picker is None:
            return await self._formula(question, vector, seen, stickers)
        try:
            async with asyncio.timeout(PICK_TIMEOUT):
                chosen = await self._ask_model(question, vector, seen, stickers)
            if chosen is not None:
                return chosen
        except Exception as exc:
            logger.warning("модель не обрала медіа (%s)", type(exc).__name__)
        # Реакція йде на кожне повідомлення: без вибору моделі — формула,
        # без збігу формули — загальна реакція.
        chosen = await self._formula(question, vector, seen, stickers)
        if chosen is None and (sticker := stickers.generic(seen)) is not None:
            seen.append(sticker["file_unique_id"])
            logger.info("загальна реакція %s", sticker["file_unique_id"])
            chosen = {
                "type": "sticker",
                "file_id": sticker["file_id"],
                "id": sticker["file_unique_id"],
            }
        return chosen

    async def _formula(
        self,
        question: str,
        vector: list[float],
        seen: deque[int | str],
        stickers: StickerIndex | None,
    ) -> dict | None:
        if stickers is not None:
            sticker = await asyncio.to_thread(stickers.pick, question, vector, seen)
            if sticker is not None:
                seen.append(sticker["file_unique_id"])
                return {
                    "type": "sticker",
                    "file_id": sticker["file_id"],
                    "id": sticker["file_unique_id"],
                }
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
        logger.info(
            "мем %s (%s, z=%.2f): %s",
            chosen.id,
            f"влучний з {len(related)}"
            if (chosen.score - mu) / sd >= GATE
            else "випадковий",
            (chosen.score - mu) / sd,
            (chosen.payload or {}).get("joke", "")[:80],
        )
        return self._meme(chosen)

    async def _ask_model(
        self,
        question: str,
        vector: list[float],
        seen: deque[int | str],
        stickers: StickerIndex,
    ) -> dict | None:
        """Один стікер чи мем, обраний моделлю з пулу; None — модель відмовилась."""
        sections = await asyncio.to_thread(stickers.candidates, question, vector, seen)
        memes = []
        if self.total:
            found = await self.client.query_points(
                self.collection,
                query=vector,
                limit=POOL_MEMES + len(seen),
                with_payload=True,
            )
            memes = [p for p in found.points if p.id not in seen][:POOL_MEMES]
        options = [("sticker", r) for _, rows in sections for r in rows]
        options += [("meme", p) for p in memes]
        pick = await self.picker.choose(
            question,
            [(title, [describe(r) for r in rows]) for title, rows in sections]
            + [("Фото-меми", [describe_meme(p.payload or {}) for p in memes])],
        )
        if pick is None:
            return None
        kind, chosen = options[pick]
        if kind == "sticker":
            seen.append(chosen["file_unique_id"])
            logger.info("модель обрала стікер %s", chosen["file_unique_id"])
            return {
                "type": "sticker",
                "file_id": chosen["file_id"],
                "id": chosen["file_unique_id"],
            }
        seen.append(chosen.id)
        logger.info("модель обрала мем %s", chosen.id)
        return self._meme(chosen)

    @staticmethod
    def _meme(chosen) -> dict:
        payload = chosen.payload or {}
        return {
            "type": "meme",
            "id": str(chosen.id),
            "url": presigned_get(f"memes/{chosen.id}.jpg", expires=URL_TTL),
            # Підпис групи — для мемів з альбому: там текст належить першому
            # повідомленню, а решта приходять порожні. Таких 48.
            "caption": payload.get("caption") or payload.get("album_caption") or "",
            "link": payload.get("link", ""),
        }
