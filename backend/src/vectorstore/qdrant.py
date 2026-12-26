import asyncio
import logging
import re
from datetime import UTC, datetime

from llama_index.core.schema import MetadataMode, TextNode
from llama_index.embeddings.google_genai import GoogleGenAIEmbedding
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import (
    Condition,
    CreateAlias,
    CreateAliasOperation,
    DatetimeRange,
    DeleteAlias,
    DeleteAliasOperation,
    Distance,
    FieldCondition,
    Filter,
    IsEmptyCondition,
    KeywordIndexParams,
    KeywordIndexType,
    MatchAny,
    MatchText,
    MatchValue,
    PayloadField,
    PointStruct,
    SearchParams,
    TextIndexParams,
    TextIndexType,
    TokenizerType,
    VectorParams,
)

from src.embedding import VECTOR_SIZE
from src.ingestion.schemas import GENERAL, ChunkPayload, SearchHit
from src.text import APOSTROPHES

logger = logging.getLogger(__name__)

# Токенізатор WORD вважає `ʼ` (U+02BC) літерою, а решту апострофів — пробілом:
# `ІЯКʼ17` одне слово, `ІЯК’17` два, `ІЯК17` знову одне. У документах трапляються
# усі три (ІЯК: 24 склеєних, 20 з `ʼ`, 60 з іншими апострофами), тож фільтр за
# однією формою губить решту.
_IN_WORD_APOSTROPHE = re.compile(rf"(?<=\w)[{APOSTROPHES}](?=\w)")
# Літери й рівно дві цифри в кінці: склеєна хвиля чи рік (`ІЯК17`, `HACK10`).
_GLUED_YEAR = re.compile(r"^(.*[^\W\d_])(\d{2})$")


def term_forms(term: str) -> list[str]:
    """Написання назви, під якими вона може бути в тексті."""
    if _IN_WORD_APOSTROPHE.search(term):
        parts = _IN_WORD_APOSTROPHE.split(term)
    elif match := _GLUED_YEAR.match(term):
        parts = list(match.groups())
    else:
        return [term]
    forms = ["’".join(parts), "ʼ".join(parts), "".join(parts)]
    return list(dict.fromkeys(forms))


QDRANT_TIMEOUT = 30  # секунд
UPSERT_BATCH = 128
# Найбільша частота назви, за якої для неї ще йде окремий запит. Стала, а
# не 4 × limit: інакше MCP з limit 8 відкидав прізвища, які бот з limit 25
# бере. У журналі MCP 26 зі 102 викликів із назвами лишались без жодної,
# і в трьох векторний топ-8 не мав жодного фрагмента з людиною з питання.
RARE_MAX_DF = 100
RARE_TERMS = 2  # на стільки найрідкісніших назв ідуть окремі запити


def term_filter(term: str, fields: tuple[str, ...] = ("text",)) -> Filter:
    """Фрагмент містить назву в будь-якому з написань (`term_forms`) у
    будь-якому з полів `fields`."""
    return Filter(
        should=[
            FieldCondition(key=field, match=MatchText(text=form))
            for form in term_forms(term)
            for field in fields
        ]
    )


async def rare_terms(
    client: AsyncQdrantClient,
    collection: str,
    terms: list[str],
    allowed: list[Condition],
    max_df: int = RARE_MAX_DF,
    fields: tuple[str, ...] = ("text",),
) -> list[str]:
    """Лишає до двох найрідкісніших назв із тих, що взагалі є в колекції.

    Поріг не про якість — окремий запит на кожну назву й так не дає
    частій витіснити рідку. Він про те, чи є сенс платити за назву
    місцем у контексті. Запит із фільтром повертає щонайбільше limit
    із df тих чанків, що містять слово, тобто показує min(df, limit) / df
    від усіх згадок. Для бота (limit 25) поріг 100 — це щонайменше
    чверть, ще пошук. За df 324 («Notion») це 8%, тобто вже просто
    перетасовка того, що й так знайшлося без фільтра. Для MCP (limit 8)
    частка менша, але прізвище з df 40–90 часто взагалі не потрапляє у
    векторний топ, і тоді ці 8 фрагментів — єдині про людину.

    Нуль відсікаємо з іншої причини: якщо модель дала форму, якої в базі
    немає, запит із таким фільтром вернув би порожнечу.

    Рахується лише в `allowed`: інакше частота слова в закритих дисках і
    впливала б на пошук, і видавала б, що таке слово там є.
    """
    if not terms:
        return []

    async def _count(term: str) -> tuple[str, int]:
        res = await client.count(
            collection_name=collection,
            count_filter=Filter(must=[*allowed, term_filter(term, fields)]),
        )
        return term, res.count

    counts = await asyncio.gather(*(_count(t) for t in dict.fromkeys(terms)))
    usable = [(term, cnt) for term, cnt in counts if 0 < cnt <= max_df]
    usable.sort(key=lambda pair: pair[1])
    return [term for term, _ in usable[:RARE_TERMS]]


class QdrantRepository:
    # Надбавка до скору загального (Notion і загальний диск), коли в пошуку є
    # і робочі диски: інакше списки й чернетки подій витісняють хендбуки з
    # питань, що до події не стосуються. Заміряно з усім диском BTW, разом із
    # таблицями (08.11): у питаннях не про події фрагментів диска з 25 без
    # надбавки 6.5, з 0.01 — 3.5, з 0.02 — 1.8, і топ-5 без диска зберігається
    # повністю; еталон питань про випуски BTW той самий за всіх трьох (31/32 у
    # топ-25, 29/32 у топ-5). У пілоті 0.04 уже ламав пошук по випусках.
    # Перезаміряти з кожним новим диском.
    GENERAL_BONUS = 0.02
    # У скільки разів більше кандидатів брати, щоб надбавці було з чого вибирати.
    BONUS_POOL = 3
    # Точний перебір замість HNSW: на 7 тис. точок той самий час (медіана 17 мс
    # з дисками), а HNSW з типовим ef міняв топ-5 в 11 із 201 справжнього
    # питання, і щоразу по-іншому після reindex — заміри бонусу між прогонами
    # тоді не порівнянні (`research/qdrant-exact/`). Переглянути від ~100 тис. точок.
    EXACT = SearchParams(exact=True)
    RARE_MAX_DF = RARE_MAX_DF

    def __init__(
        self,
        url: str,
        collection_name: str,
        embedding_model: GoogleGenAIEmbedding,
    ) -> None:
        self.alias = collection_name
        # Явно: без нього REST-клієнт бере 5 с httpx. Scroll по колекції на 70 тис.
        # точок одразу після рестарту Qdrant їх не вкладав, і синк Notion падав
        # на `index_state` (23.11.2026).
        self.qdrant_client = AsyncQdrantClient(url=url, timeout=QDRANT_TIMEOUT)
        self.embedding_model = embedding_model

    async def search(
        self,
        query: str,
        scopes: list[str],
        terms: list[str] | None = None,
        limit: int = 25,
        changed_after: datetime | None = None,
    ) -> list[SearchHit]:
        """Векторний пошук плюс окремий запит на кожну власну назву.

        Назви вектор знаходить погано: вони самі нічого не означають.
        Тому на кожну робимо той самий векторний запит, але з фільтром
        «фрагмент містить це слово» — там кандидатів одиниці, і потрібний
        виринає. Окремий запит на назву, а не один спільний фільтр: спільний
        фільтр пропускає обʼєднання, і часта назва знову витісняє рідку.

        Скори порівнянні, бо вектор один і той самий — фільтр змінює не
        оцінювання, а те, які фрагменти до нього допускаються. Тому злиття
        це просте сортування, без RRF.

        `scopes` — що цьому користувачу можна бачити. Без значення за
        замовчуванням навмисно: забутий аргумент має падати, а не відкривати.

        `changed_after` лишає документи, змінені не раніше цієї миті. Поле
        `last_edited` без індексу: на 35 тис. точок умова додає ~13 мс.
        """
        allowed: list[Condition] = [self._scope_filter(scopes)]
        if changed_after is not None:
            allowed.append(
                FieldCondition(
                    key="last_edited", range=DatetimeRange(gte=changed_after)
                )
            )
        bonus = self.GENERAL_BONUS
        # лише загальне — порівнювати нема з чим, і поведінка як до дисків
        mixed = bonus > 0 and any(s != GENERAL for s in scopes)

        def ranked(point) -> float:
            general = (point.payload or {}).get("scope") == GENERAL
            return point.score + (bonus if mixed and general else 0.0)

        query_vector = await self.embedding_model.aget_query_embedding(query)

        results = await self.qdrant_client.query_points(
            collection_name=self.alias,
            query=query_vector,
            limit=limit * self.BONUS_POOL if mixed else limit,
            query_filter=Filter(must=allowed),
            search_params=self.EXACT,
        )
        points = sorted(results.points, key=ranked, reverse=True)[:limit]
        seen = {point.id for point in points}

        for term in await rare_terms(
            self.qdrant_client, self.alias, terms or [], allowed, self.RARE_MAX_DF
        ):
            filtered = await self.qdrant_client.query_points(
                collection_name=self.alias,
                query=query_vector,
                limit=limit,
                query_filter=Filter(must=[*allowed, term_filter(term)]),
                search_params=self.EXACT,
            )
            for point in filtered.points:
                if point.id not in seen:
                    seen.add(point.id)
                    points.append(point)

        points.sort(key=ranked, reverse=True)
        return [
            SearchHit(
                score=point.score, chunk=ChunkPayload.model_validate(point.payload)
            )
            for point in points
            if point.payload is not None
        ]

    @staticmethod
    def _scope_filter(scopes: list[str]) -> FieldCondition:
        if not scopes:
            raise ValueError("порожній scopes: пошук не має що дозволити")
        return FieldCondition(key="scope", match=MatchAny(any=list(scopes)))

    async def ensure_collection(self) -> None:
        if not await self.qdrant_client.collection_exists(self.alias):
            collection_name = await self._create_collection()
            await self._switch_alias(collection_name)
        await self._backfill_scope()

    async def _backfill_scope(self) -> None:
        """Точки з часів до доступів — без `scope`. Усе тоді було загальним.

        Фільтр за `scope` таку точку просто не пропустить, тож без цього
        після деплою зник би весь індекс. Ембединг не чіпається — лише payload.
        """
        current = await self._current_collection()
        if current is None:
            return
        info = await self.qdrant_client.get_collection(current)
        schema = info.payload_schema or {}
        if "scope" not in schema:
            await self._index_scope(current)
        text_index = schema.get("text")
        tokenizer = (
            getattr(text_index.params, "tokenizer", None) if text_index else None
        )
        if tokenizer != self.TEXT_INDEX.tokenizer:
            # payload-індекс перебудовується з тих самих точок, вектори не чіпаються
            if text_index:
                await self.qdrant_client.delete_payload_index(current, "text")
            await self._index_text(current)
            logger.info("text-індекс перебудовано: %s -> word", tokenizer)
        missing = Filter(must=[IsEmptyCondition(is_empty=PayloadField(key="scope"))])
        count = (await self.qdrant_client.count(current, count_filter=missing)).count
        if count:
            await self.qdrant_client.set_payload(
                collection_name=current,
                payload={"scope": GENERAL},
                points=missing,
                wait=True,
            )
            logger.info("scope=%s дописано %d точкам", GENERAL, count)

    async def _index_scope(self, collection_name: str) -> None:
        await self.qdrant_client.create_payload_index(
            collection_name=collection_name,
            field_name="scope",
            field_schema=KeywordIndexParams(
                type=KeywordIndexType.KEYWORD, is_tenant=True
            ),
        )

    async def index_state(self, source: str) -> dict[str, tuple[str, str, str]]:
        """{source_id: (last_edited, scope, path)} — що зараз у живій колекції."""
        current = await self._current_collection()
        if not current:
            return {}

        state: dict[str, tuple[str, str, str]] = {}
        offset = None
        batch_size = 500

        scroll_filter = Filter(
            must=[
                FieldCondition(
                    key="source",
                    match=MatchValue(value=source),
                )
            ]
        )

        while True:
            records, next_offset = await self.qdrant_client.scroll(
                collection_name=current,
                offset=offset,
                limit=batch_size,
                scroll_filter=scroll_filter,
                with_payload=["source_id", "last_edited", "scope", "path"],
                with_vectors=False,
            )

            for r in records:
                if r.payload:
                    source_id = r.payload.get("source_id")
                    last_edited = r.payload.get("last_edited")
                    if source_id and last_edited:
                        scope = r.payload.get("scope", GENERAL)
                        path = r.payload.get("path", "")
                        state[source_id] = (last_edited, scope, path)

            if next_offset is None:
                break
            offset = next_offset

        return state

    async def set_scopes(self, scopes: dict[str, str]) -> None:
        """Міняє доступ до документів ({source_id: scope}) у живій колекції."""
        for source_id, scope in scopes.items():
            await self.qdrant_client.set_payload(
                collection_name=self.alias,
                payload={"scope": scope},
                points=Filter(
                    must=[
                        FieldCondition(
                            key="source_id", match=MatchValue(value=source_id)
                        )
                    ]
                ),
                wait=True,
            )

    async def reindex(self, fresh_nodes: list[TextNode], stale_ids: set[str]) -> int:
        """Нова колекція з незмінених точок і `fresh_nodes`, далі перемикання аліасу.

        Ембединг іде першим, бо збоїть найчастіше (квота, мережа), а перерваний
        після створення колекції синк лишає повну копію індексу. Копію, що
        лишилась від убитого процесу, прибирає наступний запуск.
        """
        await self._cleanup_old_collections()
        points = await self._embed(fresh_nodes)
        current = await self._current_collection()
        new = await self._create_collection()
        copied = await self._copy_points(current, new, stale_ids) if current else 0
        await self._upsert(new, points)
        total = copied + len(points)

        if current:
            before = (await self.qdrant_client.get_collection(current)).points_count
            if before and total < before * 0.5:
                await self.qdrant_client.delete_collection(new)
                raise RuntimeError(
                    f"нова колекція має {total} точок проти {before} — аліас не перемкнено"
                )

        await self._switch_alias(new)
        try:
            await self._cleanup_old_collections()
        except Exception:
            logger.exception("не вдалось прибрати старі колекції")
        return total

    async def _create_collection(self) -> str:
        # мілісекунди: дві колекції в ту саму секунду (створення на старті й
        # одразу синк) інакше отримували одне ім'я, і друга падала з 409
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")[:-3]
        name = f"{self.alias}_{stamp}"
        await self.qdrant_client.create_collection(
            collection_name=name,
            vectors_config=VectorParams(
                size=VECTOR_SIZE,
                distance=Distance.COSINE,
            ),
        )
        await self._index_text(name)
        await self._index_scope(name)
        return name

    # `word`, а не `multilingual`: той викидав окремі числа, тож `CTF'24`
    # фільтрував по всьому CTF, а `2019` не знаходив нічого (F9, пілот 12.10).
    TEXT_INDEX = TextIndexParams(
        type=TextIndexType.TEXT,
        tokenizer=TokenizerType.WORD,
        min_token_len=2,
        max_token_len=20,
        lowercase=True,
    )

    async def _index_text(self, collection_name: str) -> None:
        await self.qdrant_client.create_payload_index(
            collection_name=collection_name,
            field_name="text",
            field_schema=self.TEXT_INDEX,
        )

    async def _current_collection(self) -> str | None:
        """Колекція, на яку зараз вказує аліас."""
        aliases = await self.qdrant_client.get_aliases()
        for a in aliases.aliases:
            if a.alias_name == self.alias:
                return a.collection_name
        return None

    async def _switch_alias(self, collection_name: str) -> None:
        await self.qdrant_client.update_collection_aliases(
            change_aliases_operations=[
                DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=self.alias)),
                CreateAliasOperation(
                    create_alias=CreateAlias(
                        collection_name=collection_name, alias_name=self.alias
                    )
                ),
            ]
        )

    async def _copy_points(self, src: str, dst: str, stale_ids: set[str]) -> int:
        """Копіює точки з однієї колекції в іншу, крім документів зі stale_ids."""
        total_copied = 0
        offset = None

        while True:
            records, next_offset = await self.qdrant_client.scroll(
                collection_name=src,
                offset=offset,
                limit=UPSERT_BATCH,
                with_payload=True,
                with_vectors=True,
            )

            valid_points = [
                PointStruct(id=r.id, vector=r.vector, payload=r.payload)
                for r in records
                if r.payload and r.payload.get("source_id") not in stale_ids
            ]

            if valid_points:
                await self.qdrant_client.upsert(
                    collection_name=dst,
                    points=valid_points,
                )
                total_copied += len(valid_points)

            if next_offset is None:
                break
            offset = next_offset

        return total_copied

    async def _embed(self, nodes: list[TextNode]) -> list[PointStruct]:
        if not nodes:
            return []
        texts = [node.get_content(metadata_mode=MetadataMode.EMBED) for node in nodes]
        vectors = await self.embedding_model.aget_text_embedding_batch(texts)
        return [
            PointStruct(
                id=node.node_id,
                vector=vector,
                payload=ChunkPayload(text=node.text, **node.metadata).model_dump(),
            )
            for node, vector in zip(nodes, vectors, strict=True)
        ]

    async def _upsert(self, collection_name: str, points: list[PointStruct]) -> None:
        for i in range(0, len(points), UPSERT_BATCH):
            await self.qdrant_client.upsert(
                collection_name=collection_name,
                points=points[i : i + UPSERT_BATCH],
            )

    async def _cleanup_old_collections(self) -> int:
        """Видаляє старі колекції цього аліасу, крім поточної.

        Лише `<аліас>_<час>` з `_create_collection`: за самим префіксом
        `general_` прибирання `general` знесло б і `general_ctx_<час>` —
        колекцію іншого аліасу поруч.
        """
        current = await self._current_collection()

        if current is None:
            return 0
        own = re.compile(rf"{re.escape(self.alias)}_\d{{8}}_\d{{6}}(?:_\d{{3}})?")
        cols = await self.qdrant_client.get_collections()
        collections_names = [
            col.name for col in cols.collections if own.fullmatch(col.name)
        ]

        deleted_count = 0
        for collection_name in collections_names:
            if collection_name != current:
                await self.qdrant_client.delete_collection(
                    collection_name=collection_name
                )
                deleted_count += 1

        return deleted_count
