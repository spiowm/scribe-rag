import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.api.dependencies import get_db, internal_only
from src.api.routers import stickers
from src.config import settings
from src.vectorstore.memes import MemeRepository
from src.vectorstore.sticker_ranking import StickerRanking
from src.vectorstore.stickers import DIMENSIONS, StickerIndex, load_sticker_index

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
    vectors = np.eye(len(rows), DIMENSIONS, dtype=np.float32)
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


def test_auto_sticker_uses_topic_tags_and_declined_surnames(catalog):
    path, vectors = catalog
    index = StickerIndex.load(path, MODEL, "demo_bot")
    for query, vector, expected in (
        ("стф", 0.57 * vectors[3] + 0.68 * vectors[4] + 0.46 * vectors[11], "3"),
        ("сігмачад", 0.70 * vectors[5] + 0.62 * vectors[6] + 0.35 * vectors[11], "6"),
        ("як зв’язатися з Sigma Software", vectors[5] + vectors[6], "5"),
        (
            "розкажи про тестецького остапа",
            0.61 * vectors[7] + 0.69 * vectors[4] + 0.37 * vectors[11],
            "7",
        ),
    ):
        sticker = index.pick(query, vector.tolist(), ())
        assert sticker is not None and sticker["file_unique_id"] == expected
        again = index.pick(query, vector.tolist(), {expected})
        assert again is not None and again["file_unique_id"] == expected

    two_sigmas = (vectors[6] + vectors[8]).tolist()
    fresh = index.pick("сігмачад", two_sigmas, {"6"})
    assert fresh is not None and fresh["file_unique_id"] == "8"

    assert (
        index.pick("Що таке CTF?", (0.3 * vectors[3] + vectors[4]).tolist(), ()) is None
    )


def test_inline_search_requires_linked_user_and_internal_token(catalog, monkeypatch):
    path, vectors = catalog
    monkeypatch.setattr(settings, "INTERNAL_API_TOKEN", "test-token")
    monkeypatch.setattr(
        "src.api.dependencies.users.get_user_by_telegram_id",
        AsyncMock(
            side_effect=lambda db, telegram_id: object() if telegram_id == 123 else None
        ),
    )
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: None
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

        response = client.post("/stickers/search", json=phrase, headers=headers)
        assert response.status_code == 200
        assert response.json()["items"][:2] == [
            {"id": "0", "file_id": "bot-file-0"},
            {"id": "1", "file_id": "bot-file-1"},
        ]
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

    # Згадка імені без тематичного збігу та інший бот залишають фото-меми.
    embed.return_value = vectors[1].tolist()
    assert (
        asyncio.run(repo.pick("Що написав Остап Тестчук у листі?", 3, 1))["type"]
        == "meme"
    )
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


def test_names_match_without_apostrophe_and_with_vowel_shift():
    rows = [{"face_people": ["Д'яченко Назар"]}, {"face_people": ["Явір Руслан"]}]
    ranking = StickerRanking(rows, np.zeros((2, 3), dtype=np.float32))
    assert ranking.person_match(0, " розкажи про назара дяченка ") == 2
    assert ranking.person_match(1, " розкажи про руслана явора ") == 2
    assert ranking.person_match(1, " а явір ") == 1
