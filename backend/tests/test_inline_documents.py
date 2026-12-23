from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.api.dependencies import get_db, internal_only
from src.api.routers import documents
from src.config import settings
from src.ingestion.schemas import GENERAL, ChunkPayload, SearchHit


def hit(source_id: str, scope: str = GENERAL, text: str = "Текст") -> SearchHit:
    return SearchHit(
        score=0.5,
        chunk=ChunkPayload(
            source="notion",
            source_id=source_id,
            title=f"Документ {source_id}",
            url=f"https://example.org/{source_id}",
            last_edited="2026-12-01",
            path="Тека / Підтека",
            scope=scope,
            text=text,
        ),
    )


def test_inline_documents_use_general_scope_and_group_by_document(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_API_TOKEN", "test-token")
    monkeypatch.setattr(
        "src.api.dependencies.users.get_user_by_telegram_id",
        AsyncMock(
            side_effect=lambda db, telegram_id: (
                SimpleNamespace(id=7) if telegram_id == 123 else None
            )
        ),
    )
    hits = [
        hit("a", text="## Як стати **фулом**\n\nкроки"),
        hit("a"),
        hit("private", scope="drive-1"),
        *[hit(str(i)) for i in range(10)],
    ]
    search = AsyncMock(return_value=hits)
    record = AsyncMock()
    monkeypatch.setattr("src.repository.inline_log.record_search", record)
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: None
    app.state.mongo = SimpleNamespace(recognise=AsyncMock(return_value=None))
    app.include_router(documents.router, dependencies=[Depends(internal_only)])
    app.state.qdrant = SimpleNamespace(search=search)
    headers = {"X-Internal-Token": "test-token"}
    body = {"telegram_id": 123, "query": " як стати фулом "}

    with TestClient(app) as client:
        assert client.post("/documents/inline", json=body).status_code == 401
        assert (
            client.post(
                "/documents/inline", json={**body, "telegram_id": 9}, headers=headers
            ).status_code
            == 403
        )
        short = client.post(
            "/documents/inline", json={**body, "query": " ф "}, headers=headers
        )
        assert short.json() == {"items": []}
        search.assert_not_awaited()

        items = client.post("/documents/inline", json=body, headers=headers).json()[
            "items"
        ]
        search.assert_awaited_once_with("як стати фулом", [GENERAL], limit=25)
        assert [item["title"] for item in items] == [
            "Документ a",
            "Документ 0",
            "Документ 1",
            "Документ 2",
            "Документ 3",
            "Документ 4",
            "Документ 5",
            "Документ 6",
        ]
        assert items[0]["snippet"] == "Як стати фулом кроки"
        assert items[0]["url"] == "https://example.org/a"
        assert len({item["id"] for item in items}) == 8
        # У журнал іде source_id, а не хеш, який бачить Telegram.
        user_id, kind, query, offset, _chat, results, _ms = record.await_args.args
        assert (user_id, kind, query, offset) == (7, "document", "як стати фулом", 0)
        assert results == ["a", *map(str, range(7))]
        assert record.await_count == 1

        odd = [hit("rel"), hit("blank"), hit("ok")]
        odd[0].chunk.url = "/relative/path"
        odd[1].chunk.title = "   "
        search.return_value = odd
        items = client.post("/documents/inline", json=body, headers=headers).json()[
            "items"
        ]
        assert [item["title"] for item in items] == ["Без назви", "Документ ok"]

        search.side_effect = TimeoutError
        assert (
            client.post("/documents/inline", json=body, headers=headers).status_code
            == 503
        )
