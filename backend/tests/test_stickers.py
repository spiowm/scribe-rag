import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.api.dependencies import get_db, internal_only
from src.api.routers import admin, stickers
from src.config import settings
from src.embedding import VECTOR_SIZE
from src.vectorstore import media_picker
from src.vectorstore.memes import MemeRepository
from src.vectorstore.sticker_ranking import StickerRanking
from src.vectorstore.stickers import (
    GENERIC_SAMPLE,
    StickerIndex,
    load_sticker_index,
)

MODEL = "gemini-embedding-2"


@pytest.fixture
def catalog(tmp_path):
    rows = [
        {
            "file_unique_id": str(i),
            "file_id": f"bot-file-{i}",
            "standalone_score": 3,
            "pack_short_name": "test",
            "index": i,
        }
        for i in range(42)
    ]
    rows[0].update(people=["Тестчук Остап"], face_people=["Тестчук Остап"])
    rows[1].update(people=["Тестчук Лада"], face_people=["Тестчук Лада"])
    rows[2]["standalone_score"] = 2
    rows[3]["topics"] = ["BEST CTF"]
    rows[5]["topics"] = ["Sigma Software", "сигма"]
    rows[6]["topics"] = ["сігма"]
    rows[7]["face_people"] = ["Тестецький Остап"]
    rows[8]["topics"] = ["сігма"]
    rows[9]["situations"] = ["слухаю", "розказуй"]
    vectors = np.eye(len(rows), VECTOR_SIZE, dtype=np.float32)
    path = tmp_path / "test.npz"
    np.savez(
        path,
        records=json.dumps(rows, ensure_ascii=False),
        vectors=vectors,
        model=MODEL,
        bot_id=1,
        bot_username="demo_bot",
    )
    return path, vectors


def test_snapshot_rejects_other_bot_or_model(catalog):
    path, _ = catalog
    with pytest.raises(ValueError, match="іншого Telegram-бота"):
        StickerIndex.load(path, MODEL, "other_bot")
    with pytest.raises(ValueError, match="Модель"):
        StickerIndex.load(path, "other-model", "demo_bot")


def test_late_keyboard_layout_guess_does_not_lose_found_stickers(catalog, monkeypatch):
    index = StickerIndex.load(catalog[0], MODEL, "demo_bot")
    monkeypatch.setattr("src.vectorstore.stickers.QUERY_TIMEOUT", 0.2)
    calls = []

    async def embed(text):
        calls.append(text)
        if len(calls) > 1:
            await asyncio.sleep(5)
        return np.eye(1, VECTOR_SIZE)[0].tolist()

    items, _ = asyncio.run(index.search("ghbdsn", 0, embed))
    assert len(calls) == 2 and items


def test_overview_reports_a_catalog_that_did_not_load(monkeypatch):
    state = SimpleNamespace(stickers=None)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    monkeypatch.setattr(settings, "STICKERS_INDEX_R2_KEY", "key")
    monkeypatch.setattr(admin.mail_sync, "get_state", AsyncMock(return_value={}))
    monkeypatch.setattr(admin.mail_sync, "problems", lambda *_: {})
    monkeypatch.setattr(admin.users, "stale_nicks", AsyncMock(return_value=[]))
    monkeypatch.setattr(admin.stats, "overview", AsyncMock(return_value={}))
    monkeypatch.setattr(admin.agy_quota, "read_quota", AsyncMock(return_value=None))

    def problems():
        return asyncio.run(admin.read_stats(request, None, None, None))["problems"]  # pyright: ignore[reportArgumentType]

    assert "Стікери" in problems()
    state.stickers = object()
    assert "Стікери" not in problems()


def test_auto_sticker_weighs_similarity_names_and_tags():
    rng = np.random.default_rng(7)
    rows = [
        {"file_unique_id": str(i), "file_id": f"f{i}", "standalone_score": 3}
        for i in range(300)
    ]
    rows[0]["face_people"] = ["Тестецький Остап"]
    rows[1]["topics"] = ["BEST CTF"]
    rows[2]["topics"] = rows[3]["topics"] = ["сігма"]
    vectors = rng.normal(size=(len(rows), VECTOR_SIZE)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    index = StickerIndex(rows, vectors, 1)

    def near(**weights):
        query = rng.normal(size=VECTOR_SIZE)
        query /= np.linalg.norm(query)
        for idx, weight in weights.items():
            query += weight * vectors[int(idx.removeprefix("s"))]
        return query.tolist()

    def picked(query, vector, recent=()):
        sticker = index.pick(query, vector, recent)
        return sticker and sticker["file_unique_id"]

    # Сама схожість має різко виділятися серед каталогу.
    assert picked("питання", near(s5=0.15)) == "5"
    assert picked("питання", near(s5=0.03)) is None
    # Прізвище у відмінку додає вагу помірно схожому стікеру з обличчям.
    person = near(s0=0.03)
    assert picked("розкажи про тестецького остапа", person) == "0"
    assert picked("розкажи про цю людину", person) is None
    # Тематичний тег і синонім «стф» → CTF підсилюють середню схожість.
    tagged = near(s1=0.075)
    assert picked("стф", tagged) == "1"
    assert picked("питання", tagged) is None
    # Серед кількох влучних перевага за ще не показаним, повтор лише як запас.
    sigmas = near(s2=0.1, s3=0.1)
    first = picked("сігмачад", sigmas)
    assert first in {"2", "3"}
    assert picked("сігмачад", sigmas, {first}) == ({"2", "3"} - {first}).pop()
    assert picked("сігмачад", sigmas, {"2", "3"}) in {"2", "3"}


def test_inline_search_requires_linked_user_and_internal_token(catalog, monkeypatch):
    path, vectors = catalog
    monkeypatch.setattr(settings, "INTERNAL_API_TOKEN", "test-token")
    monkeypatch.setattr(
        "src.api.dependencies.users.get_user_by_telegram_id",
        AsyncMock(
            side_effect=lambda db, telegram_id: (
                SimpleNamespace(id=7) if telegram_id == 123 else None
            )
        ),
    )
    record = AsyncMock()
    monkeypatch.setattr("src.repository.inline_log.record_search", record)
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: None
    app.state.mongo = SimpleNamespace(recognise=AsyncMock(return_value=None))
    app.include_router(stickers.router, dependencies=[Depends(internal_only)])
    app.state.stickers = StickerIndex.load(path, MODEL, "demo_bot")
    embed = AsyncMock(return_value=vectors[4].tolist())
    app.state.embedding_model = SimpleNamespace(aget_query_embedding=embed)
    headers = {"X-Internal-Token": "test-token"}

    with TestClient(app) as client:
        phrase = {
            "telegram_id": 123,
            "bot_id": 1,
            "query": "Остап Тестчук",
            "offset": 0,
        }
        assert client.post("/stickers/search", json=phrase).status_code == 401
        assert (
            client.post(
                "/stickers/search", json={**phrase, "telegram_id": 321}, headers=headers
            ).status_code
            == 403
        )
        wrong_bot = client.post(
            "/stickers/search", json={**phrase, "bot_id": 2}, headers=headers
        )
        assert wrong_bot.json() == {"items": [], "next_offset": None}
        embed.assert_not_awaited()
        record.assert_not_awaited()

        response = client.post(
            "/stickers/search",
            json={**phrase, "chat_type": "supergroup"},
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["items"][:2] == [
            {"id": "0", "file_id": "bot-file-0"},
            {"id": "1", "file_id": "bot-file-1"},
        ]
        user_id, kind, query, offset, chat_type, results, _ms = record.await_args.args
        assert (user_id, kind, query, offset, chat_type) == (
            7,
            "sticker",
            "Остап Тестчук",
            0,
            "supergroup",
        )
        assert results == [item["id"] for item in response.json()["items"]]
        response = client.post(
            "/stickers/search",
            json={**phrase, "query": "стікер з Тестчуком"},
            headers=headers,
        )
        assert {item["id"] for item in response.json()["items"][:2]} == {"0", "1"}

        first = client.post(
            "/stickers/search", json={**phrase, "query": ""}, headers=headers
        ).json()
        second = client.post(
            "/stickers/search",
            json={**phrase, "query": "", "offset": first["next_offset"]},
            headers=headers,
        ).json()
        assert len(first["items"]) == 30
        assert len(second["items"]) == 12 and second["next_offset"] is None
        assert not {row["id"] for row in first["items"]} & {
            row["id"] for row in second["items"]
        }
        assert embed.await_count == 2

        embed.side_effect = TimeoutError
        assert client.post("/stickers/search", json=phrase, headers=headers).json() == {
            "items": [],
            "next_offset": None,
        }


def test_media_shares_query_embedding_and_falls_back_to_photo(catalog, monkeypatch):
    path, vectors = catalog
    index = StickerIndex.load(path, MODEL, "demo_bot")
    photo = SimpleNamespace(id=55, score=0.8, payload={})
    points = SimpleNamespace(
        points=[
            photo,
            *[SimpleNamespace(id=i, score=0.1, payload={}) for i in range(56, 70)],
        ]
    )
    qdrant = SimpleNamespace(query_points=AsyncMock(return_value=points))
    embed = AsyncMock(return_value=((vectors[0] + vectors[1]) / np.sqrt(2)).tolist())
    monkeypatch.setattr(
        "src.vectorstore.memes.presigned_get", lambda *args, **kwargs: "url"
    )
    repo = MemeRepository(
        qdrant, "memes", SimpleNamespace(aget_query_embedding=embed), index
    )
    repo.total = len(points.points)

    assert asyncio.run(repo.pick("Остап Тестчук", 1, 1)) == {
        "type": "sticker",
        "file_id": "bot-file-0",
        "id": "0",
    }
    embed.assert_awaited_once()
    qdrant.query_points.assert_not_awaited()

    embed.return_value = vectors[2].tolist()
    assert asyncio.run(repo.pick("Питання без стікера", 1, 1))["type"] == "meme"
    qdrant.query_points.assert_awaited_once()
    assert embed.await_count == 2

    # Стікер з оцінкою 2 придатний для інлайн-пошуку, але не для автодобору.
    embed.return_value = vectors[2].tolist()
    assert asyncio.run(repo.pick("питання", 2, 1))["type"] == "meme"

    # Повне ім'я переважає однофамільця навіть зі схожішим вектором.
    embed.return_value = vectors[1].tolist()
    assert asyncio.run(repo.pick("Що написав Остап Тестчук у листі?", 3, 1)) == {
        "type": "sticker",
        "file_id": "bot-file-0",
        "id": "0",
    }
    # Інший бот залишає фото-меми.
    embed.return_value = vectors[0].tolist()
    assert asyncio.run(repo.pick("Остап Тестчук", 4, 2))["type"] == "meme"

    # Фото-підстановка припустима за сильного, а не лише відносно найкращого збігу.
    photo.score = 0.55
    embed.return_value = vectors[2].tolist()
    assert asyncio.run(repo.pick("Питання без стікера", 5, 1)) is None
    assert asyncio.run(repo.pick("Те саме без каталогу", 5, 2))["type"] == "meme"


def test_optional_sticker_catalog_failure_does_not_stop_startup(monkeypatch):
    def broken_signer(*args):
        raise RuntimeError("fixture")

    monkeypatch.setattr(settings, "INTERNAL_API_TOKEN", "test-token")
    monkeypatch.setattr(settings, "STICKERS_INDEX_R2_KEY", "test-key")
    monkeypatch.setattr("src.vectorstore.stickers.presigned_get", broken_signer)
    assert asyncio.run(load_sticker_index()) is None


def test_reload_swaps_catalog_and_keeps_old_one_on_failure(catalog, monkeypatch):
    path, _ = catalog
    monkeypatch.setattr(settings, "INTERNAL_API_TOKEN", "test-token")
    monkeypatch.setattr(settings, "ADMIN_TELEGRAM_ID", 123)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_USERNAME", "demo_bot")
    monkeypatch.setattr(settings, "GEMINI_EMBEDDING_MODEL", MODEL)
    monkeypatch.setattr(settings, "STICKERS_INDEX_PATH", str(path))
    monkeypatch.setattr(
        "src.api.dependencies.users.get_user_by_telegram_id",
        AsyncMock(
            side_effect=lambda db, telegram_id: SimpleNamespace(telegram_id=telegram_id)
        ),
    )
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: None
    app.include_router(admin.router)
    app.state.stickers = None
    app.state.memes = SimpleNamespace(stickers=None)

    def reload(telegram_id=123):
        return client.post("/admin/stickers/reload", json={"telegram_id": telegram_id})

    with TestClient(app) as client:
        assert reload(321).status_code == 403
        assert app.state.stickers is None

        assert reload().json() == {"before": 0, "after": 42}
        loaded = app.state.stickers
        assert app.state.memes.stickers is loaded

        path.write_bytes(b"broken")
        assert reload().status_code == 502
        assert app.state.stickers is app.state.memes.stickers is loaded


def test_photo_meme_beside_stickers_needs_a_stronger_match(catalog, monkeypatch):
    path, vectors = catalog
    index = StickerIndex.load(path, MODEL, "demo_bot")
    # Один виділений мем серед 12 дає z = sqrt(11) ≈ 3.3: між двома воротами.
    points = SimpleNamespace(
        points=[
            SimpleNamespace(id=55, score=0.8, payload={}),
            *[SimpleNamespace(id=i, score=0.1, payload={}) for i in range(56, 67)],
        ]
    )
    qdrant = SimpleNamespace(query_points=AsyncMock(return_value=points))
    embed = AsyncMock(return_value=vectors[2].tolist())
    monkeypatch.setattr(
        "src.vectorstore.memes.presigned_get", lambda *args, **kwargs: "url"
    )
    embedder = SimpleNamespace(aget_query_embedding=embed)
    with_stickers = MemeRepository(qdrant, "memes", embedder, index)
    photos_only = MemeRepository(qdrant, "memes", embedder)
    with_stickers.total = photos_only.total = len(points.points)

    assert asyncio.run(with_stickers.pick("Питання без стікера", 1, 1)) is None
    assert asyncio.run(photos_only.pick("Питання без стікера", 1))["type"] == "meme"


def test_names_match_without_apostrophe_and_with_vowel_shift():
    rows = [{"face_people": ["Д'яченко Назар"]}, {"face_people": ["Явір Руслан"]}]
    ranking = StickerRanking(rows, np.zeros((2, 3), dtype=np.float32))
    assert ranking.person_match(0, " розкажи про назара дяченка ") == 2
    assert ranking.person_match(1, " розкажи про руслана явора ") == 2
    assert ranking.person_match(1, " а явір ") == 1


def test_given_name_stem_does_not_match_longer_words():
    rows = [{"face_people": ["Петренко Марко"]}, {"face_people": ["Петренко Матвій"]}]
    ranking = StickerRanking(rows, np.zeros((2, 3), dtype=np.float32))
    assert ranking.person_match(0, " петренко про маркетинг ") == 1
    assert ranking.person_match(0, " петренко з марком ") == 2
    assert ranking.person_match(1, " матвія петренка ") == 2


def test_inline_ranks_sticker_whose_whole_text_is_the_query_first():
    rows = [
        {"text_in_image": "Пиво в рот, так пиво в рот"},
        {"text_in_image": "ТААААК"},
    ]
    ranking = StickerRanking(rows, np.zeros((2, 3), dtype=np.float32))
    ranked, _ = ranking.rank("так", np.zeros(3, dtype=np.float32))
    assert [idx for _, idx in ranked][:2] == [1, 0]


def test_model_pool_finds_people_by_any_name_form(catalog):
    path, vectors = catalog
    index = StickerIndex.load(path, MODEL, "demo_bot")
    sections = dict(index.candidates("фанфік про тестчуків", vectors[20].tolist(), ()))
    people = {r["file_unique_id"] for r in sections["Стікери зі згаданими людьми"]}
    topical = {r["file_unique_id"] for r in sections["Стікери за темою"]}
    assert {"0", "1"} <= people | topical
    # Щойно показаний стікер у пул не потрапляє, поки в однофамільців є інші.
    assert "0" not in pool_ids(index, "тестчук", vectors[0], {"0"})


def pool_ids(index, query, vector, recent):
    sections = index.candidates(query, vector.tolist(), recent)
    return {r["file_unique_id"] for _, rows in sections for r in rows}


def test_only_sticker_of_named_person_may_repeat(catalog):
    path, vectors = catalog
    index = StickerIndex.load(path, MODEL, "demo_bot")
    # Повне ім'я відсікає однофамілицю, у якої є ще не показаний стікер.
    assert "0" in pool_ids(index, "хто такий Остап Тестчук", vectors[0], {"0"})
    # Без згаданої людини повтору немає, навіть якщо стікер найближчий.
    assert "0" not in pool_ids(index, "хто це", vectors[0], {"0"})


def test_latin_name_on_sticker_matches_ukrainian_query():
    rows = [
        {
            "file_unique_id": str(i),
            "file_id": f"f{i}",
            "standalone_score": 3,
            "people": people,
        }
        for i, people in enumerate(
            [["Antonia Testytska"], ["Тестюк Антон"], ["Тестюк Антон"]]
        )
    ]
    vectors = np.eye(len(rows), VECTOR_SIZE, dtype=np.float32)
    index = StickerIndex(rows, vectors, 1)
    query = "Розкажи все про людину: Антонія Тестицька"
    assert "0" in pool_ids(index, query, vectors[1], {"0"})


def test_model_sees_a_random_part_of_generic_reactions():
    rows = [
        {
            "file_unique_id": str(i),
            "file_id": f"f{i}",
            "standalone_score": 3,
            "situations": ["слухаю"],
            "text_in_image": f"напис {i}",
        }
        for i in range(60)
    ]
    # Загальні стоять на початку каталогу, за темою ближчі інші.
    for row in rows[15:]:
        row["situations"] = ["тема"]
    vectors = np.eye(len(rows), VECTOR_SIZE, dtype=np.float32)
    index = StickerIndex(rows, vectors, 1)
    query = vectors[30:].sum(axis=0).tolist()
    seen = set()
    for _ in range(100):
        generic = dict(index.candidates("питання", query, {"0"}))["Загальні реакції"]
        assert len(generic) == GENERIC_SAMPLE
        seen |= {r["file_unique_id"] for r in generic}
    assert "0" not in seen and len(seen) == 14


def test_model_choice_covers_memes_and_falls_back_to_formula(catalog, monkeypatch):
    path, vectors = catalog
    index = StickerIndex.load(path, MODEL, "demo_bot")
    points = SimpleNamespace(
        points=[SimpleNamespace(id=i, score=0.1, payload={}) for i in range(50, 62)]
    )
    qdrant = SimpleNamespace(query_points=AsyncMock(return_value=points))
    embed = AsyncMock(return_value=vectors[0].tolist())
    monkeypatch.setattr(
        "src.vectorstore.memes.presigned_get", lambda *args, **kwargs: "url"
    )
    picker = SimpleNamespace(choose=AsyncMock())
    repo = MemeRepository(
        qdrant, "memes", SimpleNamespace(aget_query_embedding=embed), index, picker
    )
    repo.total = len(points.points)

    async def last_option(question, sections):
        return sum(len(rows) for _, rows in sections) - 1

    picker.choose.side_effect = last_option
    assert asyncio.run(repo.pick("Остап Тестчук", 1, 1))["type"] == "meme"

    # Відмова чи збій моделі не лишає без реакції: працює формула,
    # а без її збігу — загальна реакція.
    picker.choose.side_effect = None
    picker.choose.return_value = None
    assert asyncio.run(repo.pick("Остап Тестчук", 2, 1)) == {
        "type": "sticker",
        "file_id": "bot-file-0",
        "id": "0",
    }
    picker.choose.side_effect = RuntimeError("fixture")
    assert asyncio.run(repo.pick("Остап Тестчук", 3, 1)) == {
        "type": "sticker",
        "file_id": "bot-file-0",
        "id": "0",
    }
    # Однакова схожість з усіма: формулі нема на що спертися.
    embed.return_value = vectors.sum(axis=0).tolist()
    assert asyncio.run(repo.pick("питання без збігу", 4, 1)) == {
        "type": "sticker",
        "file_id": "bot-file-9",
        "id": "9",
    }


def test_backup_model_answers_when_primary_is_late(monkeypatch):
    async def generate_content(model, contents, config):
        if model == "slow":
            await asyncio.sleep(5)
        return SimpleNamespace(text=json.dumps({"pick": {"slow": 0, "fast": 1}[model]}))

    client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    )
    monkeypatch.setattr(media_picker, "PRIMARY_WAIT", 0.05)
    sections = [("Стікери", ["перший", "другий"])]
    late = media_picker.MediaPicker(client, [("slow", "low"), ("fast", "minimal")])
    assert asyncio.run(late.choose("питання", sections)) == 1
    quick = media_picker.MediaPicker(client, [("fast", "low"), ("slow", "low")])
    assert asyncio.run(quick.choose("питання", sections)) == 1
