import asyncio
import json
import logging
import random
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Collection
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

import httpx
import numpy as np

from src.config import settings
from src.connectors.r2 import presigned_get
from src.embedding import VECTOR_SIZE
from src.vectorstore.sticker_ranking import (
    SYNONYM_GROUPS,
    StickerRanking,
    expand_query_tokens,
    normalize_text,
    swap_keyboard_layout,
    to_phonetic,
)

logger = logging.getLogger(__name__)
PAGE_SIZE = 30
QUERY_TIMEOUT = 2.5
# Ваги автодобору підібрано логістичною регресією на 371 реальному запиті
# з оцінками релевантності; оцінка — z-міра косинусу плюс зважені збіги.
PERSON_WEIGHT = 4.0
LEXICAL_WEIGHT = 2.2
TOPIC_WEIGHT = 0.9
PICK_GATE = 4.3
FRESH_MARGIN = 1.0
# Пул для мовної моделі: найближчі за змістом і лексикою, стікери згаданих
# людей і сталий набір загальних реакцій на випадок, коли теми немає.
POOL_TOPICAL = 15
POOL_LEXICAL = 8
POOL_PER_PERSON = 4
POOL_PEOPLE = 12
POOL_GENERIC = 15
# Скільки загальних реакцій бачить модель за раз. З повного набору вона майже
# завжди бере ту саму («зараз все буде»), тож щоразу йде випадкова частина.
GENERIC_SAMPLE = 5
# Перша ситуація стікера, з якою він годиться як реакція на будь-яке питання.
# Без «я подумаю», «ну хз»: так бот виглядав би таким, що не знає відповіді.
GENERIC_SITUATIONS = (
    "слухаю",
    "у роздумах",
    "заставляє задуматись",
    "думаю",
    "щось в цьому",
    "зацікавило",
    "цікаво",
    "зараз все буде",
    "зараз розберуся",
    "ого",
    "nice",
    "валідно",
    "ревізор",
    "actually",
    "дуже добре",
)
NAME_ENDING = re.compile(r"(ий|ій|ая|а|я|о|е|й|ь)$")
LATIN = re.compile(r"[a-z]+")


def name_stem(word: str) -> str:
    """Основа слова імені; латиниця зводиться до фонетичного запису."""
    if LATIN.fullmatch(word):
        return to_phonetic(word).rstrip("aeiou")
    return NAME_ENDING.sub("", word)


def query_vector(values: list[float]) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    if vector.shape != (VECTOR_SIZE,) or not np.isfinite(vector).all():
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
        # Основа кожного слова імені → люди → їхні стікери. Основа ловить
        # будь-яку форму: «тестчуків», «Тестчука». Однофамільці тут не шкода:
        # модель просто не обере зайвого.
        self._people: dict[str, dict[str, list[int]]] = {}
        for idx in self._strict:
            for person in records[idx].get("people") or []:
                for word in normalize_text(person).split():
                    stem = name_stem(word)
                    if len(stem) >= 4:
                        group = self._people.setdefault(stem, {})
                        group.setdefault(person, []).append(int(idx))
        self._generic: list[int] = []
        texts = set()
        for idx in sorted(
            self._strict, key=lambda i: -(records[i].get("pack_uses") or 0)
        ):
            situations = records[idx].get("situations") or []
            text = normalize_text(records[idx].get("text_in_image") or "")
            if (
                situations
                and situations[0].lower().startswith(GENERIC_SITUATIONS)
                and text not in texts
            ):
                self._generic.append(int(idx))
                texts.add(text)
            if len(self._generic) == POOL_GENERIC:
                break

    @property
    def size(self) -> int:
        return len(self._ranking.records)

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
        if model != expected_model:
            raise ValueError("Модель векторів стікерів не збігається з налаштуванням")
        if not isinstance(bot_id, int) or bot_id <= 0:
            raise ValueError("Каталог має некоректний ID Telegram-бота")
        if bot_username.casefold() != expected_bot.removeprefix("@").casefold():
            raise ValueError("Каталог стікерів підготовлено для іншого Telegram-бота")
        if not isinstance(records, list) or not records:
            raise ValueError("Каталог стікерів порожній або не має списку записів")
        if (
            vectors.shape != (len(records), VECTOR_SIZE)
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
        logger.info(
            "Завантажено %d стікерів для @%s, загальних реакцій: %d",
            len(records),
            bot_username,
            len(result._generic),
        )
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

            matches = None
            try:
                async with asyncio.timeout(QUERY_TIMEOUT):
                    matches, lex_count = await rank(query)
                    if not lex_count and len(query) >= 2:
                        swapped = swap_keyboard_layout(query)
                        if swapped != query:
                            alternate, alternate_count = await rank(swapped)
                            if alternate_count:
                                matches = alternate
            except TimeoutError:
                if matches is None:  # не встигла лише друга розкладка — не біда
                    raise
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
        spread = float(scores.std())
        if not spread:
            return None
        # Відносна близькість: довгі запити мають вищий фон косинусу.
        relative = (scores - float(scores.mean())) / spread
        q_norm = normalize_text(query)
        normalized = f" {q_norm} "
        tokens = [t for t in q_norm.split() if len(t) >= 2] or (
            [q_norm] if q_norm else []
        )
        expanded = expand_query_tokens(tokens)
        aliases = {
            term
            for group in SYNONYM_GROUPS
            if set(normalized.split()).intersection(group)
            for term in group
        }
        names = [ranking.person_match(idx, normalized) for idx in self._strict]
        # Повний збіг імені відсікає однофамільців.
        best_name = max(names)
        candidates = []
        for pos, idx in enumerate(self._strict):
            evidence = (
                float(relative[pos])
                + PERSON_WEIGHT * names[pos] * (names[pos] == best_name)
                + LEXICAL_WEIGHT
                * ranking.lexical_score(idx, query, q_norm, expanded, own_only=True)
                + TOPIC_WEIGHT * ranking.topic_match(idx, normalized, aliases)
            )
            if evidence >= PICK_GATE:
                candidates.append((evidence, int(idx)))
        if not candidates:
            return None
        # Ще не показаний стікер має перевагу лише серед майже рівних за оцінкою.
        top = max(evidence for evidence, _ in candidates)
        _, idx = max(
            (item for item in candidates if item[0] >= top - FRESH_MARGIN),
            key=lambda item: (
                ranking.records[item[1]]["file_unique_id"] not in recent,
                item[0],
            ),
        )
        return ranking.records[idx]

    def generic(self, recent: Collection[int | str]) -> dict | None:
        """Загальна реакція, ще не показана юзеру, якщо така є."""
        rows = [self._ranking.records[i] for i in self._generic]
        fresh = [r for r in rows if r["file_unique_id"] not in recent]
        return random.choice(fresh or rows) if rows else None

    def _mentioned(self, query: str) -> list[tuple[list[int], int]]:
        """Стікери кожної згаданої людини й скільки слів її імені є в запиті."""
        words = normalize_text(query).split()
        forms = {*words, *map(to_phonetic, words)}
        hits: Counter[str] = Counter()
        stickers: dict[str, list[int]] = {}
        for stem, persons in self._people.items():
            if any(
                form.startswith(stem) and len(form) - len(stem) <= 4 for form in forms
            ):
                for person, idxs in persons.items():
                    hits[person] += 1
                    stickers[person] = list(dict.fromkeys(idxs))
        return [(idxs, hits[person]) for person, idxs in stickers.items()]

    def candidates(
        self, query: str, vector: list[float], recent: Collection[int | str]
    ) -> list[tuple[str, list[dict]]]:
        """Розділи пулу для мовної моделі, здебільшого без щойно показаних стікерів."""
        ranking = self._ranking
        qv = query_vector(vector)
        cos = ranking.vectors @ qv
        topical = self._strict[np.argsort(-cos[self._strict])[:POOL_TOPICAL]]
        ranked, _ = ranking.rank(query, qv)
        lexical = [i for _, i in ranked if ranking.records[i]["standalone_score"] == 3][
            :POOL_LEXICAL
        ]
        taken = {int(i) for i in topical} | set(lexical)
        mentioned = self._mentioned(query)
        # Спершу найповніший збіг імені: тезки не мають витісняти саму людину.
        people: dict[int, int] = {}
        for idxs, hits in mentioned:
            rest = [i for i in idxs if i not in taken]
            for i in sorted(rest, key=lambda i: -cos[i])[:POOL_PER_PERSON]:
                people[i] = max(hits, people.get(i, 0))
        by_name = sorted(people, key=lambda i: (-people[i], -cos[i]))[:POOL_PEOPLE]

        shown = {
            i for i, r in enumerate(ranking.records) if r["file_unique_id"] in recent
        }
        # Коли всі стікери названої людини вже показано, повтор влучніший за
        # чужий стікер. Найповніший збіг імені відсікає однофамільців.
        best = max((hits for _, hits in mentioned), default=0)
        named = {i for idxs, hits in mentioned if hits == best for i in idxs}
        if named <= shown:
            shown -= named
        generic = [i for i in self._generic if i not in shown]
        generic = random.sample(generic, min(GENERIC_SAMPLE, len(generic)))

        sections, used = [], set()
        for title, idxs in (
            ("Стікери за темою", [int(i) for i in topical] + lexical),
            ("Стікери зі згаданими людьми", by_name),
            ("Загальні реакції", generic),
        ):
            rows = []
            for idx in idxs:
                if idx in used or idx in shown:
                    continue
                used.add(idx)
                rows.append(ranking.records[idx])
            sections.append((title, rows))
        return sections


def describe(record: dict) -> str:
    """Опис стікера для мовної моделі."""
    parts = [
        f"стікер | текст: {record.get('text_in_image') or '-'}",
        f"ситуації: {', '.join(record.get('situations') or [])}",
        f"жарт: {record.get('joke') or ''}",
    ]
    if record.get("people"):
        parts.append(f"на фото: {', '.join(record['people'])}")
    return " | ".join(parts)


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
    except ValueError as exc:
        logger.warning("Каталог стікерів відхилено: %s", exc)
        return None
    except Exception as exc:
        # У HTTP-помилці може міститися підписаний URL.
        logger.warning(
            "Не вдалося завантажити каталог стікерів (%s)", type(exc).__name__
        )
        return None
