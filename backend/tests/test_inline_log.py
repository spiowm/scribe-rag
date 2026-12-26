from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.api.dependencies import get_db, internal_only
from src.api.routers import inline
from src.config import settings
from src.repository.inline_log import locate


def search(page_offset: int, *results: str) -> SimpleNamespace:
    return SimpleNamespace(page_offset=page_offset, results=list(results))


def test_choice_is_located_in_the_latest_page_with_that_result():
    # Найсвіжіша видача — перша: друга сторінка, де стікер «b» на 31-му місці.
    searches = [search(30, "b", "c"), search(0, "a", "b")]
    assert locate("b", searches) == 31
    assert locate("a", searches) == 1
    assert locate("zzz", searches) is None


def test_chosen_endpoint_records_in_background(monkeypatch):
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
    monkeypatch.setattr("src.repository.inline_log.record_choice", record)
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: None
    app.state.mongo = SimpleNamespace(recognise=AsyncMock(return_value=None))
    app.include_router(inline.router, dependencies=[Depends(internal_only)])
    headers = {"X-Internal-Token": "test-token"}
    body = {"telegram_id": 123, "kind": "sticker", "query": "го", "result_id": "x"}

    with TestClient(app) as client:
        assert client.post("/inline/chosen", json=body).status_code == 401
        assert (
            client.post(
                "/inline/chosen", json={**body, "telegram_id": 9}, headers=headers
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/inline/chosen", json={**body, "kind": "meme"}, headers=headers
            ).status_code
            == 422
        )
        record.assert_not_awaited()
        assert (
            client.post("/inline/chosen", json=body, headers=headers).status_code == 204
        )
    record.assert_awaited_once_with(7, "sticker", "го", "x")
