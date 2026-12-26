from dataclasses import dataclass, field
from datetime import datetime

from llama_index.core.schema import MetadataMode, TextNode
from llama_index.embeddings.google_genai import GoogleGenAIEmbedding
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import (
    Condition,
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    IntegerIndexParams,
    IntegerIndexType,
    KeywordIndexParams,
    KeywordIndexType,
    MatchAny,
    PointStruct,
    Range,
    VectorParams,
)

from src.embedding import VECTOR_SIZE
from src.vectorstore.qdrant import (
    RARE_MAX_DF,
    QdrantRepository,
    rare_terms,
    term_filter,
)


@dataclass
class Letter:
    """Лист у видачі пошуку: payload першого знайденого фрагмента й тексти
    всіх знайдених фрагментів у порядку листа."""

    payload: dict
    chunks: dict[int, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "\n\n[…]\n\n".join(self.chunks[i] for i in sorted(self.chunks))


def period(since: datetime | None, until: datetime | None) -> list[Condition]:
    """Умова «лист у [since, until)» за `ts`; без меж — жодної умови."""
    if since is None and until is None:
        return []
    return [
        FieldCondition(
            key="ts",
            range=Range(
                gte=int(since.timestamp()) if since else None,
                lt=int(until.timestamp()) if until else None,
            ),
        )
    ]


class MailRepository:
    """Колекція `mail`: фрагменти перших листів тредів розсилки.

    Звичайна колекція без аліасу: архів лише доповнюється, і лист пишеться
    цілим одним upsert, тож перемикати колекцію, як у базі, не потрібно.
    Клієнт спільний із `QdrantRepository`, як у мемів.
    """

    # Де шукати назву з `terms`: тег події часто лише в темі, а автор — лише в
    # шапці (підпис із тексту зрізано).
    TERM_FIELDS = ("text", "title", "author")
    INDEXES = {
        "text": QdrantRepository.TEXT_INDEX,
        "title": QdrantRepository.TEXT_INDEX,
        "author": QdrantRepository.TEXT_INDEX,
        # фільтр за періодом
        "ts": IntegerIndexParams(
            type=IntegerIndexType.INTEGER, lookup=False, range=True
        ),
        "message_id": KeywordIndexParams(type=KeywordIndexType.KEYWORD),
    }

    # Скільки кандидатів брати на кожен лист видачі: довгий лист буває кількома
    # фрагментами (у 2025–2026 роках лише 57% листів — один фрагмент).
    POOL = 2

    def __init__(
        self,
        client: AsyncQdrantClient,
        collection: str,
        embedding_model: GoogleGenAIEmbedding,
    ) -> None:
        self.client = client
        self.collection = collection
        self.embedding_model = embedding_model

    async def ensure_collection(self) -> None:
        """Колекція з усіма індексами `INDEXES`. Індекси, яких бракує, додаються
        й до наявної колекції: новий індекс або обрив між створенням колекції
        та індексів."""
        if await self.client.collection_exists(self.collection):
            info = await self.client.get_collection(self.collection)
            present = set(info.payload_schema or {})
        else:
            await self.client.create_collection(
                collection_name=self.collection,
                vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
            )
            present = set()
        for name, schema in self.INDEXES.items():
            if name not in present:
                await self.client.create_payload_index(
                    collection_name=self.collection,
                    field_name=name,
                    field_schema=schema,
                )

    async def indexed_ids(self) -> set[str]:
        """`message_id` листів, що вже в колекції; колекції немає — порожньо."""
        if not await self.client.collection_exists(self.collection):
            return set()
        ids: set[str] = set()
        offset = None
        while True:
            records, offset = await self.client.scroll(
                collection_name=self.collection,
                offset=offset,
                limit=1000,
                with_payload=["message_id"],
                with_vectors=False,
            )
            ids.update(r.payload["message_id"] for r in records if r.payload)
            if offset is None:
                return ids

    async def remove(self, message_ids: set[str]) -> None:
        """Прибирає всі фрагменти цих листів."""
        if message_ids:
            await self.client.delete(
                collection_name=self.collection,
                points_selector=FilterSelector(
                    filter=Filter(
                        must=[
                            FieldCondition(
                                key="message_id",
                                match=MatchAny(any=sorted(message_ids)),
                            )
                        ]
                    )
                ),
            )

    async def add(self, nodes: list[TextNode]) -> int:
        """Ембедить і пише фрагменти одним upsert: лист не лишиться половинним."""
        if not nodes:
            return 0
        texts = [node.get_content(metadata_mode=MetadataMode.EMBED) for node in nodes]
        vectors = await self.embedding_model.aget_text_embedding_batch(texts)
        points = [
            PointStruct(
                id=node.node_id,
                vector=vector,
                payload={"text": node.text, **node.metadata},
            )
            for node, vector in zip(nodes, vectors, strict=True)
        ]
        await self.client.upsert(collection_name=self.collection, points=points)
        return len(points)

    async def search(
        self,
        query: str,
        terms: list[str] | None,
        since: datetime | None,
        until: datetime | None,
        limit: int,
        max_chunks: int,
        skip: int = 0,
    ) -> list[Letter]:
        """До `limit` листів після перших `skip` (наступна сторінка тієї самої
        видачі) і `max_chunks` фрагментів разом: векторний пошук
        плюс окремий запит на кожну рідкісну назву, як у базі
        (`QdrantRepository.search`).

        Листи з назвою стоять першими: модель передає в `terms` те, що мусить
        бути в листі дослівно, а місць лише `limit`, і векторні збіги без назви
        інакше витіснили б їх. Спершу кожен лист отримує свій найкращий
        фрагмент, а решта місць іде на інші фрагменти тих самих листів: так
        довгий лист не забирає місце в інших.
        """
        allowed = period(since, until)
        vector = await self.embedding_model.aget_query_embedding(query)
        pool = (skip + limit) * self.POOL

        async def query_points(conditions: list[Condition]):
            res = await self.client.query_points(
                collection_name=self.collection,
                query=vector,
                limit=pool,
                query_filter=Filter(must=conditions) if conditions else None,
                search_params=QdrantRepository.EXACT,
            )
            return res.points

        hits = [(False, p) for p in await query_points(allowed)]
        for term in await rare_terms(
            self.client,
            self.collection,
            terms or [],
            allowed,
            fields=self.TERM_FIELDS,
        ):
            hits += [
                (True, p)
                for p in await query_points(
                    [*allowed, term_filter(term, self.TERM_FIELDS)]
                )
            ]
        hits.sort(key=lambda hit: (not hit[0], -hit[1].score))

        points, seen = [], set()
        for _, point in hits:
            if point.payload and point.id not in seen:
                seen.add(point.id)
                points.append(point)
        ranked = list(dict.fromkeys(point.payload["message_id"] for point in points))
        page = set(ranked[skip : skip + min(limit, max_chunks)])
        letters: dict[str, Letter] = {}
        for point in points:
            message_id = point.payload["message_id"]
            if message_id in page and message_id not in letters:
                letters[message_id] = Letter(payload=point.payload)
                letters[message_id].chunks[point.payload["chunk"]] = point.payload[
                    "text"
                ]
        used = len(letters)
        for point in points:
            letter = letters.get(point.payload["message_id"])
            if letter and point.payload["chunk"] not in letter.chunks:
                if used == max_chunks:
                    break
                letter.chunks[point.payload["chunk"]] = point.payload["text"]
                used += 1
        return list(letters.values())

    async def term_total(
        self, terms: list[str], since: datetime | None, until: datetime | None
    ) -> int | None:
        """Скільки листів періоду містять назви, за якими шукає `search`; None —
        жодна назва не пройшла `rare_terms`. Назва буває в будь-якому фрагменті
        листа, тож рахуються різні листи, а не фрагменти."""
        allowed = period(since, until)
        used = await rare_terms(
            self.client, self.collection, terms, allowed, fields=self.TERM_FIELDS
        )
        if not used:
            return None
        points, _ = await self.client.scroll(
            collection_name=self.collection,
            scroll_filter=Filter(
                must=allowed,
                should=[term_filter(term, self.TERM_FIELDS) for term in used],
            ),
            # рідкісна назва — до RARE_MAX_DF фрагментів, назв щонайбільше дві
            limit=2 * RARE_MAX_DF,
            with_payload=["message_id"],
        )
        return len({point.payload["message_id"] for point in points if point.payload})
